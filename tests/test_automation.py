"""Deployment must work from saved intent without manual prerequisite buttons."""
from copy import deepcopy
from unittest.mock import MagicMock
import json
import threading
import uuid

import pytest

from nssa import ai, automation, intent, lab, runner, workspace
from nssa.compiler import desired_state, write_artifacts
from nssa.gns3 import GNS3,docker_node_name
from nssa.settings import ROOT


ROUTER={'name':'Cisco IOSv','template_id':'11111111-1111-4111-8111-111111111111',
        'template_type':'qemu','category':'router','adapters':4,'port_name_format':'Gi0/{0}'}
SWITCH={'name':'Cisco IOSvL2','template_id':'22222222-2222-4222-8222-222222222222',
        'template_type':'qemu','category':'switch','adapters':16,'port_name_format':'Gi{1}/{0}','port_segment_size':4}


class Server(GNS3):
    def __init__(self,d):
        super().__init__(d['gns3']['url'],d['gns3']['project_id'])
        self.items={};self.cables=[];self.catalog=[ROUTER,SWITCH];self.calls=[]

    def nodes(self):return deepcopy(list(self.items.values()))
    def links(self):return deepcopy(self.cables)
    def templates(self):return deepcopy(self.catalog)

    def create_node(self,**data):
        node={**data,'node_id':data.get('node_id',str(uuid.uuid4())),'status':'stopped'}
        if node['node_type']=='docker':
            node['ports']=[{'name':f'eth{i}','adapter_number':i,'port_number':0} for i in range(data['properties']['adapters'])]
        self.items[node['node_id']]=node
        return deepcopy(node)

    def link(self,a,adapter_a,b,adapter_b,port_a=0,port_b=0):
        link={'link_id':str(uuid.uuid4()),'nodes':[{'node_id':a,'adapter_number':adapter_a,'port_number':port_a},
             {'node_id':b,'adapter_number':adapter_b,'port_number':port_b}]}
        self.cables.append(link);return deepcopy(link)

    def request(self,method,path,data=None):
        self.calls.append((method,path,deepcopy(data)))
        if method=='GET' and path==self.endpoint():return {'status':'opened'}
        if method=='POST' and '/templates/' in path:
            template=next(t for t in self.catalog if t['template_id']==path.split('/')[-1])
            ports=automation.template_ports(template)['ports']
            return self.create_node(**data,node_type='qemu',template_id=template['template_id'],ports=ports)
        if method=='POST' and path==self.endpoint('/links'):
            self.cables.append(deepcopy(data));return deepcopy(data)
        if method=='POST' and path==self.endpoint('/nodes/start'):
            for node in self.items.values():node['status']='started'
            return {}
        if '/nodes/' in path:
            node_id=path.split('/nodes/')[1].split('/')[0]
            if method=='PUT':
                self.items[node_id].update(data)
                return deepcopy(self.items[node_id])
            if method=='DELETE':
                del self.items[node_id]
                self.cables=[l for l in self.cables if all(e['node_id']!=node_id for e in l['nodes'])]
                return
            if method=='POST' and path.endswith(('/start','/stop')):
                self.items[node_id]['status']='started' if path.endswith('/start') else 'stopped'
                return deepcopy(self.items[node_id])
        raise AssertionError((method,path,data))


@pytest.fixture
def environment(tmp_path,monkeypatch):
    d=intent.load(ROOT/'examples/mvp.yaml')
    d['gns3']['project_id']='33333333-3333-4333-8333-333333333333'
    d.pop('management_network')
    saved=[deepcopy(d)];server=Server(d);commands=[];images=set()
    monkeypatch.setattr(workspace,'active',lambda:deepcopy(saved[0]))
    def save(updated,expected_sha=None):
        assert expected_sha==intent.fingerprint(saved[0])
        saved[0]=deepcopy(updated)
    monkeypatch.setattr(workspace,'save',save)
    monkeypatch.setattr(automation.GNS3,'for_intent',lambda _:server)
    monkeypatch.setattr(lab.GNS3,'for_intent',lambda _:server)
    monkeypatch.setattr(automation,'ROOT',tmp_path)
    monkeypatch.setattr(runner,'ROOT',tmp_path)
    monkeypatch.setattr(runner,'RUNTIME',tmp_path)
    monkeypatch.setattr(lab,'RUNTIME',tmp_path)
    monkeypatch.setattr(lab,'connection',lambda *a,**k:MagicMock())
    def docker(args,timeout=60):
        commands.append(args)
        if args[:2]==['image','inspect'] and args[2] not in images:raise ValueError('No such image')
        if args[0]=='build':images.add(args[2])
        if args[0]=='pull':images.add(args[1])
        return ''
    monkeypatch.setattr(lab,'docker',docker)
    return d,saved,server,commands


def test_prepare_builds_missing_image_selects_appliances_and_starts_everything(environment):
    d,saved,server,commands=environment
    # Stale host appliance choices must never create VPCS or generic Python containers.
    d['devices']['Endpoint1']['gns3']['template_id']=ROUTER['template_id']
    saved[0]=deepcopy(d)
    result=automation.prepare(d)
    assert result['status']=='prepared'
    assert len(server.nodes())==4 and len(server.links())==3
    assert all(n['status']=='started' for n in server.nodes())
    assert ('POST',server.endpoint('/nodes/start'),None) in server.calls
    assert saved[0]['devices']['Border']['gns3']['template_id']==ROUTER['template_id']
    assert saved[0]['devices']['Office']['gns3']['template_id']==SWITCH['template_id']
    assert all('template_id' not in v['gns3'] for v in intent.host_devices(saved[0]).values())
    assert sum(c[0]=='build' for c in commands)==1
    assert {n['properties']['image'] for n in server.nodes() if n['node_type']=='docker'}=={lab.ENDPOINT_IMAGE}
    # Repeating setup must not rebuild, duplicate devices or duplicate cables.
    automation.prepare(saved[0])
    assert len(server.nodes())==4 and len(server.links())==3
    assert sum(c[0]=='build' for c in commands)==1


def test_prepare_sanitizes_docker_names_and_preserves_logical_bindings(environment):
    d,saved,server,_=environment
    d=intent.parse(intent.dump(d).replace('Endpoint1','H_Admin'))
    saved[0]=deepcopy(d)
    result=automation.prepare(d)
    assert result['status']=='prepared'
    assert docker_node_name('H_Admin')=='h-admin'
    assert 'h-admin' in {n['name'] for n in server.nodes()}
    assert server.mapped_nodes(d)['H_Admin']['name']=='h-admin'
    assert all(n['node_type']=='docker' for n in server.nodes() if n['name'] in {'h-admin','endpoint2'})


def test_start_all_never_starts_an_unrelated_project_node(environment):
    d,saved,server,_=environment
    automation.prepare(d)
    unrelated=server.create_node(name='Unrelated',node_type='ethernet_switch',properties={})
    border=next(node for node in server.items.values() if node['name']=='Border')
    border['status']='stopped';server.calls.clear()
    automation.prepare(saved[0])
    assert unrelated['status']=='stopped' and border['status']=='started'
    assert ('POST',server.endpoint('/nodes/start'),None) not in server.calls


def test_post_deploy_confirmation_reads_run_concurrently(environment,monkeypatch):
    from nssa.steps import deploy as deploy_step
    d,_,_,_=environment;barrier=threading.Barrier(2)
    monkeypatch.setattr('nssa.runner.deploy',lambda *args,**kwargs:{'run_id':'run-1','status':'configured'})
    def confirm(name,device,connect):
        barrier.wait(timeout=2)
        return None
    monkeypatch.setattr(deploy_step,'confirm_device',confirm)
    evidence={'devices':{name:{'confirmed':True} for name in intent.network_devices(d)}}
    result=deploy_step.complete(d,lambda line:None,None,evidence)
    assert result.status=='complete' and result.evidence['run_id']=='run-1'


def test_prepare_converts_vpcs_preserving_uuid_position_and_cables(environment):
    d,saved,server,commands=environment
    automation.prepare(d)
    host=next(n for n in server.items.values() if n['name']==docker_node_name('Endpoint1'))
    host.update(node_type='vpcs',x=129,y=78)
    original_links=deepcopy(server.links());original_id=host['node_id']
    automation.prepare(saved[0])
    replacement=server.items[original_id]
    assert replacement['node_type']=='docker' and replacement['status']=='started'
    assert (replacement['x'],replacement['y'])==(129,78)
    assert sorted(server.links(),key=lambda l:l['link_id'])==sorted(original_links,key=lambda l:l['link_id'])


def test_loopback_does_not_count_as_a_template_port(environment):
    d,_,server,_=environment
    border=d['devices']['Border']
    border['interfaces'].append({'name':'Loopback0','mode':'routed','address':'10.255.255.1/32'})
    updated=automation.select_templates(d,server)
    assert updated['devices']['Border']['gns3']['template_id']==ROUTER['template_id']


def test_templates_reject_built_in_switch_and_insufficient_ports(environment):
    d,_,server,_=environment
    server.catalog=[{**ROUTER,'adapters':1},{'name':'Ethernet switch','category':'switch','template_type':'ethernet_switch'}]
    with pytest.raises(automation.DeviceError,match='0 installed router templates'):
        automation.select_templates(d,server)
    assert not server.calls


def test_prepare_supplies_native_console_metadata_and_preserves_overrides(environment):
    d,saved,server,_=environment
    server.url='http://localhost:3081/v3'
    automation.prepare(d)
    nodes=server.mapped_nodes(saved[0])
    assert nodes['Border']['netmiko_device_type']=='cisco_ios_telnet'
    assert nodes['Office']['netmiko_device_type']=='cisco_ios_telnet'
    server.items[nodes['Border']['node_id']]['netmiko_device_type']='custom_ios_telnet'
    automation.prepare(saved[0])
    assert server.items[nodes['Border']['node_id']]['netmiko_device_type']=='custom_ios_telnet'


def test_template_binding_refreshes_artifacts_without_another_model_call(environment,monkeypatch):
    from nssa.steps.artifacts import complete
    d,_,_,_=environment
    write_artifacts(d,runner.ROOT/'ansible',provenance={'source':'DeepSeek'})
    monkeypatch.setattr(ai,'generate',lambda *a,**k:pytest.fail('Template changes do not require AI'))
    result=complete(d,lambda line:None,None,None,None)
    assert result.status=='complete' and result.evidence['source']=='template-binding-refresh'
    _,manifest=runner.artifact_state(workspace.active())
    assert manifest['provenance']['local_binding_refreshes']==1


def test_two_compatible_appliances_are_not_guessed(environment):
    d,_,server,_=environment
    server.catalog.append({**server.catalog[0],'name':'Other IOSv','template_id':'33333333-3333-4333-8333-333333333333'})
    with pytest.raises(automation.DeviceError,match='Border: 2 installed router templates'):
        automation.select_templates(d,server)


def test_failed_generation_does_not_boot_devices(environment,monkeypatch):
    d,_,server,_=environment
    def unavailable(*a,**k):raise ValueError('Provider unavailable')
    monkeypatch.setattr(ai,'generate',unavailable)
    result=automation.deploy(d)
    assert result['status']=='failed' and result['step']=='artifacts' and 'Provider unavailable' in result['error']
    assert not server.nodes()


def test_image_failure_stops_preparation_without_removing_vpcs(environment,monkeypatch):
    d,_,server,_=environment
    server.create_node(name='Endpoint1',node_type='vpcs',node_id='old-host',ports=[])
    def unavailable(*a,**k):raise ValueError('Docker unavailable')
    monkeypatch.setattr(lab,'docker',unavailable)
    with pytest.raises(ValueError,match='Docker unavailable'):automation.prepare(d)
    assert server.items['old-host']['node_type']=='vpcs'
    assert not any(method=='DELETE' for method,*_ in server.calls)


def test_prepare_restores_endpoint_self_configuration(environment):
    d,saved,server,_=environment
    automation.prepare(d)
    nodes=server.mapped_nodes(saved[0])
    for name,device in intent.host_devices(saved[0]).items():
        env=server.items[nodes[name]['node_id']]['properties']['environment']
        assert env.splitlines()[0]=='NSSA_ROLE=endpoint'
        config=json.loads(env.split('NSSA_ENDPOINT_CONFIG=',1)[1])
        assert [i['name'] for i in config['interfaces']]==[i['name'] for i in device['interfaces']]
    # A stale or missing self-configuration recreates the endpoint, preserving UUID and cables.
    host=nodes['Endpoint1'];server.items[host['node_id']]['properties']['environment']='NSSA_ROLE=endpoint'
    original_links=deepcopy(server.links())
    automation.prepare(saved[0])
    updated=server.items[host['node_id']]
    assert 'NSSA_ENDPOINT_CONFIG=' in updated['properties']['environment']
    assert sorted(server.links(),key=lambda l:l['link_id'])==sorted(original_links,key=lambda l:l['link_id'])


def test_custom_endpoint_image_is_fetched_without_building_a_different_image(environment):
    _,_,_,commands=environment
    result=lab.ensure_endpoint_image('example/endpoint:1')
    assert result['image']=='example/endpoint:1'
    assert ['pull','example/endpoint:1'] in commands
    assert not any(c[0]=='build' for c in commands)
