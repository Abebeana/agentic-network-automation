"""Existing validated app workflows exposed to the unified MCP agent."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import re

from nssa import ai, automation, intent, mcp_client, planner, workspace
from nssa.compiler import write_artifacts
from nssa.settings import ROOT


def function(name, description, properties=None, required=None):
    return {'type': 'function', 'function': {'name': name, 'description': description,
            'parameters': {'type': 'object', 'properties': properties or {}, 'required': required or [], 'additionalProperties': False}}}


TOOLS = [
    function('design_network', 'Design or refine validated saved requirements from a natural-language request. Returns a draft for review; does not change GNS3. Use for architecture/requirements requests, not for listing projects or inspecting live state.',
             {'request': {'type': 'string', 'description': 'Complete design/refinement request with relevant prior context.'}}, ['request']),
    function('save_requirements', 'Apply the current validated design draft to the active project when the user asks to save/use/apply it.'),
    function('set_device_template', 'Bind a device in the draft or saved requirements to a template discovered with template_list. Does not create devices.',
             {'device': {'type': 'string'}, 'template_id': {'type': 'string'}}, ['device', 'template_id']),
    function('generate_ansible', 'Save the draft if present, generate and validate Ansible artifacts using the configured AI provider. Does not deploy.'),
    function('build_endpoint_image', 'Ensure the bundled Linux endpoint image is available, building it automatically if missing. Preparation and deployment already do this automatically. Use rebuild=true only when a rebuild is requested.',
             {'rebuild': {'type': 'boolean'}}),
    function('prepare_lab', 'Save the draft, automatically select compatible installed appliances, build missing endpoint images, replace declared VPCS hosts with Linux endpoints, create/cable/start the lab and bootstrap management. No manual setup is required.'),
    function('deploy_lab', 'Complete end-to-end deployment from saved requirements or a natural-language request. Saves any current draft, designs a requested replacement, selects compatible appliances, generates validated configuration, builds missing endpoint images, prepares/starts/bootstrap the lab, deploys and verifies. Call once for a deployment request; it handles prerequisites automatically.',
             {'request': {'type': 'string', 'minLength': 1, 'maxLength': 12000,
                          'description': 'Complete original build/change request. Supply it for autonomous design-and-deploy; omit it to deploy the saved design or current validated draft.'}}),
    function('verify_lab', 'Run the saved requirements operational checks against the active lab and report actual PASS/FAIL evidence.'),
    function('inspect_run', 'Read the actual local deployment/verification logs and failure evidence for the active project. Call this FIRST for deployment failure questions. Omit run_id for its latest deployment, or supply a recorded deployment or agent run ID. Read-only; no console access or GNS3 project-file guessing is needed.',
             {'run_id': {'type': 'string'}}),
    function('device_show_run', 'Run read-only Cisco show commands over the app\'s authenticated management SSH sessions. Prefer this over unreliable console-based diagnostics for saved devices.',
             {'project_id': {'type': 'string'}, 'device_configs': {'type': 'array', 'items': {
                 'type': 'object', 'properties': {'device_name': {'type': 'string'}, 'commands': {
                     'type': 'array', 'items': {'type': 'string'}}},
                 'required': ['device_name', 'commands'], 'additionalProperties': False}}}, ['device_configs']),
]


def show_devices(requirements, device_configs):
    from nssa.lab import connection
    from nssa.steps.ssh import read_output

    intent.validate(requirements)
    if not device_configs:
        raise ValueError('device_configs must name at least one saved network device.')
    devices = intent.network_devices(requirements)

    def one(config):
        name = config['device_name']
        commands = config['commands']
        if name not in devices:
            return {'device_name': name, 'status': 'failed', 'error': 'Device is not a saved IOS device in the active project.'}
        if not commands or any(not re.fullmatch(r'show\s+[^\r\n]+', command) for command in commands):
            return {'device_name': name, 'status': 'failed', 'error': 'Supply one or more read-only IOS show commands.'}
        try:
            output = []
            with connection(devices[name], ssh_strict=True, system_host_keys=True) as cli:
                cli.enable()
                for command in commands:
                    raw = read_output(cli, command)
                    if re.search(r'% (?:Invalid|Error|Incomplete|Ambiguous)', raw):
                        raise ValueError(raw)
                    output.append(command + '\n' + raw)
            return {'device_name': name, 'status': 'success', 'output': '\n'.join(output), 'diagnostic_commands': commands}
        except Exception as exc:
            return {'device_name': name, 'status': 'failed', 'error': str(exc)}

    with ThreadPoolExecutor(max_workers=min(4, len(device_configs))) as pool:
        results = list(pool.map(one, device_configs))
    return {'ok': all(item['status'] == 'success' for item in results), 'result': mcp_client.clean(results)}


class Workflows:
    def __init__(self, gateway, state, key, model_id, provider_id, progress=lambda x:None):
        self.gateway = gateway
        self.state = state
        self.key, self.model, self.provider = key, model_id, provider_id
        self.progress = progress

    def draft(self):
        proposal = self.state.get('proposal')
        if proposal and tuple(self.state.get('scope', ())) != workspace.identity(self.gateway.current):
            raise ValueError('The draft belongs to another project. Design a new draft for this project.')
        if proposal and self.state.get('base_sha') != intent.fingerprint(self.gateway.current):
            raise ValueError('Saved requirements changed. Refresh the design draft before applying it.')
        return proposal

    def apply(self):
        proposal = self.draft()
        if proposal:
            workspace.save(proposal['requirements'], expected_sha=self.state['base_sha'])
            self.gateway.current = workspace.active()
            self.state['proposal'] = None
        return self.gateway.current

    async def call(self, name, arguments):
        if name == 'device_show_run':
            target = arguments.get('project_id')
            current = self.gateway.current.get('gns3', {})
            if target and target not in {current.get('project_id'), current.get('project_name')}:
                raise ValueError('SSH diagnostics are available only for the active project. Open that project first.')
            return await asyncio.to_thread(show_devices, deepcopy(self.gateway.current), arguments['device_configs'])
        if name == 'inspect_run':
            from nssa.diagnostics import inspect_run
            return {'ok': True, 'result': inspect_run(self.gateway.current,arguments.get('run_id'))}
        if name == 'build_endpoint_image':
            from nssa.lab import ensure_endpoint_image
            result = await asyncio.to_thread(ensure_endpoint_image, progress=self.progress, rebuild=arguments.get('rebuild',False))
            return {'ok': True, 'result': result}
        if name == 'design_network':
            draft = self.state.get('proposal')
            if (tuple(self.state.get('scope', ())) != workspace.identity(self.gateway.current) or
                    self.state.get('base_sha') != intent.fingerprint(self.gateway.current)):
                draft = None
            base = draft['requirements'] if draft else self.gateway.current
            # A failed refinement must not leave an older proposal actionable.
            self.state['proposal'] = None
            result = await asyncio.to_thread(planner.propose, deepcopy(base),
                         [{'role': 'user', 'content': arguments['request']}], self.key, self.model, self.provider)
            ready = result['requirements'] is not None
            if ready:
                self.state.update(proposal=result, scope=workspace.identity(self.gateway.current),
                                  base_sha=intent.fingerprint(self.gateway.current))
            body = {'message': result['message'], 'assumptions': result['assumptions'], 'draft_ready': ready,
                    'devices': list(result['requirements']['devices']) if ready else []}
            if not ready:
                return {'ok': False, 'error': result['message'], 'result': body,
                        'guidance': 'No draft was produced. Ask the user the question in the error and wait. Do not call design_network again with the same request.'}
            return {'ok': True, 'result': body}
        if name == 'save_requirements':
            self.apply()
            return {'ok': True, 'result': 'Requirements saved for the active project.'}
        if name == 'set_device_template':
            draft = self.draft()
            d = deepcopy(draft['requirements'] if draft else self.gateway.current)
            device = arguments['device']
            if device not in d['devices']:raise ValueError('The device is not in the current design.')
            d['devices'][device].setdefault('gns3', {})['template_id'] = arguments['template_id']
            intent.validate(d)
            if draft:self.state['proposal']['requirements'] = d
            else:
                workspace.save(d, expected_sha=intent.fingerprint(self.gateway.current))
                self.gateway.current = workspace.active()
            return {'ok': True, 'result': 'Device template binding updated.'}
        if name == 'deploy_lab' and arguments.get('request'):
            from nssa.lab_run import finish_request
            d = deepcopy(self.apply())
            intent.validate(d, allow_draft=True)
            try:
                result = await asyncio.to_thread(finish_request, d,
                    [{'role': 'user', 'content': arguments['request']}], self.key, self.model, self.provider,
                    progress=self.progress)
            finally:
                self.gateway.current = workspace.active()
        else:
            d = deepcopy(self.apply())
            intent.validate(d)
            if name == 'generate_ansible':
                result, provenance = await asyncio.to_thread(ai.generate, d, self.key, self.model, self.provider)
                write_artifacts(d, ROOT/'ansible', result['host_vars'], provenance)
                return {'ok': True, 'result': {'message': 'Ansible artifacts generated and validated.', 'devices': list(result['host_vars'])}}
            if name == 'prepare_lab':
                try:
                    result = await asyncio.to_thread(automation.prepare, d, self.progress)
                finally:
                    self.gateway.current = workspace.active()
            elif name == 'deploy_lab':
                try:
                    result = await asyncio.to_thread(automation.deploy, d, self.progress,
                                 key=self.key, model_id=self.model, provider_id=self.provider)
                finally:
                    self.gateway.current = workspace.active()
            elif name == 'verify_lab':
                from nssa.runner import verify
                result = await asyncio.to_thread(verify, d, self.progress)
            else:raise ValueError('Unknown application workflow.')
        verified = result.get('verified') is True
        counts = result.get('verification_counts') or {}
        checked = result.get('status') == 'passed' and counts.get('total') and counts.get('passed') == counts.get('total')
        return {'ok': result.get('status') == 'prepared' or verified or checked, 'result': result}
