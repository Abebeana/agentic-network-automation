from copy import deepcopy
import json
from pathlib import Path
import httpx
import pytest
import yaml
from nssa import ai,intent
from nssa.compiler import desired_state,render,write_artifacts,assert_state,inventory,acl_line
from nssa.gns3 import GNS3,port_for
from nssa.lab import check_wiring,ensure_link
from nssa.runner import changed_bindings,cleanup,exclusive,endpoint_commands,reassign_removed,wait_management
from nssa.steps.deploy import confirmation_problem
from nssa.verification import adjacency,expand_vlans,evaluate,vlan_check,run_checks,wait_reachable


@pytest.fixture
def mvp():return intent.load('examples/mvp.yaml')

@pytest.fixture
def branch():return intent.load('examples/branch-ospf.yaml')


def test_distinct_topologies_and_protocols(tmp_path):
    for file,routers,switches,hosts in [('mvp.yaml',1,1,2),('final-eigrp.yaml',5,2,4),('branch-ospf.yaml',3,3,6),('branch-eigrp.yaml',3,3,6)]:
        d=intent.load(Path('examples')/file);roles=[v['role'] for v in d['devices'].values()]
        assert [roles.count(r) for r in ['router','switch','host']]==[routers,switches,hosts]
        write_artifacts(d,tmp_path/file);assert len(list((tmp_path/file/'host_vars').glob('*.yml')))==routers+switches
    ospf=(tmp_path/'branch-ospf.yaml/rendered/Border.cfg').read_text()
    assert 'router ospf 77' in ospf and 'network 172.20.1.0 0.0.0.3 area 0' in ospf
    assert 'router eigrp' not in ospf


def test_roles_are_independent_of_names(mvp):
    # Names do not carry device type: a switch may start with R and a router with SW.
    text=intent.dump(mvp).replace('Border','SW_Core').replace('Office','R_Access').replace('Endpoint1','Operator').replace('Endpoint2','Archive')
    d=intent.parse(text);s=desired_state(d)
    assert s['SW_Core']['device_role']=='router';assert s['R_Access']['device_role']=='switch'
    assert set(inventory(d)['all']['children']['network']['children']['routers']['hosts'])=={'SW_Core'}


@pytest.mark.parametrize('mutation',[
    lambda d:d['devices']['Border']['interfaces'][1].update(address='10.20.20.1/24'),
    lambda d:d['devices']['Endpoint1']['interfaces'][0].update(address='10.20.10.1/24'),
    lambda d:d['devices']['Border']['interfaces'][0].update(name='GigabitEthernet0/3'),
    lambda d:d['links'].append(deepcopy(d['links'][0])),
    lambda d:d['links'][0]['endpoints'][0].update(device='Missing'),
    lambda d:d['devices']['Office']['interfaces'][0].update(allowed_vlans=[4095]),
    lambda d:d['access_lists'][0]['rules'][0].update(destination_port='22; reboot'),
    lambda d:d['access_lists'][0]['rules'][0].update(source='10.20.10.0/25\nreboot'),
    lambda d:d['devices']['Border']['interfaces'][0].update(description='hello\nusername intruder'),
    lambda d:d['devices']['Border']['interfaces'][0].update(description="{{ lookup('env', 'SECRET') }}"),
    lambda d:d['performance'].update(ping_check='policy_block'),
    lambda d:d['verification'][-1].update(positive_control='unknown'),
    lambda d:d['verification'][-1]['deny_counter'].update(sequence=20),
    lambda d:d['gns3'].update(url='http://user:password@localhost'),
    lambda d:d['devices']['Border']['management'].update(address='192.168.122.211/24'),
])
def test_rejects_inconsistent_and_injectable_intent(mvp,mutation):
    mutation(mvp)
    with pytest.raises(ValueError):intent.validate(mvp)


def test_unknown_fields_and_yaml_duplicates_are_not_silently_ignored(mvp):
    mvp['devices']['Border']['surprise']='ignored'
    with pytest.raises(ValueError,match='unknown fields'):intent.validate(mvp)
    with pytest.raises(ValueError,match='Duplicate'):intent.parse('schema_version: 2\nschema_version: 2')
    with pytest.raises(ValueError):intent.parse('!!python/object/apply:os.system ["echo bad"]')


def test_old_requirement_schemas_are_rejected():
    with pytest.raises(ValueError,match='unknown fields'):intent.parse('topology:\n  routers: []\n  switches: []')
    with pytest.raises(ValueError,match='schema_version'):intent.parse('project:\n  name: Lab\n')
    with pytest.raises(ValueError,match='schema_version: 2'):intent.parse('schema_version: 1')


def test_routing_networks_and_protocol_checks_are_cross_validated(branch):
    branch['routing'][0]['devices']['Border']['networks'].append({'prefix':'203.0.113.0/24','area':0})
    with pytest.raises(ValueError,match='connected'):intent.validate(branch)
    branch['routing'][0]['devices']['Border']['networks'].pop()
    branch['performance']['adjacency_checks']=[]
    with pytest.raises(ValueError,match='every declared'):intent.validate(branch)


def test_svi_gateway_and_switch_to_switch_trunks(mvp):
    d=deepcopy(mvp);router=d['devices'].pop('Border')
    sw=d['devices']['Office'];sw['interfaces']=[i for i in sw['interfaces'] if i['mode']!='trunk']
    for i in router['interfaces']:
        if i['mode']=='subinterface':sw['interfaces'].append({'name':f"Vlan{i['vlan']}",'mode':'svi','vlan':i['vlan'],'address':i['address']})
    d['links']=[l for l in d['links'] if all(e['device']!='Border' for e in l['endpoints'])]
    d['access_lists'][0].update(device='Office',interface='Vlan10');d['verification'][-1]['deny_counter']['device']='Office'
    intent.validate(d);cfg=render(desired_state(d))['Office']
    assert 'ip routing' in cfg and 'interface Vlan10\n' in cfg
    assert 'encapsulation dot1Q' not in cfg


def test_regeneration_removes_ghost_devices_and_inventory_is_dynamic(tmp_path,mvp,branch):
    write_artifacts(branch,tmp_path);write_artifacts(mvp,tmp_path)
    assert set(p.stem for p in (tmp_path/'host_vars').glob('*.yml'))=={'Border','Office'}
    assert '192.168.122.201' in (tmp_path/'inventory.yml').read_text()
    assert 'Remote:' not in (tmp_path/'inventory.yml').read_text()


def test_artifact_integrity_rejects_inventory_tamper(tmp_path,mvp):
    from nssa.runner import artifact_state
    write_artifacts(mvp,tmp_path);artifact_state(mvp,tmp_path)
    p=tmp_path/'inventory.yml';p.write_text(p.read_text().replace('192.168.122.201','203.0.113.1'))
    with pytest.raises(ValueError,match='Inventory'):artifact_state(mvp,tmp_path)


def test_ai_receives_requirements_and_schema_not_precomputed_answer(monkeypatch,mvp):
    def post(self,url,**kwargs):
        user=json.loads(kwargs['json']['messages'][1]['content'])
        assert 'requirements' in user and 'host_vars_schema' in user
        assert 'host_vars_contract' not in user
        assert '192.168.122.201' not in json.dumps(user['host_vars_schema'])
        result={'host_vars':desired_state(mvp),'explanation':'Translated new topology.','checks':['VLANs','Policy']}
        return httpx.Response(200,json={'id':'real-shape-test','model':'test','choices':[{'message':{'content':json.dumps(result)}}]})
    monkeypatch.setattr(httpx.Client,'post',post)
    result,p=ai.generate(mvp,key='test-key',provider_id='openrouter');assert_state(mvp,result['host_vars']);assert p['source']=='OpenRouter'


def test_ai_mutation_and_service_failure_never_accepted(monkeypatch,mvp):
    s=desired_state(mvp);s['Border']['acls'][0]['rules'][0]['action']='permit'
    with pytest.raises(ValueError,match='changed required'):assert_state(mvp,s)
    monkeypatch.setattr(httpx.Client,'post',lambda *a,**k:httpx.Response(402))
    with pytest.raises(ValueError,match='credits'):ai.generate(mvp,key='test-key',provider_id='openrouter')


def test_generic_port_resolution_and_wiring(mvp):
    nodes={}
    for num,(name,v) in enumerate(mvp['devices'].items()):
        ports=[]
        for i in v['interfaces']:
            if '.' in i['name']:continue
            ix=int(i['name'].split('/')[-1]) if '/' in i['name'] else 0
            ports.append({'name':i['name'].replace('GigabitEthernet','Gi'),'adapter_number':ix,'port_number':0})
        nodes[name]={'name':name,'node_id':str(num),'status':'started','ports':ports}
    links=[]
    for l in mvp['links']:
        links.append({'nodes':[dict(zip(['node_id','adapter_number','port_number'],port_for(nodes[e['device']],e['interface']))) for e in l['endpoints']]})
    class Fake:
        def mapped_nodes(self,d):return nodes
        def links(self):return links
    assert check_wiring(mvp,Fake())
    links[0]['suspend']=True
    with pytest.raises(ValueError,match='cable differs'):check_wiring(mvp,Fake())
    assert port_for(nodes['Border'],'Ethernet9',{'ports':{'Ethernet9':{'adapter':4,'port':2}}})==('0',4,2)


def test_existing_cable_conflict_is_non_destructive():
    class Fake:
        def link(self,*args):pytest.fail('Should not create conflicting cable')
    with pytest.raises(ValueError,match='already cabled'):
        ensure_link(Fake(),('a',0,0),('b',0,0),[{'nodes':[{'node_id':'a','adapter_number':0,'port_number':0},{'node_id':'c','adapter_number':0,'port_number':0}]}])


def test_stable_neighbor_parsing_including_ospf_two_way_rejection():
    c={'device':'Transit','protocol':'ospf','expected_neighbors':['10.255.0.1']}
    raw='Neighbor ID     Pri   State           Dead Time   Address         Interface\n10.255.0.1       1     FULL/DR         00:00:39    172.20.1.1      Gi0/0\n'
    assert adjacency(c,{'Transit':{'show ip ospf neighbor':raw}})[0]
    assert not adjacency(c,{'Transit':{'show ip ospf neighbor':raw.replace('FULL/DR','2WAY/DROTHER')}})[0]
    assert not adjacency(c,{'Transit':{'show ip ospf neighbor':''}})[0]
    with pytest.raises(ValueError):adjacency(c,{'Transit':{'error':'unreachable'}})


def test_vlan_ranges_and_correct_trunk_forwarding(mvp):
    outputs={'Office':{'show vlan brief':'10 Segment_10 active Gi0/1\n20 Segment_20 active Gi0/2\n',
              'show interfaces trunk':'Port Vlans allowed on trunk\nGi0/0 10,20\nPort Vlans in spanning tree forwarding state and not pruned\nGi0/0 10-20\n'}}
    assert vlan_check(mvp,outputs)[0];assert expand_vlans('10-12,20')=={10,11,12,20}
    outputs['Office']['show interfaces trunk']=outputs['Office']['show interfaces trunk'].replace('Gi0/0 10-20','Gi0/9 10-20')
    assert not vlan_check(mvp,outputs)[0]


def test_timeout_alone_does_not_pass_policy(monkeypatch,mvp):
    c=mvp['verification'][-1];results={'between_segments':{'status':'PASS'}}
    monkeypatch.setattr('nssa.verification.destination_control',lambda *a:'healthy')
    monkeypatch.setattr('nssa.verification.probe',lambda *a:(False,'timeout'))
    monkeypatch.setattr('nssa.verification.deny_counter',lambda *a:(0,'no hits'))
    assert not evaluate(mvp,c,{}, {},results)[0]
    counts=iter([(4,'before'),(5,'after')]);monkeypatch.setattr('nssa.verification.deny_counter',lambda *a:next(counts))
    assert evaluate(mvp,c,{}, {},results)[0]
    assert not evaluate(mvp,c,{}, {},{'between_segments':{'status':'FAIL'}})[0]


def test_individual_errors_are_saved_and_other_checks_continue(monkeypatch,tmp_path,mvp):
    monkeypatch.setattr('nssa.verification.collect',lambda *a:{'Office':{'error':'SSH unavailable'}})
    monkeypatch.setattr('nssa.verification.probe',lambda *a:(True,'2 packets received'))
    monkeypatch.setattr('nssa.verification.destination_control',lambda *a:(_ for _ in ()).throw(ValueError('Destination down')))
    rows=run_checks(mvp,{},tmp_path)
    assert [x['status'] for x in rows]==['ERROR','PASS','ERROR']
    assert len(json.loads((tmp_path/'tests.json').read_text()))==3
    assert (tmp_path/'observations.json').is_file() and (tmp_path/'verification.log').is_file()


def test_timing_requires_consecutive_successes(monkeypatch,mvp):
    ticks=iter([100,100,101,102,103,104,105,106,107,108]);monkeypatch.setattr('nssa.verification.time.monotonic',lambda:next(ticks))
    monkeypatch.setattr('nssa.verification.time.sleep',lambda x:None)
    monkeypatch.setattr('nssa.verification.collect',lambda *args:{})
    monkeypatch.setattr('nssa.verification.vlan_check',lambda *args:(True,'ok'))
    probes=iter([(True,'ok'),(False,'failed'),(True,'ok'),(True,'ok')]);monkeypatch.setattr('nssa.verification.probe',lambda *a:next(probes))
    progress=[];metric=wait_reachable(mvp,{},90,progress.append,timeout=20)
    assert len(progress)==4 and metric>0


def test_timing_waits_for_vlan_forwarding(monkeypatch,mvp):
    ticks=iter(range(100,112));monkeypatch.setattr('nssa.verification.time.monotonic',lambda:next(ticks))
    monkeypatch.setattr('nssa.verification.time.sleep',lambda x:None)
    monkeypatch.setattr('nssa.verification.collect',lambda *args:{})
    monkeypatch.setattr('nssa.verification.probe',lambda *args:(True,'ok'))
    states=iter([(False,'blocked'),(True,'forwarding'),(True,'forwarding')])
    monkeypatch.setattr('nssa.verification.vlan_check',lambda *args:next(states))
    progress=[];metric=wait_reachable(mvp,{},90,progress.append,timeout=20)
    assert len(progress)==3 and metric>0
    assert 'VLANs False' in progress[0] and 'VLANs True' in progress[-1]


def test_verification_waits_for_booting_management(monkeypatch,mvp):
    attempts=[]
    def unreachable(device):
        attempts.append(device)
        return None if len(attempts)>2 else 'down'
    monkeypatch.setattr('nssa.steps.ssh.unreachable',unreachable)
    monkeypatch.setattr('nssa.runner.time.sleep',lambda x:None)
    progress=[];wait_management(mvp,progress.append,timeout=60)
    assert progress and 'Waiting for management SSH' in progress[0]


def test_verification_reports_devices_that_never_boot(monkeypatch,mvp):
    monkeypatch.setattr('nssa.steps.ssh.unreachable',lambda device:'down')
    monkeypatch.setattr('nssa.runner.time.sleep',lambda x:None)
    ticks=iter(range(0,1000,10));monkeypatch.setattr('nssa.runner.time.monotonic',lambda:next(ticks))
    with pytest.raises(ValueError,match='Management SSH did not come up'):
        wait_management(mvp,timeout=60)


def test_cleanup_handles_modes_removed_ips_and_protocol_change(branch):
    old=desired_state(branch)['Border'];new=deepcopy(old);new['ospf']=None;new['eigrp']={'asn':22}
    commands=cleanup(old,new)
    assert 'default interface GigabitEthernet0/0' in commands
    assert 'no interface GigabitEthernet0/1.10' in commands
    assert 'no router ospf 77' in commands and 'no router eigrp 22' in commands
    assert all('GigabitEthernet0/3' not in c for c in commands)


def test_reconciliation_skips_subinterfaces_never_created_before_failed_deployment(mvp):
    state=desired_state(mvp)['Border']
    commands=cleanup(state,state,{'GigabitEthernet0/0','GigabitEthernet0/1','GigabitEthernet0/3'})
    assert 'no interface GigabitEthernet0/1.10' not in commands
    assert 'no interface GigabitEthernet0/1.20' not in commands
    assert 'default interface GigabitEthernet0/1' in commands
    commands=cleanup(state,state,{'GigabitEthernet0/1','GigabitEthernet0/1.10'})
    assert 'no interface GigabitEthernet0/1.10' in commands
    assert 'no interface GigabitEthernet0/1.20' not in commands


def test_removed_device_state_follows_the_one_device_with_the_same_interfaces():
    old={'CORE1':{'interfaces':[{'name':'GigabitEthernet0/0','address':'10.0.0.1','netmask':'255.255.255.252','vlan':None,'allowed_vlans':[]}]}}
    state={'Abebe':{'interfaces':[{'name':'GigabitEthernet0/0','address':'10.0.0.1','netmask':'255.255.255.252','vlan':None,'allowed_vlans':[]}]}}
    with pytest.raises(ValueError,match='Keep them declared'):
        reassign_removed(deepcopy(old),state,{'CORE1'})
    assert reassign_removed(old,state,{'Abebe'})==[('CORE1','Abebe')]
    assert 'CORE1' not in old and old['Abebe']['interfaces'][0]['address']=='10.0.0.1'
    ambiguous={'CORE1':{'interfaces':[{'name':'GigabitEthernet0/0','address':'10.0.0.1','netmask':'255.255.255.252','vlan':None,'allowed_vlans':[]}]}}
    two={'Abebe':state['Abebe'],'Other':state['Abebe']}
    with pytest.raises(ValueError,match='2 current devices'):
        reassign_removed(ambiguous,two,set())
    recorded={'CORE1':{'management':{'address':'192.168.122.201/24'}}}
    current={'Abebe':{'management':{'address':'192.168.122.208/24'},'gns3':{'name':'Abebe'}}}
    assert changed_bindings(old,state,recorded,current,{'Abebe'})==[]
    assert changed_bindings(old,state,recorded,current,set())==['Abebe']


def test_acl_sequences_are_confirmed_from_show_access_lists():
    expected=['ip access-list extended ENGINEERING_POLICY','10 permit tcp host 10.80.110.10 host 10.80.130.10 eq 443','hostname GW1','end']
    running='hostname GW1\nip access-list extended ENGINEERING_POLICY\n permit tcp host 10.80.110.10 host 10.80.130.10 eq 443\nend\n'
    access='Extended IP access list ENGINEERING_POLICY\n    10 permit tcp host 10.80.110.10 host 10.80.130.10 eq 443 (2 matches)\n'
    assert confirmation_problem(running,access,expected) is None
    assert confirmation_problem(running,'Extended IP access list ENGINEERING_POLICY\n',expected).startswith('access-lists are missing')
    switch=['hostname ASW1','vlan 110','name Engineering','interface GigabitEthernet0/1','switchport access vlan 110','spanning-tree portfast','end']
    shown='hostname ASW1\ninterface GigabitEthernet0/1\nswitchport access vlan 110\nspanning-tree portfast edge\nend\n'
    table='110  Engineering                      active    Gi0/1\n'
    assert confirmation_problem(shown,'',switch,table) is None
    assert confirmation_problem(shown,'',switch,'120 Finance active Gi0/2').startswith('VLAN table is missing')
    expected=['router eigrp 100','network 192.168.10.0 0.0.0.255','network 172.16.0.0 0.0.255.255','network 10.0.0.0 0.255.255.255','end']
    canonical=['router eigrp 100','network 192.168.10.0','network 172.16.0.0','network 10.0.0.0','end']
    assert confirmation_problem('\n'.join(canonical),'',expected) is None
    assert 'running-config is missing' in confirmation_problem('\n'.join(canonical),'',['network 192.168.10.0 0.0.0.0','end'])


def test_endpoint_configuration_uses_argument_vectors(mvp):
    commands=endpoint_commands(mvp,{'Endpoint1':'containerA','Endpoint2':'containerB'})
    assert ['docker','exec','containerA','ip','address','add','10.20.10.10/24','dev','eth0'] in [c['argv'] for c in commands]
    assert all('/bin/sh' not in c['argv'] for c in commands)


def test_preflight_failure_is_recorded_without_report(monkeypatch,tmp_path,mvp):
    from nssa.runner import deploy
    monkeypatch.setattr('nssa.runner.LOGS',tmp_path)
    monkeypatch.setattr('nssa.runner.RUNTIME',tmp_path)
    monkeypatch.setattr('nssa.runner.artifact_state',lambda *a:(_ for _ in ()).throw(ValueError('Artifacts missing')))
    result=deploy(mvp)
    assert result['status']=='failed' and result['deployment_to_reachability_seconds'] is None
    assert result['verification_counts']=={'total':0,'passed':0,'failed':0}
    folder=tmp_path/result['run_id'];assert (folder/'deployment.log').is_file()
    assert not (folder/'report.html').exists() and not (folder/'presentation.html').exists()


def test_operation_lock(monkeypatch,tmp_path):
    monkeypatch.setattr('nssa.runner.RUNTIME',tmp_path)
    with exclusive():
        with pytest.raises(ValueError,match='Another lab operation'):
            with exclusive():pass


def test_reentrant_holder_survives_a_cleared_context(monkeypatch,tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from nssa.runner import _operation_lock
    monkeypatch.setattr('nssa.runner.RUNTIME',tmp_path)
    with exclusive(reentrant=True):
        _operation_lock.set(None)
        with exclusive():pass
    def other():
        with pytest.raises(ValueError,match='Another lab operation'):
            with exclusive():pass
    with exclusive(reentrant=True):
        with ThreadPoolExecutor(max_workers=1) as pool:pool.submit(other).result()


def test_ai_must_return_structured_acl_rules_not_cli(mvp):
    state=desired_state(mvp)
    state['Border']['acls'][0]={'name':'SEGMENT_POLICY','lines':['10 deny tcp any any eq 22']}
    with pytest.raises(ValueError,match='missing fields'):assert_state(mvp,state)


def test_acl_supports_echo_reply_for_symmetric_ping_policy(mvp):
    rule=deepcopy(mvp['access_lists'][0]['rules'][0])
    rule.update(protocol='icmp',icmp_type='echo-reply');rule.pop('destination_port',None);rule.pop('source_port',None);rule.pop('tcp_flags',None)
    mvp['access_lists'][0]['rules'][0]=rule;intent.validate(mvp)
    assert acl_line(rule).endswith('echo-reply')
    rule['icmp_type']='echo'
    with pytest.raises(ValueError,match='Only ICMP echo-reply'):intent.validate(mvp)


def test_ai_payload_excludes_connection_metadata_and_management(mvp):
    from nssa.ai import generation_requirements
    mvp['devices']['Border']['management']['password_env']='SPECIAL_CREDENTIAL'
    text=json.dumps(generation_requirements(mvp))
    assert all(word not in text for word in ['SPECIAL_CREDENTIAL','192.168.122','project_id','template_id','management'])


def test_deepseek_provider_uses_direct_endpoint(monkeypatch,mvp):
    def post(self,url,**kwargs):
        assert url=='https://api.deepseek.com/chat/completions'
        assert kwargs['headers']['Authorization']=='Bearer direct-test-key'
        return httpx.Response(200,json={'id':'deepseek-test','model':'deepseek-chat','usage':{'total_tokens':10},'choices':[{'finish_reason':'stop','message':{'content':json.dumps({'host_vars':desired_state(mvp),'explanation':'Converted topology.','checks':['ping']})}}]})
    monkeypatch.setattr(httpx.Client,'post',post)
    result,provenance=ai.generate(mvp,key='direct-test-key',provider_id='deepseek')
    assert provenance['source']=='DeepSeek' and provenance['completion_id']=='deepseek-test'


def test_vlan_path_to_gateway_must_be_continuous(mvp):
    mvp['devices']['Office']['interfaces'][0]['allowed_vlans']=[20]
    with pytest.raises(ValueError,match='continuous'):intent.validate(mvp)


def test_physical_untagged_router_gateway_is_supported(mvp):
    d=deepcopy(mvp);r=d['devices']['Border'];sw=d['devices']['Office']
    r['interfaces']=[{'name':'GigabitEthernet0/0','mode':'routed','address':'10.20.10.1/24'},{'name':'GigabitEthernet0/1','mode':'routed','address':'10.20.20.1/24'}]
    sw['interfaces']=[i for i in sw['interfaces'] if i['mode']!='trunk']+[{'name':'GigabitEthernet0/0','mode':'access','vlan':10},{'name':'GigabitEthernet1/0','mode':'access','vlan':20}]
    d['links']=[l for l in d['links'] if all(e['device']!='Border' for e in l['endpoints'])]
    for port,swport in [('GigabitEthernet0/0','GigabitEthernet0/0'),('GigabitEthernet0/1','GigabitEthernet1/0')]:d['links'].append({'endpoints':[{'device':'Border','interface':port},{'device':'Office','interface':swport}]})
    d['access_lists'][0]['interface']='GigabitEthernet0/0'
    intent.validate(d)
    assert 'ip address 10.20.10.1 255.255.255.0' in render(desired_state(d))['Border']


def test_management_fabric_growth_restores_saved_cables(tmp_path,monkeypatch):
    from nssa.lab import resize_management_fabric
    monkeypatch.setattr('nssa.lab.RUNTIME',tmp_path)
    events=[]
    class Fake:
        project='test'
        def endpoint(self,path):return path
        def request(self,method,path,data=None):events.append((method,path,data));return {}
        def update_node(self,node_id,**data):events.append(('PUT',node_id,data))
    link={'link_id':'old-cable','nodes':[{'node_id':'sw','adapter_number':0,'port_number':0},{'node_id':'router','adapter_number':3,'port_number':0}],'suspend':False}
    resize_management_fabric(Fake(),{'node_id':'sw','status':'started'},[{'port_number':0},{'port_number':1}],[link],{'router'},lambda x:None)
    assert [x[0] for x in events]==['POST','DELETE','PUT','POST','POST']
    assert events[3][2]['link_id']=='old-cable' and events[3][2]['nodes']==link['nodes']
    assert (tmp_path/'management-fabric-test.json').is_file()


def test_route_lookup_uses_ios_ip_syntax_and_checks_exact_prefix(mvp):
    from nssa.verification import route_command
    c={'kind':'route','device':'Border','network':'10.99.0.1/32','protocol':'eigrp'}
    assert route_command(c)=='show ip route 10.99.0.1'
    raw='Routing entry for 10.99.0.1/32\n  Known via "eigrp 77", distance 90, metric 123\n'
    assert evaluate(mvp,c,{}, {'Border':{route_command(c):raw}}, {})[0]
    assert not evaluate(mvp,c,{}, {'Border':{route_command(c):raw.replace('/32','/24')}}, {})[0]


def test_credentials_and_template_metadata_do_not_rebind_same_appliance(mvp):
    from nssa.runner import binding_identity
    v=mvp['devices']['Border'];prior={'management':deepcopy(v['management']),'gns3':deepcopy(v['gns3'])}
    changed=deepcopy(prior);changed['gns3']['template_id']='new-template';changed['management']['password_env']='ROTATED_PASSWORD'
    assert binding_identity('Border',prior)==binding_identity('Border',changed)
    changed['management']['address']='192.168.122.250/24'
    assert binding_identity('Border',prior)!=binding_identity('Border',changed)
