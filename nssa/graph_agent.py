"""LangGraph orchestration for the Network Lab agent."""
from copy import deepcopy
from datetime import datetime, timezone
import json
import time

from langchain.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_deepseek import ChatDeepSeek
from langchain_openrouter import ChatOpenRouter
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, MessagesState, START, StateGraph
from jsonschema import ValidationError, validate as validate_schema

from nssa import agent_workflows, mcp_client, workspace
from nssa.runner import OperationStopped, checkpoint


MAX_ROUNDS = 32
MAX_CALLS = 128
SELECTION = {'project_create', 'project_open'}
LAB_TOOLS = {'deploy_lab', 'verify_lab'}


class AgentState(MessagesState, total=False):
    calls: int
    failed_requests: dict
    lab_verified: bool | None
    unresolved_switch: str | None
    completed_design: bool
    new_project_required: bool
    terminal: bool
    final_message: str | None
    verified_override: bool | None
    node_file_failures: int
    last_error: str | None


def chat_model(selected, key, model_id):
    options = {'model': model_id, 'api_key': key, 'base_url': _base_url(selected),
               'temperature': 0, 'max_tokens': 8192, 'timeout': 180, 'max_retries': 2}
    if selected == 'deepseek':
        return ChatDeepSeek(**options, default_headers={'X-Title': 'Network Lab MCP Agent'})
    return ChatOpenRouter(**options, app_title='Network Lab MCP Agent')


def _base_url(selected):
    from nssa.settings import base_url
    return base_url(selected)


def _read_only(name):
    if name in {'inspect_run', 'server_statistics'}:return True
    return name.endswith(('_list', '_get', '_read', '_statistics', '_images'))


def _achieved(name, result):
    if not result.get('ok'):return False
    if name == 'design_network':
        payload = result.get('result') if isinstance(result.get('result'), dict) else {}
        return payload.get('draft_ready') is True
    return True


def _lab_verified(name, result):
    payload = result.get('result') if isinstance(result.get('result'), dict) else {}
    if name == 'deploy_lab':return payload.get('verified') is True
    counts = payload.get('verification_counts') or {}
    return payload.get('status') == 'passed' and counts.get('total') and counts.get('passed') == counts.get('total')


def _error(result):
    if result.get('error'):return str(result['error'])
    if result.get('result') and not result.get('ok'):return str(result['result'])
    return 'The tool returned an unsuccessful result.'


def _model_error(exc):
    status = getattr(exc, 'status_code', None)
    labels = {401: 'API key rejected.', 402: 'The selected model needs credits.', 429: 'Rate limit reached. Try again shortly.'}
    detail = labels.get(status, mcp_client.error_detail(exc))
    return ValueError(detail)


def build_graph(model, gateway, workflows, app_tools, turn_id, events, progress, audit):
    native_tools = [tool for tool in gateway.schemas() if tool['function']['name'] not in app_tools]
    bound = model.bind_tools(native_tools + deepcopy(agent_workflows.TOOLS))

    async def model_node(state):
        checkpoint()
        if state.get('calls', 0) >= MAX_ROUNDS:
            detail = state.get('last_error') or 'No tool error was recorded.'
            return {'terminal': True, 'verified_override': False,
                    'final_message': 'The agent stopped after reaching the model-call budget. Last recorded issue: ' + detail}
        try:
            response = await bound.ainvoke(state['messages'])
        except Exception as exc:
            raise _model_error(exc) from exc
        checkpoint()
        if response.response_metadata.get('finish_reason') == 'length':
            raise ValueError('The assistant reached its response limit. Check the action history before continuing.')
        update = {'messages': [response], 'calls': state.get('calls', 0) + 1}
        if response.tool_calls:return update
        content = response.content
        if not isinstance(content, str) or not content.strip():raise ValueError('The assistant returned an empty reply.')
        return {**update, 'terminal': True, 'final_message': content}

    async def tool_node(state):
        from nssa.lab_agent import _active_name, _repeated_stop, _retry_guidance, _selection_guidance
        failed_requests = deepcopy(state.get('failed_requests', {}))
        lab_verified = state.get('lab_verified')
        unresolved_switch = state.get('unresolved_switch')
        completed_design = state.get('completed_design', False)
        new_project_required = state.get('new_project_required', False)
        file_failures = state.get('node_file_failures', 0)
        terminal = False;final_message = None;verified_override = None;last_error = state.get('last_error')
        output = []
        for call in state['messages'][-1].tool_calls:
            checkpoint()
            if len(events) >= MAX_CALLS:
                terminal = True;verified_override = False
                final_message = 'The agent stopped at its action budget. Last recorded issue: ' + str(last_error)
                break
            name = call['name'];call_started = time.monotonic()
            progress({'kind': 'tool', 'tool': name, 'status': 'running'})
            audit(turn_id, {'tool': name, 'status': 'started', 'project_id': gateway.project,
                            'started_at': datetime.now(timezone.utc).isoformat()})
            repeated = 0;request_key = None
            try:
                arguments = call.get('args') or {}
                if not isinstance(arguments, dict):raise TypeError('Tool arguments must be an object.')
                request_key = name + '\n' + json.dumps(arguments, sort_keys=True)
                prior = failed_requests.get(request_key)
                if prior:
                    repeated = prior['attempts'] + 1
                    result = {**deepcopy(prior['result']), 'retry_blocked': True, 'guidance': _retry_guidance(name)}
                elif unresolved_switch and name not in SELECTION and not _read_only(name):
                    raise ValueError(f'The project switch failed, so this action was not run. The active project is still {_active_name(gateway)}. {unresolved_switch}')
                elif new_project_required and name != 'project_create' and not _read_only(name):
                    raise ValueError('This request requires a brand-new GNS3 project. Create and bind a new unique project first; do not open or modify an existing project.')
                elif completed_design and name == 'design_network':
                    raise ValueError('A validated draft already exists. Present it or continue with the requested save/deployment; do not redesign it in this run.')
                elif name in app_tools:
                    try:validate_schema(arguments, app_tools[name]['parameters'])
                    except ValidationError as exc:raise ValueError('Invalid tool arguments: ' + exc.message) from exc
                    if workspace.identity(workspace.active()) != workspace.identity(gateway.current):
                        raise ValueError('The active project changed. Inspect the current project first.')
                    result = await workflows.call(name, arguments)
                else:
                    previous = workspace.identity(gateway.current)
                    result = await gateway.call(name, arguments)
                    if workspace.identity(gateway.current) != previous:
                        workflows.state.clear()
                        result['workspace_notice'] = 'This is now the active app project. Earlier saved-design context belongs to the previous project; inspect this project before editing.'
            except OperationStopped:
                raise
            except (ValueError, TypeError) as exc:
                result = {'ok': False, 'error': mcp_client.clean(str(exc))[:1000]}
                if getattr(exc, 'issues', None):result['issues'] = mcp_client.clean(exc.issues)
            except Exception as exc:
                event = {'kind': 'tool', 'tool': name, 'status': 'unknown', 'seconds': round(time.monotonic() - call_started, 2)}
                events.append(event);progress(event)
                audit(turn_id, {**event, 'error': 'Connection interrupted; inspect state before retrying.'})
                raise ValueError(f'The connection stopped during {name}. Its outcome is uncertain; inspect the lab before retrying. Run {turn_id}.') from exc
            checkpoint()
            if name in LAB_TOOLS:lab_verified = _lab_verified(name, result)
            if name in SELECTION:
                if result.get('ok'):
                    unresolved_switch = None
                    if name == 'project_create':new_project_required = False
                else:
                    result.setdefault('guidance', _selection_guidance(result))
                    unresolved_switch = result.get('error') or result.get('guidance')
            achieved = _achieved(name, result)
            if name == 'design_network' and achieved:completed_design = True
            event = {'kind': 'tool', 'tool': name, 'status': 'succeeded' if achieved else 'failed',
                     'seconds': round(time.monotonic() - call_started, 2)}
            events.append(event);progress(event);audit(turn_id, {**event, 'result': result})
            if achieved and not _read_only(name):failed_requests.clear()
            elif not achieved and request_key:
                failed_requests[request_key] = {'attempts': repeated or 1, 'result': deepcopy(result)}
            if not achieved:last_error = _error(result)
            if name == 'node_file_get':file_failures = 0 if achieved else file_failures + 1
            elif name == 'node_file_list' and achieved:file_failures = 0
            payload = json.dumps(result, default=str)
            if len(payload) > 30000:payload = json.dumps({'truncated': True, 'ok': result.get('ok'), 'excerpt': payload[:28000], 'hint': 'Request fewer nodes or fields.'})
            output.append(ToolMessage(content=payload, tool_call_id=call['id']))
            if name in {'deploy_lab', 'prepare_lab', 'project_open', 'project_create'} and 'another lab operation is running' in str(result.get('error', '')).lower():
                terminal = True;verified_override = False
                final_message = 'The requested action could not acquire the lab-operation lock. The run was stopped instead of retrying the same action. Wait for the active operation to finish, then retry.'
            elif name == 'node_file_get' and file_failures >= 2:
                terminal = True;verified_override = False
                final_message = ('Stopped after repeated node_file_get failures. Do not guess node filenames: use inspect_run for controller-side '
                                 'Ansible logs and paths returned by node_file_list for node files. Last error: ' + _error(result))
            elif repeated >= 3:
                terminal = True;verified_override = False if lab_verified is None else lab_verified
                final_message = _repeated_stop(name, result, gateway.current)
            if terminal:break
        return {'messages': output, 'failed_requests': failed_requests, 'lab_verified': lab_verified,
                'unresolved_switch': unresolved_switch, 'completed_design': completed_design,
                'new_project_required': new_project_required, 'node_file_failures': file_failures,
                'terminal': terminal, 'final_message': final_message,
                'verified_override': verified_override, 'last_error': last_error}

    builder = StateGraph(AgentState)
    builder.add_node('model', model_node);builder.add_node('tools', tool_node)
    builder.add_edge(START, 'model')
    builder.add_conditional_edges('model', lambda state: END if state.get('terminal') else 'tools')
    builder.add_conditional_edges('tools', lambda state: END if state.get('terminal') else 'model')
    return builder


async def execute(current, initial_messages, context, key, model_id, selected, turn_id, events, progress, state, runtime, audit):
    frozen = deepcopy(current)
    async with mcp_client.connect(frozen, managed_lock=True) as gateway:
        workflows = agent_workflows.Workflows(gateway, state, key, model_id, selected, progress=progress)
        app_tools = {t['function']['name']: t['function'] for t in agent_workflows.TOOLS}
        model = chat_model(selected, key, model_id)
        builder = build_graph(model, gateway, workflows, app_tools, turn_id, events, progress, audit)
        progress({'kind': 'connected', 'tools': len(gateway.catalog) + len(agent_workflows.TOOLS)})
        runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
        database = runtime / 'langgraph-checkpoints.sqlite'
        async with AsyncSqliteSaver.from_conn_string(str(database)) as checkpointer:
            graph = builder.compile(checkpointer=checkpointer)
            config = {'configurable': {'thread_id': turn_id}, 'recursion_limit': MAX_ROUNDS * 4}
            initial = {'messages': [SystemMessage(content=context['system']), HumanMessage(content=context['network']), *initial_messages],
                       'calls': 0, 'failed_requests': {}, 'lab_verified': None,
                       'completed_design': False, 'new_project_required': context['new_project_required'],
                       'node_file_failures': 0}
            result = await graph.ainvoke(initial, config=config)
        for path in [database, database.with_suffix('.sqlite-wal'), database.with_suffix('.sqlite-shm')]:
            if path.exists():path.chmod(0o600)
        verified = result.get('verified_override')
        if verified is None:verified = result.get('lab_verified')
        output = {'message': mcp_client.clean(result.get('final_message') or 'The graph ended without a final response.'),
                  'events': events, 'run_id': turn_id, 'active_project': workspace.identity(gateway.current),
                  'proposal': state.get('proposal'), 'engine': 'langgraph', 'checkpoint_thread_id': turn_id}
        if verified is not None:output['verified'] = verified
        return output
