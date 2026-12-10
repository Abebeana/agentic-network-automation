"""The application's authenticated client for the complete native GNS3 MCP catalog."""
import asyncio
from contextlib import asynccontextmanager
from contextlib import suppress
from copy import deepcopy
from datetime import timedelta
import json
import re

import httpx
from jsonschema import ValidationError, validate as validate_schema
from mcp import ClientSession
from mcp.client.sse import sse_client

from nssa.settings import gns3_headers, redact

SENSITIVE = re.compile(r'password|secret|token|api.?key|authorization|environment|command_line|node_directory|capture_file', re.I)


def clean(value):
    """Remove local credentials and credential-bearing IOS output before AI/logging."""
    if isinstance(value, dict):return {k: clean(v) for k, v in value.items() if not SENSITIVE.search(k)}
    if isinstance(value, list):return [clean(v) for v in value]
    if isinstance(value, str):
        value = redact(value)
        value = re.sub(r'(?im)^.*(?:enable (?:secret|password)|username .*(?:secret|password)|snmp-server community|\bpassword\s+\S+|\bsecret\s+\S+).*$','[credential line removed]', value)
        return re.sub(r'(?i)([?&](?:token|api_key)=)[^&\s"\']+', r'\1[REDACTED]', value)
    return value


def unpack(value):
    if isinstance(value, list):
        values = [unpack(v) for v in value]
        return values[0] if len(values) == 1 else values
    if isinstance(value, dict) and value.get('type') == 'text' and isinstance(value.get('text'), str):
        try:return unpack(json.loads(value['text']))
        except ValueError:return value['text']
    return value


def failed(value):
    if isinstance(value, list):return any(failed(v) for v in value)
    if isinstance(value, dict):
        if value.get('status') in ('failed', 'error') or value.get('isError') or value.get('error'):return True
        return any(failed(v) for v in value.values() if isinstance(v, (dict, list)))
    return False


def error_detail(error):
    """Retain the real causes hidden by transport ExceptionGroup wrappers."""
    details=[];seen=set()
    def visit(exc):
        if id(exc) in seen:return
        seen.add(id(exc))
        children=getattr(exc,'exceptions',None)
        if children:
            for child in children:visit(child)
            return
        message=f'{type(exc).__name__}: {exc}'.strip()
        if message not in details:details.append(message)
        cause=exc.__cause__ or exc.__context__
        if cause is not None:visit(cause)
    visit(error)
    return clean('; '.join(details))[:2000]


async def keepalive(session):
    try:
        while True:
            await asyncio.sleep(20)
            await asyncio.wait_for(session.send_ping(),timeout=10)
    except Exception:
        # The active request reports transport failure; a heartbeat must not replay writes.
        return


class Gateway:
    def __init__(self, current, session, catalog, managed_lock=False):
        self.current = deepcopy(current)
        self.session = session
        self.catalog = {t.name: t for t in catalog}
        self.project = current.get('gns3', {}).get('project_id')
        self.managed_lock = managed_lock

    def schemas(self):
        result = []
        for name, tool in self.catalog.items():
            schema = deepcopy(tool.inputSchema)
            if self.project and 'project_id' in schema.get('properties', {}):
                schema['required'] = [k for k in schema.get('required', []) if k != 'project_id']
                schema['properties']['project_id']['description'] = (schema['properties']['project_id'].get('description', '') + '\nOmit to use the active project; supply a name or UUID to target another project.')
            result.append({'type': 'function', 'function': {'name': name,
                          'description': tool.description or name, 'parameters': schema}})
        return result

    def arguments(self, name, arguments):
        if name not in self.catalog:raise ValueError('This tool is not available for the active lab.')
        if not isinstance(arguments, dict):raise ValueError('Tool arguments must be an object.')
        args = deepcopy(arguments)
        if 'project_id' in self.catalog[name].inputSchema.get('properties', {}) and not args.get('project_id') and self.project:
            args['project_id'] = self.project
        try:validate_schema(args, self.catalog[name].inputSchema)
        except ValidationError as exc:raise ValueError('Invalid tool arguments: ' + exc.message) from exc
        return args

    async def call(self, name, arguments):
        from nssa.runner import checkpoint
        checkpoint()
        args = self.arguments(name, arguments)
        from nssa import workspace
        if workspace.identity(workspace.active()) != workspace.identity(self.current):
            raise ValueError('The active project changed. Send the request again.')
        result = await self._call(name, args)
        checkpoint()
        selecting = name in {'project_open', 'project_create'}
        renaming_current = (name == 'project_update' and args.get('project_id') in
                            {self.project, self.current['gns3'].get('project_name')})
        if result['ok'] and (selecting or renaming_current):
            target = (args.get('project_id') or args.get('name')) if selecting else None
            metadata = self._metadata(result['result'], target)
            if metadata is None and args.get('project_id'):
                info = await self._call('project_get', {'project_id': args['project_id']})
                metadata = self._metadata(info['result'], args['project_id']) if info['ok'] else None
            if metadata is None:
                raise ValueError('GNS3 completed the project action, but its workspace binding could not be resolved. Inspect project_list before retrying.')
            previous = self.current.get('gns3', {}).get('project_name') or self.current.get('project', {}).get('name')
            try:
                self.current = workspace.activate(self.current['gns3']['url'], metadata, use_lock=not self.managed_lock)
            except ValueError as exc:
                raise ValueError(
                    f'GNS3 completed {name} for "{metadata.get("name")}", but this app is still on "{previous}". {exc} '
                    'Open that project before designing or deploying.') from exc
            self.project = self.current['gns3']['project_id']
            result['active_project'] = {'name': metadata['name'], 'project_id': self.project}
        elif result['ok'] and name == 'project_delete' and args.get('project_id') in {self.project, self.current['gns3'].get('project_name')}:
            workspace.save(workspace.blank('New-Network', self.current['gns3']['url']))
            self.current = workspace.active();self.project = None
        return result

    @staticmethod
    def _metadata(value, target=None):
        if isinstance(value, dict):
            if value.get('project_id') and value.get('name') and target in {None, value['project_id'], value['name']}:return value
            for item in value.values():
                found = Gateway._metadata(item, target)
                if found:return found
        elif isinstance(value, list):
            for item in value:
                found = Gateway._metadata(item, target)
                if found:return found
        return None

    async def _call(self, name, args):
        result = await self.session.call_tool(name, args, read_timeout_seconds=timedelta(seconds=180))
        payload = unpack([c.model_dump() for c in result.content if c.type == 'text'])
        return {'ok': not result.isError and not failed(payload), 'result': clean(payload)}


@asynccontextmanager
async def connect(current, *, managed_lock=False):
    url = current.get('gns3', {}).get('url', '').rstrip('/')
    if not url.endswith('/v3'):raise ValueError('Native MCP requires a GNS3 3.1 server URL ending in /v3.')
    def http_client(**kwargs):return httpx.AsyncClient(**kwargs, trust_env=False)
    async with sse_client(url + '/mcp/transport/sse', headers=gns3_headers(url), timeout=15,
                          sse_read_timeout=240, httpx_client_factory=http_client) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = []
            cursor = None
            while True:
                catalog = await session.list_tools(cursor=cursor)
                tools.extend(catalog.tools)
                cursor = catalog.nextCursor
                if not cursor:break
            heartbeat=asyncio.create_task(keepalive(session))
            try:yield Gateway(current, session, tools, managed_lock=managed_lock)
            finally:
                heartbeat.cancel()
                with suppress(asyncio.CancelledError):await heartbeat


def probe(current):
    async def check():
        async with connect(current) as gateway:
            version = await gateway.call('server_version', {})
            nodes = await gateway.call('node_list', {'fields': ['name', 'status']}) if gateway.project else await gateway.call('project_list', {})
            if not version['ok'] or not nodes['ok']:raise ValueError('The MCP server returned a failed check.')
            return {'tools': len(gateway.catalog), 'version': version['result'], 'nodes': nodes['result']}
    try:return asyncio.run(asyncio.wait_for(check(), timeout=35))
    except Exception as exc:raise ValueError('Cannot connect to GNS3 MCP. Check that the server is running and its API key is configured.') from exc
