from copy import deepcopy
import ipaddress as ip
import json
import httpx
import pytest
from streamlit.testing.v1 import AppTest

from nssa import intent, planner, workspace
from nssa.compiler import desired_state, write_artifacts
from nssa.settings import ROOT


@pytest.fixture
def design():
    d=intent.load(ROOT/'examples/mvp.yaml')
    d['gns3']['project_id']='11111111-1111-4111-8111-111111111111'
    return d


def completion(content):
    return httpx.Response(200,json={'id':'draft-123','model':'test-model','choices':[{'finish_reason':'stop','message':{'content':json.dumps(content)}}]})


def test_chat_draft_preserves_private_bindings_and_compiles(monkeypatch,design,tmp_path):
    current=deepcopy(design)
    current['devices']['Border']['gns3']['node_id']='22222222-2222-4222-8222-222222222222'
    current['devices']['Border']['management']['password_env']='PRIVATE_ROUTER_PASSWORD'
    current['devices']['Border']['management']['address']='192.168.122.205/24'
    network=planner.network_view(design);calls=[]
    def post(self,url,**kwargs):
        calls.append(kwargs['json'])
        text=json.dumps(kwargs['json'])
        for private in ['PRIVATE_ROUTER_PASSWORD','192.168.122.205','11111111-1111-4111-8111-111111111111','22222222-2222-4222-8222-222222222222']:
            assert private not in text
        return completion({'message':'Two segments with a blocked SSH policy.','assumptions':[],'requirements':network})
    monkeypatch.setattr(httpx.Client,'post',post)
    result=planner.propose(current,[{'role':'user','content':'Keep two VLANs and block SSH from the first to the second.'}],key='test-key',provider_id='deepseek')
    candidate=result['requirements']
    assert candidate['gns3']==current['gns3']
    assert candidate['devices']['Border']['management']==current['devices']['Border']['management']
    assert candidate['devices']['Border']['gns3']==current['devices']['Border']['gns3']
    write_artifacts(candidate,tmp_path)
    assert (tmp_path/'rendered/Border.cfg').is_file()
    assert len(calls)==1


def test_blank_network_allocates_management_locally(monkeypatch,design):
    network=planner.network_view(design)
    monkeypatch.setattr(httpx.Client,'post',lambda *a,**k:completion({'message':'Draft ready.','requirements':network}))
    current=workspace.blank('New-Network','http://private-server:3081/v3')
    result=planner.propose(current,[{'role':'user','content':'One router, one switch and two Linux hosts in two VLANs.'}],key='test-key')
    candidate=result['requirements']
    intent.validate(candidate)
    assert candidate['gns3']==current['gns3']
    assert candidate['management_network']['cidr']=='192.168.122.0/24'
    assert candidate['devices']['Border']['management']['interface']=='GigabitEthernet0/3'
    assert len({v['management']['address'] for v in intent.network_devices(candidate).values()})==2
    assert result['assumptions']


def test_planner_adds_reverse_echo_reply_permits_to_symmetric_policies(design):
    network=planner.network_view(design)
    network['access_lists'][0]['rules']=[
        {'seq':10,'action':'deny','protocol':'icmp','source':'10.20.10.0/24','destination':'10.20.20.0/24'},
        {'seq':100,'action':'permit','protocol':'ip','source':'any','destination':'any'}]
    assert planner.allow_return_echo_replies(network)==0
    network['verification'].append({'id':'management_to_employee','kind':'ping','source':'Endpoint2',
                                    'destination':'10.20.10.10','expect':'allow'})
    materialized,assumptions=planner.materialize(network,design)
    permit=materialized['access_lists'][0]['rules'][0]
    assert permit=={'seq':9,'action':'permit','protocol':'icmp','source':'10.20.10.0/24',
                    'destination':'10.20.20.0/24','icmp_type':'echo-reply'}
    assert any('echo-reply' in assumption for assumption in assumptions)
    assert planner.allow_return_echo_replies(materialized)==0
    other_site=deepcopy(materialized)
    second=deepcopy(other_site['access_lists'][0]);second['name']='OTHER_SITE_POLICY'
    second['rules']=[rule for rule in second['rules'] if rule.get('icmp_type')!='echo-reply']
    other_site['access_lists'].append(second)
    assert planner.allow_return_echo_replies(other_site)==1
    assert other_site['access_lists'][1]['rules'][0]['icmp_type']=='echo-reply'


def test_clarification_has_no_side_effects(monkeypatch,design):
    before=deepcopy(design)
    monkeypatch.setattr(httpx.Client,'post',lambda *a,**k:completion({'message':'How many sites should the network connect?','requirements':None}))
    result=planner.propose(design,[{'role':'user','content':'Build a network.'}],key='test-key')
    assert result['requirements'] is None
    assert design==before


def test_invalid_draft_is_repaired_before_acceptance(monkeypatch,design):
    invalid=planner.network_view(design);invalid['devices']['Endpoint1']['interfaces'][0]['gateway']='192.0.2.1'
    calls=[]
    def post(self,url,**kwargs):
        calls.append(kwargs['json'])
        return completion({'message':'Draft ready.','requirements':invalid if len(calls)==1 else planner.network_view(design)})
    monkeypatch.setattr(httpx.Client,'post',post)
    result=planner.propose(design,[{'role':'user','content':'Use the current topology.'}],key='test-key')
    assert len(calls)==2
    assert 'Host gateway must be a different IP in its subnet' in calls[1]['messages'][-1]['content']
    intent.validate(result['requirements'])


@pytest.mark.parametrize('injected',['gns3','management','extra_commands'])
def test_connection_or_command_fields_are_rejected(monkeypatch,design,injected):
    network=planner.network_view(design)
    network['devices']['Border'][injected]={'node_id':'foreign','password':'injected'}
    monkeypatch.setattr(httpx.Client,'post',lambda *a,**k:completion({'message':'Draft','requirements':network}))
    with pytest.raises(ValueError,match='did not validate'):
        planner.propose(design,[{'role':'user','content':'Change the design.'}],key='test-key')


def test_missing_key_and_http_errors_are_actionable(monkeypatch,design):
    monkeypatch.setattr(planner,'api_key',lambda *_:'')
    with pytest.raises(ValueError,match='API key'):planner.propose(design,[{'role':'user','content':'hello'}])
    monkeypatch.setattr(httpx.Client,'post',lambda *a,**k:httpx.Response(429))
    with pytest.raises(ValueError,match='Rate limit'):planner.propose(design,[{'role':'user','content':'hello'}],key='test-key')


def test_chat_refinement_and_apply_are_explicit_and_project_scoped(monkeypatch,design):
    saved=[];calls=[]
    monkeypatch.setattr('ui.pages.requirements',lambda:design)
    monkeypatch.setattr('ui.assistant.api_key',lambda *_:'test-key')
    monkeypatch.setattr('ui.pages.save_requirements',lambda d,**kwargs:saved.append((d,kwargs)))
    def propose(d,messages,*args):
        calls.append((deepcopy(d),deepcopy(messages)))
        candidate=deepcopy(d)
        candidate['project']['objective']='Refined design'
        return {'message':'Draft ready.','requirements':candidate,'assumptions':['Use existing addressing.']}
    monkeypatch.setattr(planner,'propose',propose)
    def page():
        from ui.assistant import requirements_chat
        requirements_chat()
    app=AppTest.from_function(page,default_timeout=30).run()
    assert not app.exception
    app.chat_input[0].set_value('Keep this topology and block SSH.').run()
    assert not app.exception
    assert not saved
    assert any(b.label=='Use requirements' for b in app.button)
    app.chat_input[0].set_value('Keep the existing IP addresses too.').run()
    assert len(calls)==2
    assert calls[1][0]['project']['objective']=='Refined design'
    assert len(calls[1][1])==3
    next(b for b in app.button if b.label=='Use requirements').click().run()
    assert not app.exception
    assert saved[0][0]['gns3']==design['gns3']
    assert saved[0][1]['expected_sha']==intent.fingerprint(design)
    # Changing project starts a separate conversation.
    design['gns3']['project_id']='33333333-3333-4333-8333-333333333333'
    app.run()
    assert not any(b.label=='Use requirements' for b in app.button)
    assert len(app.chat_message)==1


def test_apply_and_generate_uses_existing_artifact_flow(monkeypatch,design):
    events=[]
    monkeypatch.setattr('ui.pages.requirements',lambda:design)
    monkeypatch.setattr('ui.assistant.api_key',lambda *_:'test-key')
    monkeypatch.setattr('ui.pages.save_requirements',lambda d,**kw:events.append(('save',d)))
    monkeypatch.setattr('ui.pages.generate_artifacts',lambda d:events.append(('generate',d)))
    monkeypatch.setattr(planner,'propose',lambda d,*a:{'message':'Ready.','requirements':deepcopy(d),'assumptions':[]})
    def page():
        from ui.assistant import requirements_chat
        requirements_chat()
    app=AppTest.from_function(page,default_timeout=30).run()
    app.chat_input[0].set_value('Build this network.').run()
    next(b for b in app.button if b.label=='Generate Ansible').click().run()
    assert not app.exception
    assert [e[0] for e in events]==['save','generate']
    assert events[0][1]==events[1][1]


def test_changed_requirements_disable_stale_draft(monkeypatch,design):
    monkeypatch.setattr('ui.pages.requirements',lambda:design)
    monkeypatch.setattr('ui.assistant.api_key',lambda *_:'test-key')
    monkeypatch.setattr(planner,'propose',lambda d,*a:{'message':'Ready.','requirements':deepcopy(d),'assumptions':[]})
    def page():
        from ui.assistant import requirements_chat
        requirements_chat()
    app=AppTest.from_function(page,default_timeout=30).run()
    app.chat_input[0].set_value('Build this network.').run()
    design['project']['objective']='Changed elsewhere'
    app.run()
    assert next(b for b in app.button if b.label=='Use requirements').disabled
    assert app.chat_input[0].disabled


def test_school_request_generates_all_four_vlans_and_compiles(monkeypatch,tmp_path):
    network=json.loads((ROOT/'tests/fixtures/school-network.json').read_text())
    monkeypatch.setattr(httpx.Client,'post',lambda *a,**k:completion({'message':'School network ready.','requirements':network}))
    current=workspace.blank('School','http://localhost:3081/v3')
    result=planner.propose(current,[{'role':'user','content':'a schoole network with five routers and two switches. add stundets teachers admin and hr vlan'}],key='test-key')
    d=result['requirements']
    assert sum(v['role']=='router' for v in d['devices'].values())==5
    assert sum(v['role']=='switch' for v in d['devices'].values())==2
    assert {v['name'].lower() for v in d['vlans']}=={'students','teachers','admin','hr'}
    write_artifacts(d,tmp_path)
    assert len(list((tmp_path/'rendered').glob('*.cfg')))==7
    assert current['devices']=={}


def test_exhausted_repairs_preserve_exact_reasons_privately(monkeypatch,design,tmp_path):
    monkeypatch.setattr(planner,'RUNTIME',tmp_path)
    bad=planner.network_view(design);bad['devices']['Endpoint1']['interfaces'][0]['gateway']='192.0.2.1'
    calls=[]
    def post(*a,**k):
        calls.append(k['json'])
        return completion({'message':'Ready','requirements':bad})
    monkeypatch.setattr(httpx.Client,'post',post)
    with pytest.raises(planner.DraftValidationError) as exc:
        planner.propose(design,[{'role':'user','content':'Make a school network.'}],key='test-key')
    assert len(calls)==3
    assert 'Host gateway must be a different IP in its subnet' in exc.value.issues[0]
    log=next((tmp_path/'planner-errors').glob('*.json'))
    assert log.stat().st_mode & 0o777==0o600
    saved=json.loads(log.read_text())
    assert saved['issues']
    assert 'test-key' not in log.read_text()
    assert 'Make a school network' not in log.read_text()
    assert 'gns3' not in saved


def test_third_attempt_can_repair_more_than_one_issue(monkeypatch,design):
    broken_link=planner.network_view(design);broken_link['links']=[]
    broken_timing=planner.network_view(design);broken_timing['performance']['ping_check']='missing'
    networks=iter([broken_link,broken_timing,planner.network_view(design)])
    monkeypatch.setattr(httpx.Client,'post',lambda *a,**k:completion({'message':'Ready','requirements':next(networks)}))
    result=planner.propose(design,[{'role':'user','content':'Use this topology.'}],key='test-key')
    intent.validate(result['requirements'])


def test_retry_keeps_request_and_failure_details_in_chat(monkeypatch,design):
    monkeypatch.setattr('ui.pages.requirements',lambda:design)
    monkeypatch.setattr('ui.assistant.api_key',lambda *_:'test-key')
    turns=[]
    def propose(d,messages,*args):
        turns.append(deepcopy(messages))
        if len(turns)==1:raise planner.DraftValidationError(['R1: physical data interface needs a link.'])
        return {'message':'Draft ready.','requirements':deepcopy(d),'assumptions':[]}
    monkeypatch.setattr(planner,'propose',propose)
    def page():
        from ui.assistant import requirements_chat
        requirements_chat()
    app=AppTest.from_function(page,default_timeout=30).run()
    app.chat_input[0].set_value('Five routers, two switches, four VLANs.').run()
    assert not app.exception
    assert 'did not validate' in app.error[0].value
    assert any(e.label=='Details' for e in app.expander)
    assert any('physical data interface' in t.value for t in app.text)
    app.run()  # Details survive a rerender.
    assert app.error
    next(b for b in app.button if b.label=='Try again').click().run()
    assert not app.exception
    assert turns[0]==turns[1]
    assert len(turns[1])==1
    assert not app.error
    assert any(b.label=='Use requirements' for b in app.button)


def test_switch_data_port_three_stays_available_with_spare_management_port():
    current=workspace.blank('School','http://localhost:3081/v3')
    network=planner.network_view(intent.load(ROOT/'examples/mvp.yaml'))
    # The host on Gi0/2 is moved to Gi0/3, exactly the collision reported in the UI.
    switch=network['devices']['Office']
    switch['interfaces'][-1]['name']='GigabitEthernet0/3'
    for link in network['links']:
        for end in link['endpoints']:
            if end['device']=='Office' and end['interface']=='GigabitEthernet0/2':end['interface']='GigabitEthernet0/3'
    d,_=planner.materialize(network,current)
    assert d['devices']['Office']['management']['interface']=='GigabitEthernet3/3'
    assert d['devices']['Office']['interfaces'][-1]['name']=='GigabitEthernet0/3'
    intent.validate(d)


def test_new_router_uses_a_spare_port_without_rewriting_data_links():
    device={'role':'router','interfaces':[{'name':f'GigabitEthernet0/{p}'} for p in [0,1,3]]}
    assert planner.management_port('R1',device,{'links':[]})=='GigabitEthernet0/2'
    device['interfaces'].append({'name':'GigabitEthernet0/2'})
    with pytest.raises(ValueError,match='all supported ports'):
        planner.management_port('R1',device,{'links':[]})


def test_requested_host_count_is_enforced_locally(monkeypatch,design):
    network=planner.network_view(design);calls=[]
    def post(*args,**kwargs):
        calls.append(kwargs['json'])
        return completion({'message':'Draft ready.','requirements':network})
    monkeypatch.setattr(httpx.Client,'post',post)
    with pytest.raises(planner.DraftValidationError) as caught:
        planner.propose(design,[{'role':'user','content':'Exactly one router, one switch, and three hosts.'}],key='test-key')
    assert len(calls)==3
    assert 'hosts: requested 3, draft has 2' in caught.value.issues[0]
    assert 'required_device_counts' in calls[0]['messages'][1]['content']


def test_isolated_loopback_only_router_is_attached_to_the_backbone(design):
    network=planner.network_view(design)
    network['devices']['WAN-R']={'role':'router','platform':'ios','interfaces':[
        {'name':'Loopback0','mode':'routed','address':'10.255.255.99/32'}]}
    candidate,repairs=planner.materialize(network,design)
    assert any('WAN-R' in {e['device'] for e in link['endpoints']} for link in candidate['links'])
    assert any('Attached isolated router WAN-R' in repair for repair in repairs)
    planner.validate_request(candidate,[{'role':'user','content':'Use the current topology.'}])


def test_physical_normalization_cables_and_prunes_without_provider_retry(design):
    network=planner.network_view(design)
    network['links']=[link for link in network['links']
                      if {e['device'] for e in link['endpoints']}!={'Border','Office'}]
    network['devices']['Office']['interfaces'].append({'name':'GigabitEthernet0/3','mode':'access','vlan':20})
    for vlan in network['vlans']:vlan['devices']=[]
    candidate,repairs=planner.materialize(network,design)
    assert any({e['device'] for e in link['endpoints']}=={'Border','Office'} for link in candidate['links'])
    assert 'GigabitEthernet0/3' not in {i['name'] for i in candidate['devices']['Office']['interfaces']}
    assert all(vlan['devices']==['Office'] for vlan in candidate['vlans'])
    assert any('Added the unambiguous cable' in repair for repair in repairs)


def test_conflicting_overfull_and_isolated_router_draft_is_repaired_idempotently():
    from nssa import topology
    network=json.loads((ROOT/'tests/fixtures/school-network.json').read_text())
    network['links']=[link for link in network['links']
                      if {e['device'] for e in link['endpoints']}!={'R4','R5'}]
    network['devices']['R4']['interfaces']=[i for i in network['devices']['R4']['interfaces']
                                            if i['name']!='GigabitEthernet0/1']
    network['devices']['R5']['interfaces'][0]['address']='10.0.2.1/30'
    def route_value(routing,prefix):
        return prefix if routing['protocol']=='eigrp' else {'prefix':prefix,'area':0}
    for routing in network['routing']:
        for name in ['R1','R3','R4']:
            routing['devices'][name]['networks']=[n for n in routing['devices'][name]['networks']
                if (n if routing['protocol']=='eigrp' else n['prefix'])!='10.0.0.12/30']
        routing['devices']['R5']['networks']=[route_value(routing,'10.0.2.0/30')]
        routing['devices']['R1']['networks'].append(route_value(routing,'10.0.2.0/30'))
    additions=[
        ('R1','GigabitEthernet0/2','10.0.1.1/30','R3','GigabitEthernet0/2','10.0.1.2/30'),
        ('R1','GigabitEthernet0/3','10.0.1.5/30','R4','GigabitEthernet0/2','10.0.1.6/30'),
    ]
    for left,left_port,left_ip,right,right_port,right_ip in additions:
        network['devices'][left]['interfaces'].append({'name':left_port,'mode':'routed','address':left_ip})
        network['devices'][right]['interfaces'].append({'name':right_port,'mode':'routed','address':right_ip})
        network['links'].append({'endpoints':[{'device':left,'interface':left_port},{'device':right,'interface':right_port}]})
        for routing in network['routing']:
            routing['devices'][left]['networks'].append(route_value(routing,str(ip.IPv4Interface(left_ip).network)))
            routing['devices'][right]['networks'].append(route_value(routing,str(ip.IPv4Interface(right_ip).network)))
    network['links'].append({'endpoints':[{'device':'R1','interface':'GigabitEthernet0/0'},
                                          {'device':'R5','interface':'GigabitEthernet0/0'}]})
    fixed,repairs=topology.canonicalize(network)
    candidate,_=planner.materialize(fixed,workspace.blank('Replay','http://localhost:3081/v3'))
    intent.validate(candidate)
    assert any('Removed redundant' in repair for repair in repairs)
    assert any('Attached isolated router R5' in repair for repair in repairs)
    routing=next(r for r in candidate['routing'])
    advertised=[n if routing['protocol']=='eigrp' else n['prefix'] for n in routing['devices']['R1']['networks']]
    assert '10.0.2.0/30' not in advertised
    again,second_repairs=topology.canonicalize(fixed)
    assert second_repairs==[] and again==fixed


def test_duplicate_subnet_redundancy_is_rewired_without_changing_gateways(design):
    from nssa import topology
    network=planner.network_view(design)
    border=network['devices']['Border']
    border['interfaces'] += [
        {'name':'GigabitEthernet0/2','mode':'routed'},
        {'name':'GigabitEthernet0/2.10','mode':'subinterface','vlan':10,'address':'10.20.10.2/24'}]
    network['devices']['SW-Extra']={'role':'switch','platform':'ios','interfaces':[
        {'name':'GigabitEthernet0/0','mode':'trunk','allowed_vlans':[10,20]}]}
    network['links'].append({'endpoints':[{'device':'Border','interface':'GigabitEthernet0/2'},
                                          {'device':'SW-Extra','interface':'GigabitEthernet0/0'}]})
    fixed,repairs=topology.canonicalize(network)
    candidate,_=planner.materialize(fixed,design)
    intent.validate(candidate)
    assert any('Merged duplicate-subnet redundant interfaces' in repair for repair in repairs)
    assert 'GigabitEthernet0/2.10' not in {i['name'] for i in candidate['devices']['Border']['interfaces']}
    assert len(candidate['devices']['SW-Extra']['interfaces'])==2
    hosts=intent.host_devices(candidate)
    assert hosts['Endpoint1']['interfaces'][0]['gateway']=='10.20.10.1'
