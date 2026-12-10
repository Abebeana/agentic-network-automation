import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import json
from types import SimpleNamespace

import httpx
import pytest
from mcp.types import CallToolResult, TextContent

from nssa import graph_agent, intent, lab_agent, mcp_client, workspace
from nssa.settings import ROOT


@pytest.fixture
def current(monkeypatch):
    d = intent.load(ROOT/'examples/mvp.yaml')
    d['gns3'].update(url='http://localhost:3081/v3', project_id='11111111-1111-4111-8111-111111111111')
    monkeypatch.setattr(workspace, 'active', lambda: deepcopy(d))
    return d


def tool(name='node_list'):
    return SimpleNamespace(name=name, description='Read nodes', inputSchema={
        'type': 'object', 'properties': {'project_id': {'type': 'string'}, 'fields': {'type': 'array', 'items': {'type': 'string'}}},
        'required': ['project_id']})


class Session:
    def __init__(self, payload=None, payloads=None):
        self.calls=[];self.payloads=list(payloads) if payloads is not None else None
        self.payload=payload or {'nodes': [{'name': 'R1', 'status': 'stopped'}], 'count': 1}
    async def call_tool(self, name, args, **kwargs):
        self.calls.append((name, args))
        payload=self.payloads.pop(0) if self.payloads is not None else self.payload
        return CallToolResult(content=[TextContent(type='text', text=json.dumps(payload))])


def test_gateway_exposes_native_catalog_and_defaults_project_without_blocking_explicit_target(current):
    session=Session();catalog=[tool(),tool('project_delete'),tool('drawing_create_text'),tool('image_list')]
    g=mcp_client.Gateway(current, session, catalog)
    assert {s['function']['name'] for s in g.schemas()} == {t.name for t in catalog}
    schema=g.schemas()[0]['function']['parameters']
    assert 'project_id' in schema['properties'] and 'project_id' not in schema['required']
    assert asyncio.run(g.call('node_list', {'fields': ['name']}))['ok']
    assert session.calls[-1][1]['project_id']==current['gns3']['project_id']
    assert asyncio.run(g.call('node_list', {'project_id':'another-requested-project'}))['ok']
    assert session.calls[-1][1]['project_id']=='another-requested-project'
    with pytest.raises(ValueError,match='not available'):asyncio.run(g.call('invented_tool',{}))
    assert len(session.calls)==2


def test_project_discovery_does_not_require_active_project(current):
    current['gns3']['project_id']=None
    native=SimpleNamespace(name='project_list',description='List projects',inputSchema={'type':'object','properties':{}})
    session=Session({'projects':[{'name':'School','project_id':'project-1'}]})
    g=mcp_client.Gateway(current,session,[native])
    assert asyncio.run(g.call('project_list',{}))['result']['projects'][0]['name']=='School'
    assert session.calls==[('project_list',{})]


def test_native_project_create_updates_workspace_and_subsequent_default(current,monkeypatch):
    selected=deepcopy(current)
    metadata={'name':'Created lab','project_id':'33333333-3333-4333-8333-333333333333'}
    def activate(url,meta,**kwargs):
        selected['gns3'].update(url=url,project_name=meta['name'],project_id=meta['project_id'])
        return deepcopy(selected)
    monkeypatch.setattr(workspace,'activate',activate)
    monkeypatch.setattr(workspace,'active',lambda:deepcopy(selected))
    native=SimpleNamespace(name='project_create',description='Create project',inputSchema={
        'type':'object','properties':{'name':{'type':'string'}},'required':['name']})
    session=Session(metadata);g=mcp_client.Gateway(current,session,[native,tool()])
    result=asyncio.run(g.call('project_create',{'name':'Created lab'}))
    assert result['active_project']['project_id']==metadata['project_id']
    asyncio.run(g.call('node_list',{}))
    assert session.calls[-1][1]['project_id']==metadata['project_id']


def test_project_change_prevents_tool_execution(current,monkeypatch):
    session=Session();g=mcp_client.Gateway(current,session,[tool()])
    other=deepcopy(current);other['gns3']['project_id']='22222222-2222-4222-8222-222222222222'
    monkeypatch.setattr(workspace,'active',lambda:other)
    with pytest.raises(ValueError,match='changed'):asyncio.run(g.call('node_list',{}))
    assert not session.calls


def test_in_band_device_failures_and_credentials_are_not_hidden(current):
    payload={'results':[{'status':'failed','error':'Console unavailable','password':'DO_NOT_SEND',
                        'output':'interface Gi0/0\n username automation secret 5 HIDDEN_HASH\n ip address 10.0.0.1 255.255.255.0'}]}
    g=mcp_client.Gateway(current,Session(payload),[tool()])
    result=asyncio.run(g.call('node_list',{}))
    assert not result['ok']
    assert 'DO_NOT_SEND' not in json.dumps(result) and 'HIDDEN_HASH' not in json.dumps(result)
    assert '10.0.0.1' in json.dumps(result) and 'Console unavailable' in json.dumps(result)


class Completion:
    def __init__(self, rounds):
        self.rounds=list(rounds);self.seen=[]
    async def __aenter__(self):return self
    async def __aexit__(self,*args):return None
    async def post(self,url,headers=None,json=None):
        self.seen.append(json)
        body={'choices':[{'finish_reason':'stop','message':self.rounds.pop(0)}]}
        return SimpleNamespace(status_code=200,json=lambda: body)


def scripted_agent(monkeypatch, current, rounds, payload=None, payloads=None, catalog=None):
    from langchain.messages import AIMessage
    session=Session(payload, payloads)
    catalog=catalog or [SimpleNamespace(name='project_list',description='List projects',inputSchema={'type':'object','properties':{}})]
    gateway=mcp_client.Gateway(current,session,catalog)
    clients=[]
    class Model:
        def __init__(self):self.rounds=list(rounds);self.seen=[];self.tools=[]
        def bind_tools(self,tools):
            self.tools=deepcopy(tools);self.seen.append({'tools':self.tools});return self
        async def ainvoke(self,messages):
            self.seen.append({'messages':messages,'tools':self.tools})
            raw=self.rounds.pop(0);calls=[]
            for call in raw.get('tool_calls') or []:
                calls.append({'name':call['function']['name'],'args':json.loads(call['function']['arguments'] or '{}'),
                              'id':call['id'],'type':'tool_call'})
            return AIMessage(content=raw.get('content') or '',tool_calls=calls)
    def selected_model(*args):
        model=Model();clients.append(model);return model
    @asynccontextmanager
    async def connect(value,**kwargs):
        gateway.managed_lock=kwargs.get('managed_lock',False)
        yield gateway
    monkeypatch.setattr(lab_agent.mcp_client,'connect',connect)
    monkeypatch.setattr(graph_agent,'chat_model',selected_model)
    return session,clients


def test_project_question_calls_the_gns3_catalog(current,monkeypatch,tmp_path):
    monkeypatch.setattr(lab_agent,'RUNTIME',tmp_path)
    monkeypatch.setattr('nssa.runner.RUNTIME',tmp_path)
    session,clients=scripted_agent(monkeypatch,current,[
        {'role':'assistant','content':None,'tool_calls':[{'id':'call-1','type':'function','function':{'name':'project_list','arguments':'{}'}}]},
        {'role':'assistant','content':'GNS3 projects: School.'},
    ],{'projects':[{'name':'School'}]})
    result=lab_agent.run(current,[{'role':'user','content':'What projects are available?'}],key='fake-key')
    assert session.calls==[('project_list',{})]
    assert result['message']=='GNS3 projects: School.' and 'verified' not in result
    assert result['engine']=='langgraph' and result['checkpoint_thread_id']==result['run_id']
    assert (tmp_path/'langgraph-checkpoints.sqlite').is_file()
    offered={item['function']['name'] for item in clients[0].seen[0]['tools']}
    assert 'project_list' in offered and 'deploy_lab' in offered and 'design_network' in offered
    saved=json.loads(next((tmp_path/'agent-runs').glob('*.jsonl')).read_text().strip().splitlines()[-1])
    assert saved['status']=='complete'


def test_workflow_lock_allows_nested_operations_but_blocks_other_turns(tmp_path,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from nssa import runner
    monkeypatch.setattr(runner,'RUNTIME',tmp_path)
    def independent():
        with pytest.raises(ValueError,match='Another lab operation'):
            with runner.exclusive():pass
    with runner.exclusive(reentrant=True):
        with runner.exclusive():pass
        with ThreadPoolExecutor(max_workers=1) as pool:pool.submit(independent).result()
    with runner.exclusive():pass


def test_design_workflow_retains_a_validated_draft(current,monkeypatch):
    from nssa import agent_workflows
    monkeypatch.setattr('nssa.planner.propose',lambda *a,**k:{'message':'Draft ready.','requirements':deepcopy(current),'assumptions':[]})
    async def inline(function,*args):return function(*args)
    monkeypatch.setattr(agent_workflows.asyncio,'to_thread',inline)
    state={};gateway=mcp_client.Gateway(current,Session(),[tool()])
    workflow=agent_workflows.Workflows(gateway,state,'fake-key','test-model','deepseek')
    result=asyncio.run(workflow.call('design_network',{'request':'Keep the current network.'}))
    assert result['ok'] and result['result']['draft_ready']
    assert state['proposal']['requirements']==current
    assert state['base_sha']==intent.fingerprint(current)


def test_failed_design_refinement_clears_previous_actionable_draft(current,monkeypatch):
    from nssa import agent_workflows
    state={'proposal':{'requirements':deepcopy(current)},'scope':workspace.identity(current),'base_sha':intent.fingerprint(current)}
    async def inline(function,*args):return function(*args)
    def reject(*args,**kwargs):raise ValueError('Invalid refined design.')
    monkeypatch.setattr(agent_workflows.asyncio,'to_thread',inline)
    monkeypatch.setattr('nssa.planner.propose',reject)
    workflow=agent_workflows.Workflows(mcp_client.Gateway(current,Session(),[tool()]),state,'fake-key','model','deepseek')
    with pytest.raises(ValueError,match='Invalid refined'):asyncio.run(workflow.call('design_network',{'request':'Refine this.'}))
    assert state['proposal'] is None


def test_default_chat_handles_project_questions_without_a_mode_switch(current,monkeypatch,isolated_agent_tasks):
    from streamlit.testing.v1 import AppTest
    monkeypatch.setattr('ui.pages.requirements',lambda:current)
    monkeypatch.setattr('ui.lab_assistant.api_key',lambda *_:'fake-key')
    calls=[]
    def respond(d,messages,*args,**kwargs):
        calls.append(messages[-1]['content'])
        return {'message':'GNS3 projects: School, Branch.','active_project':workspace.identity(d)}
    monkeypatch.setattr(lab_agent,'run',respond)
    def page():
        from ui.assistant import requirements_dialog
        requirements_dialog()
    app=AppTest.from_function(page,default_timeout=30).run()
    assert not app.exception and len(app.chat_input)==1 and not app.tabs
    app.chat_input[0].set_value('tell me what projects are available').run()
    assert not app.exception
    for future in isolated_agent_tasks.futures.values():future.result(timeout=3)
    app.run()
    assert calls==['tell me what projects are available']
    assert any('GNS3 projects: School, Branch.' in m.value for m in app.markdown)


def test_deploy_tool_is_not_successful_without_verification(current,monkeypatch,tmp_path):
    from nssa import agent_workflows
    monkeypatch.setattr(lab_agent,'RUNTIME',tmp_path)
    monkeypatch.setattr('nssa.runner.RUNTIME',tmp_path)
    async def failed_call(self,name,arguments):
        assert name=='deploy_lab' and arguments=={}
        return {'ok':False,'result':{'verified':False,'status':'failed','device':'Border','message':'ssh failed on Border'}}
    monkeypatch.setattr(agent_workflows.Workflows,'call',failed_call)
    scripted_agent(monkeypatch,current,[
        {'role':'assistant','content':None,'tool_calls':[{'id':'call-1','type':'function','function':{'name':'deploy_lab','arguments':'{}'}}]},
        {'role':'assistant','content':'The lab stopped on Border.'},
    ])
    result=lab_agent.run(current,[{'role':'user','content':'Finish the current lab.'}],key='fake-key')
    saved=json.loads(next((tmp_path/'agent-runs').glob('*.jsonl')).read_text().strip().splitlines()[-1])
    assert result['verified'] is False and 'Border' in result['message'] and saved['status']=='failed'


def test_image_build_workflow_can_run_without_a_complete_design(current,monkeypatch):
    from nssa import agent_workflows, lab
    async def inline(function,*args,**kwargs):return function(*args,**kwargs)
    monkeypatch.setattr(agent_workflows.asyncio,'to_thread',inline)
    current['devices']={};calls=[]
    def build(**kwargs):
        calls.append(kwargs)
        return {'status':'ready','image':'nssa/host:1','built':True}
    monkeypatch.setattr(lab,'ensure_endpoint_image',build)
    workflow=agent_workflows.Workflows(mcp_client.Gateway(current,Session(),[]),{},'test-key','model','deepseek')
    result=asyncio.run(workflow.call('build_endpoint_image',{'rebuild':True}))
    assert result['ok'] and calls[0]['rebuild'] is True


def test_transport_exception_groups_retain_actual_causes():
    error=ExceptionGroup('unhandled errors in a TaskGroup',[
        ExceptionGroup('nested',[httpx.ReadTimeout('MCP SSE timed out')]),ValueError('Provider response was invalid')])
    detail=mcp_client.error_detail(error)
    assert 'ReadTimeout: MCP SSE timed out' in detail
    assert 'ValueError: Provider response was invalid' in detail


def test_design_without_a_draft_is_not_success(current,monkeypatch):
    from nssa import agent_workflows
    async def inline(function,*args,**kwargs):return function(*args,**kwargs)
    monkeypatch.setattr(agent_workflows.asyncio,'to_thread',inline)
    monkeypatch.setattr('nssa.planner.propose',lambda *a,**k:{'message':'Which departments need isolation?','requirements':None,'assumptions':[]})
    state={'proposal':{'requirements':deepcopy(current)}}
    workflow=agent_workflows.Workflows(mcp_client.Gateway(current,Session(),[tool()]),state,'fake-key','model','deepseek')
    result=asyncio.run(workflow.call('design_network',{'request':'Build a hospital network.'}))
    assert result['ok'] is False and result['result']['draft_ready'] is False and state['proposal'] is None
    assert 'Which departments' in result['error']


def test_failed_project_switch_does_not_change_the_current_lab(current,monkeypatch,tmp_path):
    monkeypatch.setattr(lab_agent,'RUNTIME',tmp_path)
    monkeypatch.setattr('nssa.runner.RUNTIME',tmp_path)
    designed=[]
    def propose(*args,**kwargs):
        designed.append(args)
        return {'message':'Draft ready.','requirements':deepcopy(current),'assumptions':[]}
    monkeypatch.setattr('nssa.agent_workflows.planner.propose',propose)
    native=SimpleNamespace(name='project_create',description='Create project',inputSchema={
        'type':'object','properties':{'name':{'type':'string'}},'required':['name']})
    session,clients=scripted_agent(monkeypatch,current,[
        {'role':'assistant','content':None,'tool_calls':[{'id':'c1','type':'function','function':{'name':'project_create','arguments':'{"name":"New-Lab"}'}}]},
        {'role':'assistant','content':None,'tool_calls':[{'id':'c2','type':'function','function':{'name':'design_network','arguments':'{"request":"Build it"}'}}]},
        {'role':'assistant','content':'Stopped on the current project.'},
    ],payload={'error':'Another lab operation is running. Wait for it to finish.'},catalog=[native])
    result=lab_agent.run(current,[{'role':'user','content':'Create a new lab and design it.'}],key='fake-key')
    assert session.calls==[('project_create',{'name':'New-Lab'})] and designed==[]
    assert result['message']=='Stopped on the current project.'
    saved='\n'.join((tmp_path/'agent-runs').glob('*.jsonl').__iter__().__next__().read_text().splitlines())
    assert 'still' in saved and 'design_network' in saved


def test_opening_the_project_after_a_failed_switch_allows_design(current,monkeypatch,tmp_path):
    monkeypatch.setattr(lab_agent,'RUNTIME',tmp_path)
    monkeypatch.setattr('nssa.runner.RUNTIME',tmp_path)
    designed=[]
    def propose(*args,**kwargs):
        designed.append(args[1][-1]['content'])
        return {'message':'Draft ready.','requirements':deepcopy(current),'assumptions':[]}
    def activate(url,meta,**kwargs):
        current['gns3'].update(url=url,project_name=meta['name'],project_id=meta['project_id'])
        return deepcopy(current)
    monkeypatch.setattr('nssa.agent_workflows.planner.propose',propose)
    monkeypatch.setattr(workspace,'activate',activate)
    create=SimpleNamespace(name='project_create',description='Create project',inputSchema={'type':'object','properties':{'name':{'type':'string'}},'required':['name']})
    opened=SimpleNamespace(name='project_open',description='Open project',inputSchema={'type':'object','properties':{'project_id':{'type':'string'}},'required':['project_id']})
    session,clients=scripted_agent(monkeypatch,current,[
        {'role':'assistant','content':None,'tool_calls':[{'id':'c1','type':'function','function':{'name':'project_create','arguments':'{"name":"New-Lab"}'}}]},
        {'role':'assistant','content':None,'tool_calls':[{'id':'c2','type':'function','function':{'name':'project_open','arguments':'{"project_id":"33333333-3333-4333-8333-333333333333"}'}}]},
        {'role':'assistant','content':None,'tool_calls':[{'id':'c3','type':'function','function':{'name':'design_network','arguments':'{"request":"Build the new lab"}'}}]},
        {'role':'assistant','content':'Designed the selected project.'},
    ],payloads=[
        {'error':'Project "New-Lab" already exists'},
        {'name':'New-Lab','project_id':'33333333-3333-4333-8333-333333333333'},
    ],catalog=[create,opened])
    result=lab_agent.run(current,[{'role':'user','content':'Create or open New-Lab and design it.'}],key='fake-key')
    assert designed==['Build the new lab'] and result['message']=='Designed the selected project.'
    assert current['gns3']['project_name']=='New-Lab'


def test_read_only_success_does_not_forget_a_failed_switch(current,monkeypatch,tmp_path):
    monkeypatch.setattr(lab_agent,'RUNTIME',tmp_path)
    monkeypatch.setattr('nssa.runner.RUNTIME',tmp_path)
    create=SimpleNamespace(name='project_create',description='Create project',inputSchema={'type':'object','properties':{'name':{'type':'string'}},'required':['name']})
    listing=SimpleNamespace(name='project_list',description='List projects',inputSchema={'type':'object','properties':{}})
    session,clients=scripted_agent(monkeypatch,current,[
        {'role':'assistant','content':None,'tool_calls':[{'id':'c1','type':'function','function':{'name':'project_create','arguments':'{"name":"New-Lab"}'}}]},
        {'role':'assistant','content':None,'tool_calls':[{'id':'c2','type':'function','function':{'name':'project_list','arguments':'{}'}}]},
        {'role':'assistant','content':None,'tool_calls':[{'id':'c3','type':'function','function':{'name':'project_create','arguments':'{"name":"New-Lab"}'}}]},
        {'role':'assistant','content':'The same create is still blocked.'},
    ],payloads=[
        {'error':'Another lab operation is running. Wait for it to finish.'},
        {'projects':[{'name':'New-Lab'}]},
    ],catalog=[create,listing])
    result=lab_agent.run(current,[{'role':'user','content':'Create New-Lab.'}],key='fake-key')
    assert [name for name,args in session.calls]==['project_create','project_list']
    assert result['message']=='The same create is still blocked.'


def test_repeated_design_failure_reports_that_design_error(current,monkeypatch,tmp_path):
    from nssa.planner import DraftValidationError
    monkeypatch.setattr(lab_agent,'RUNTIME',tmp_path)
    monkeypatch.setattr('nssa.runner.RUNTIME',tmp_path)
    def propose(*args,**kwargs):raise DraftValidationError(['CORE: management interface is reserved.'])
    monkeypatch.setattr('nssa.agent_workflows.planner.propose',propose)
    call={'id':'c1','type':'function','function':{'name':'design_network','arguments':'{"request":"Build the same lab"}'}}
    scripted_agent(monkeypatch,current,[
        {'role':'assistant','content':None,'tool_calls':[{**call,'id':'c1'}]},
        {'role':'assistant','content':None,'tool_calls':[{**call,'id':'c2'}]},
        {'role':'assistant','content':None,'tool_calls':[{**call,'id':'c3'}]},
        {'role':'assistant','content':'This reply should not be reached.'},
    ])
    result=lab_agent.run(current,[{'role':'user','content':'Design the lab.'}],key='fake-key')
    assert 'design_network' in result['message'] and 'management interface is reserved' in result['message']
    assert 'Deployment run' not in result['message'] and 'No deployment failure' not in result['message']


def test_remote_project_create_that_does_not_bind_names_the_current_project(current,monkeypatch):
    def activate(url,meta,**kwargs):raise ValueError('Another lab operation is running. Wait for it to finish.')
    monkeypatch.setattr(workspace,'activate',activate)
    native=SimpleNamespace(name='project_create',description='Create project',inputSchema={
        'type':'object','properties':{'name':{'type':'string'}},'required':['name']})
    session=Session({'name':'New-Lab','project_id':'33333333-3333-4333-8333-333333333333'})
    gateway=mcp_client.Gateway(current,session,[native])
    with pytest.raises(ValueError,match='still on') as caught:
        asyncio.run(gateway.call('project_create',{'name':'New-Lab'}))
    assert 'New-Lab' in str(caught.value) and 'Open that project' in str(caught.value)


def test_run_inspection_does_not_require_complete_requirements(current,monkeypatch):
    from nssa import agent_workflows,diagnostics
    current['devices']={};calls=[]
    def inspect(d,run_id):
        calls.append(run_id)
        return {'summary':{'status':'failed'},'error_evidence':['host key mismatch']}
    monkeypatch.setattr(diagnostics,'inspect_run',inspect)
    workflow=agent_workflows.Workflows(mcp_client.Gateway(current,Session(),[]),{},'fake-key','model','deepseek')
    result=asyncio.run(workflow.call('inspect_run',{}))
    assert result['ok'] and result['result']['error_evidence']==['host key mismatch'] and calls==[None]


def test_deploy_request_runs_design_through_verification_in_one_workflow(current,monkeypatch):
    from nssa import agent_workflows
    calls=[]
    def finish(d,messages,key,model_id,provider_id,progress):
        calls.append((d,messages,key,model_id,provider_id))
        return {'status':'complete','verified':True,'verification_counts':{'passed':2,'total':2}}
    monkeypatch.setattr('nssa.lab_run.finish_request',finish)
    workflow=agent_workflows.Workflows(mcp_client.Gateway(current,Session(),[]),{},'key','model','deepseek')
    result=asyncio.run(workflow.call('deploy_lab',{'request':'Build and deploy the requested lab.'}))
    assert result['ok'] and result['result']['verified']
    assert calls[0][1]==[{'role':'user','content':'Build and deploy the requested lab.'}]
    assert calls[0][2:]==('key','model','deepseek')


def test_valid_design_is_not_regenerated_in_the_same_agent_run(current,monkeypatch,tmp_path):
    monkeypatch.setattr(lab_agent,'RUNTIME',tmp_path)
    monkeypatch.setattr('nssa.runner.RUNTIME',tmp_path)
    calls=[]
    def propose(*args,**kwargs):
        calls.append(args)
        return {'message':'Draft ready.','requirements':deepcopy(current),'assumptions':[]}
    monkeypatch.setattr('nssa.agent_workflows.planner.propose',propose)
    call={'type':'function','function':{'name':'design_network','arguments':'{"request":"Design the lab"}'}}
    scripted_agent(monkeypatch,current,[
        {'role':'assistant','content':None,'tool_calls':[{**call,'id':'c1'}]},
        {'role':'assistant','content':None,'tool_calls':[{**call,'id':'c2'}]},
        {'role':'assistant','content':'The validated draft is ready.'},
    ])
    result=lab_agent.run(current,[{'role':'user','content':'Design the lab.'}],key='fake-key')
    assert len(calls)==1
    assert [event['status'] for event in result['events']]==['succeeded','failed']
    assert result['proposal']['requirements']==current


def test_from_scratch_deploy_cannot_run_before_project_creation(current,monkeypatch,tmp_path):
    monkeypatch.setattr(lab_agent,'RUNTIME',tmp_path)
    monkeypatch.setattr('nssa.runner.RUNTIME',tmp_path)
    deployed=[]
    monkeypatch.setattr('nssa.lab_run.finish_request',lambda *a,**k:deployed.append(a))
    scripted_agent(monkeypatch,current,[
        {'role':'assistant','content':None,'tool_calls':[{'id':'c1','type':'function','function':{'name':'deploy_lab','arguments':'{"request":"Build it"}'}}]},
        {'role':'assistant','content':'A new project must be created first.'},
    ])
    result=lab_agent.run(current,[{'role':'user','content':'Build and deploy a completely new GNS3 project from scratch.'}],key='fake-key')
    assert deployed==[] and result['events'][0]['status']=='failed'


def test_from_scratch_deploy_creates_and_binds_project_then_runs_once(current,monkeypatch,tmp_path):
    monkeypatch.setattr(lab_agent,'RUNTIME',tmp_path)
    monkeypatch.setattr('nssa.runner.RUNTIME',tmp_path)
    metadata={'name':'New-Hospital','project_id':'33333333-3333-4333-8333-333333333333'}
    def activate(url,meta,**kwargs):
        current['gns3'].update(url=url,project_name=meta['name'],project_id=meta['project_id'])
        return deepcopy(current)
    monkeypatch.setattr(workspace,'activate',activate)
    deployed=[]
    def finish(d,messages,*args,**kwargs):
        deployed.append(messages)
        return {'status':'complete','verified':True,'verification_counts':{'passed':1,'total':1}}
    monkeypatch.setattr('nssa.lab_run.finish_request',finish)
    native=SimpleNamespace(name='project_create',description='Create project',inputSchema={
        'type':'object','properties':{'name':{'type':'string'}},'required':['name']})
    session,clients=scripted_agent(monkeypatch,current,[
        {'role':'assistant','content':None,'tool_calls':[{'id':'c1','type':'function','function':{'name':'project_create','arguments':'{"name":"New-Hospital"}'}}]},
        {'role':'assistant','content':None,'tool_calls':[{'id':'c2','type':'function','function':{'name':'deploy_lab','arguments':'{"request":"Build the hospital"}'}}]},
        {'role':'assistant','content':'The new hospital lab is verified.'},
    ],payload=metadata,catalog=[native])
    result=lab_agent.run(current,[{'role':'user','content':'Build and deploy a completely new GNS3 project from scratch.'}],key='fake-key')
    assert session.calls==[('project_create',{'name':'New-Hospital'})]
    assert deployed==[[{'role':'user','content':'Build the hospital'}]]
    assert result['verified'] is True
    assert [event['status'] for event in result['events']]==['succeeded','succeeded']


def test_operation_lock_failure_stops_without_repeated_deploy(current,monkeypatch,tmp_path):
    from nssa import agent_workflows
    monkeypatch.setattr(lab_agent,'RUNTIME',tmp_path)
    monkeypatch.setattr('nssa.runner.RUNTIME',tmp_path)
    calls=[]
    async def failed(self,name,arguments):
        calls.append(name)
        return {'ok':False,'error':'Another lab operation is running. Wait for it to finish.'}
    monkeypatch.setattr(agent_workflows.Workflows,'call',failed)
    scripted_agent(monkeypatch,current,[
        {'role':'assistant','content':None,'tool_calls':[{'id':'c1','type':'function','function':{'name':'deploy_lab','arguments':'{}'}}]},
    ])
    result=lab_agent.run(current,[{'role':'user','content':'Deploy the lab.'}],key='fake-key')
    assert calls==['deploy_lab'] and result['verified'] is False
    assert 'stopped instead of retrying' in result['message']


def test_real_deploy_worker_can_reenter_agent_operation_lock(current,monkeypatch,tmp_path):
    from nssa import agent_workflows,runner
    monkeypatch.setattr(lab_agent,'RUNTIME',tmp_path)
    monkeypatch.setattr(runner,'RUNTIME',tmp_path)
    def deploy(d,progress,*args,**kwargs):
        with runner.exclusive():pass
        progress({'kind':'step','step':'deploy','status':'complete'})
        return {'status':'complete','verified':True,'verification_counts':{'passed':1,'total':1}}
    monkeypatch.setattr(agent_workflows.automation,'deploy',deploy)
    events=[]
    scripted_agent(monkeypatch,current,[
        {'role':'assistant','content':None,'tool_calls':[{'id':'c1','type':'function','function':{'name':'deploy_lab','arguments':'{}'}}]},
        {'role':'assistant','content':'Deployment verified.'},
    ])
    result=lab_agent.run(current,[{'role':'user','content':'Deploy the lab.'}],key='fake-key',progress=events.append)
    assert result['verified'] is True and result['events'][0]['status']=='succeeded'
    assert {'kind':'step','step':'deploy','status':'complete'} in events


def test_project_creation_binds_the_requested_metadata_not_the_first_project(current,monkeypatch):
    selected=[]
    def activate(url,meta,**kwargs):
        selected.append(meta)
        current['gns3'].update(url=url,project_name=meta['name'],project_id=meta['project_id'])
        return deepcopy(current)
    monkeypatch.setattr(workspace,'activate',activate)
    native=SimpleNamespace(name='project_create',description='Create project',inputSchema={
        'type':'object','properties':{'name':{'type':'string'}},'required':['name']})
    payload={'projects':[{'name':'Other','project_id':'22222222-2222-4222-8222-222222222222'},
                         {'name':'Created lab','project_id':'33333333-3333-4333-8333-333333333333'}]}
    gateway=mcp_client.Gateway(current,Session(payload),[native])
    result=asyncio.run(gateway.call('project_create',{'name':'Created lab'}))
    assert selected==[payload['projects'][1]]
    assert result['active_project']['project_id']=='33333333-3333-4333-8333-333333333333'


def test_node_file_paths_are_preserved_while_credentials_are_removed():
    value={'files':[{'path':'project-files/qemu/node/startup-config.cfg','password':'private'}]}
    cleaned=mcp_client.clean(value)
    assert cleaned['files'][0]['path']=='project-files/qemu/node/startup-config.cfg'
    assert 'password' not in cleaned['files'][0]


def test_repeated_node_file_failures_stop_with_the_actual_error(current,monkeypatch,tmp_path):
    monkeypatch.setattr(lab_agent,'RUNTIME',tmp_path)
    monkeypatch.setattr('nssa.runner.RUNTIME',tmp_path)
    native=SimpleNamespace(name='node_file_get',description='Read a node file',inputSchema={
        'type':'object','properties':{'project_id':{'type':'string'},'path':{'type':'string'}},'required':['project_id','path']})
    def call(path):
        return {'role':'assistant','content':None,'tool_calls':[{'id':path,'type':'function','function':{
            'name':'node_file_get','arguments':json.dumps({'path':path})}}]}
    session,clients=scripted_agent(monkeypatch,current,[call('missing-one.cfg'),call('missing-two.cfg')],
        payload={'error':'404 file not found'},catalog=[native])
    result=lab_agent.run(current,[{'role':'user','content':'Inspect the failed lab.'}],key='fake-key')
    assert len(session.calls)==2 and result['verified'] is False
    assert 'repeated node_file_get failures' in result['message'] and '404 file not found' in result['message']
    assert 'turn limit' not in result['message']




def test_project_create_reenters_real_workspace_activation_lock(current,monkeypatch,tmp_path):
    monkeypatch.setattr(lab_agent,'RUNTIME',tmp_path)
    monkeypatch.setattr('nssa.runner.RUNTIME',tmp_path)
    monkeypatch.setattr(workspace,'_archive',lambda d:None)
    monkeypatch.setattr(workspace,'_write',lambda path,d:None)
    monkeypatch.setattr(workspace,'saved',lambda url,pid:None)
    def unexpected_reentry():
        raise AssertionError('The managed agent workspace must not acquire the lab lock again.')
    monkeypatch.setattr(workspace,'exclusive',unexpected_reentry)
    native=SimpleNamespace(name='project_create',description='Create project',inputSchema={
        'type':'object','properties':{'name':{'type':'string'}},'required':['name']})
    metadata={'name':'SmartFab-ITOT-E2E','project_id':'33333333-3333-4333-8333-333333333333'}
    session,clients=scripted_agent(monkeypatch,current,[
        {'role':'assistant','content':None,'tool_calls':[{'id':'c1','type':'function','function':{'name':'project_create','arguments':'{"name":"SmartFab-ITOT-E2E"}'}}]},
        {'role':'assistant','content':'Project created and bound.'},
    ],payload=metadata,catalog=[native])
    result=lab_agent.run(current,[{'role':'user','content':'Create a brand-new project and build it.'}],key='fake-key')
    assert session.calls==[('project_create',{'name':'SmartFab-ITOT-E2E'})]
    assert result['message']=='Project created and bound.'
    assert result['active_project']==('http://localhost:3081/v3','33333333-3333-4333-8333-333333333333')


def test_device_show_run_uses_strict_management_ssh(current,monkeypatch):
    from contextlib import contextmanager
    from nssa import agent_workflows
    seen=[]
    @contextmanager
    def connect(device,**extra):
        seen.append(extra)
        cli=SimpleNamespace(enable=lambda:None,find_prompt=lambda pattern=None:'Border#',
            send_command=lambda command,**kwargs:'Interface IP-Address\nGi0/0 10.0.0.1\n')
        yield cli
    monkeypatch.setattr('nssa.lab.connection',connect)
    workflow=agent_workflows.Workflows(mcp_client.Gateway(current,Session(),[]),{},'key','model','deepseek')
    result=asyncio.run(workflow.call('device_show_run',{
        'project_id':current['gns3']['project_id'],
        'device_configs':[{'device_name':'Border','commands':['show ip interface brief']}]}))
    assert result['ok'] and result['result'][0]['status']=='success'
    assert '10.0.0.1' in result['result'][0]['output']
    assert seen==[{'ssh_strict':True,'system_host_keys':True}]


def test_native_device_show_run_is_replaced_by_the_ssh_workflow(current,monkeypatch,tmp_path):
    from nssa import agent_workflows
    monkeypatch.setattr(lab_agent,'RUNTIME',tmp_path)
    monkeypatch.setattr('nssa.runner.RUNTIME',tmp_path)
    calls=[]
    async def diagnose(self,name,arguments):
        calls.append((name,arguments))
        return {'ok':True,'result':[{'device_name':'Border','status':'success','output':'SSH evidence'}]}
    monkeypatch.setattr(agent_workflows.Workflows,'call',diagnose)
    session,clients=scripted_agent(monkeypatch,current,[
        {'role':'assistant','content':None,'tool_calls':[{'id':'c1','type':'function','function':{
            'name':'device_show_run','arguments':'{"device_configs":[{"device_name":"Border","commands":["show ip interface brief"]}]}'}}]},
        {'role':'assistant','content':'The SSH diagnostic succeeded.'},
    ],catalog=[tool('device_show_run')])
    result=lab_agent.run(current,[{'role':'user','content':'Inspect Border.'}],key='fake-key')
    assert session.calls==[] and calls[0][0]=='device_show_run'
    offered=[item['function']['name'] for item in clients[0].seen[0]['tools']]
    assert offered.count('device_show_run')==1
    assert result['message']=='The SSH diagnostic succeeded.'
