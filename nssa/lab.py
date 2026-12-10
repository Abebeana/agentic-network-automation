"""Create or bind arbitrary GNS3 topologies. Management SSH is a separate step."""
from copy import deepcopy
import json
import subprocess
import time
from netmiko import ConnectHandler
from netmiko.exceptions import NetmikoAuthenticationException, NetmikoTimeoutException
from nssa.gns3 import GNS3,docker_node_name,port_for
from nssa.intent import validate, network_devices, host_devices, management_ip
from nssa.settings import ROOT,RUNTIME,device_credentials

ENDPOINT_IMAGE = 'nssa/host:1'


def docker(args,timeout=60):
    p=subprocess.run(['docker',*args],capture_output=True,text=True,timeout=timeout)
    if p.returncode:raise ValueError('Docker operation failed: '+p.stderr[-500:])
    return p.stdout


def ensure_endpoint_image(image=ENDPOINT_IMAGE,progress=lambda x:None,rebuild=False):
    """Build the bundled endpoint, or fetch a declared custom image, only when needed."""
    if rebuild and image!=ENDPOINT_IMAGE:
        raise ValueError('Only the bundled endpoint image has a local build definition.')
    if not rebuild:
        try:
            docker(['image','inspect',image])
            progress('Endpoint image ready: '+image)
            return {'status':'ready','image':image,'built':False}
        except ValueError:
            # A stopped/inaccessible daemon is not a missing image.
            docker(['info','--format','{{.ServerVersion}}'])
    if image==ENDPOINT_IMAGE:
        progress('Building endpoint image: '+image)
        docker(['build','-t',image,str(ROOT/'lab/host')],timeout=300)
    else:
        progress('Fetching endpoint image: '+image)
        docker(['pull',image],timeout=300)
    docker(['image','inspect',image])
    progress('Endpoint image ready: '+image)
    return {'status':'ready','image':image,'built':image==ENDPOINT_IMAGE}


def endpoint_environment(device):
    config={'interfaces':[{'name':i['name'],'address':i['address'],**({'gateway':i['gateway']} if i.get('gateway') else {})}
                          for i in device['interfaces']]}
    return 'NSSA_ROLE=endpoint\nNSSA_ENDPOINT_CONFIG='+json.dumps(config,separators=(',',':'))


def endpoint_node(device):
    binding=device.get('gns3',{})
    count=max([int(i['name'][3:])+1 for i in device['interfaces'] if i['name'].startswith('eth') and i['name'][3:].isdigit()]+[1])
    return {'node_type':'docker','compute_id':binding.get('compute_id','local'),
            'properties':{'image':binding.get('image',ENDPOINT_IMAGE),'adapters':count,
                          'console_type':'none','start_command':'python /opt/nssa/host.py','environment':endpoint_environment(device)}}


def replace_endpoint(g,node,device,progress,reason):
    """Replace a declared Linux endpoint, retaining its UUID, position and cables."""
    links=[l for l in g.links() if any(e['node_id']==node['node_id'] for e in l['nodes'])]
    checkpoint=RUNTIME/('endpoint-'+node['node_id']+'.json')
    checkpoint.write_text(json.dumps({'node':node,'links':links},indent=2));checkpoint.chmod(0o600)
    progress(node['name']+': '+reason)
    if node.get('status')=='started':g.request('POST',g.endpoint('/nodes/'+node['node_id']+'/stop'))
    g.request('DELETE',g.endpoint('/nodes/'+node['node_id']))
    # Deletion settles asynchronously; recreating with the same UUID too early
    # resurrects the old record, including its stale container reference.
    deadline=time.monotonic()+30
    while any(n['node_id']==node['node_id'] for n in g.nodes()):
        if time.monotonic()>=deadline:raise ValueError(node['name']+': the old endpoint node did not finish deleting.')
        from nssa.runner import pause
        pause(1)
    position={k:node[k] for k in ['node_id','name','x','y','z'] if k in node}
    position['name']=docker_node_name(position['name'])
    replacement=g.create_node(**position,**endpoint_node(device))
    for link in links:
        data={k:v for k,v in link.items() if k in ['link_id','nodes','filters','link_style','suspend']}
        # VPCS has one Ethernet port, corresponding to eth0 on the Linux endpoint.
        for end in data['nodes']:
            if end['node_id']==node['node_id']:end.update(adapter_number=0,port_number=0)
        g.request('POST',g.endpoint('/links'),data)
    return replacement


def replace_vpcs(g,node,device,progress):
    return replace_endpoint(g,node,device,progress,'replacing VPCS with the Linux endpoint required by the design')


def connection(device,**extra):
    user,password,secret=device_credentials(device);m=device['management']
    return ConnectHandler(device_type='cisco_ios',host=management_ip(device),port=m.get('port',22),username=user,password=password,secret=secret,
                          conn_timeout=8,auth_timeout=12,banner_timeout=12,read_timeout_override=30,**extra)


def console_connection(name,node,user,password,secret,progress):
    from functools import partial
    log=RUNTIME/('console-'+node['node_id']+'.log')
    started=time.monotonic();deadline=started+300
    for attempt in range(12):
        try:
            console=ConnectHandler(device_type='cisco_ios_telnet',host=node.get('console_host','127.0.0.1'),port=node['console'],username=user,password=password,secret=secret,conn_timeout=15,read_timeout_override=90,session_log=str(log))
            # IOS console prompts can arrive in fragments. A pattern read may
            # consume only a leftover '#', falsely rejecting configuration mode.
            # Netmiko's timing read waits for the complete prompt to settle.
            console.check_config_mode=partial(console.check_config_mode,pattern='')
            return console
        except (NetmikoAuthenticationException,NetmikoTimeoutException) as exc:
            remaining=deadline-time.monotonic()
            if remaining<=0 or attempt==11:
                raise ValueError(f'{name}: console setup failed after {int(time.monotonic()-started)}s: {exc}') from exc
            progress(f'{name}: waiting for IOS console ({int(remaining)}s remaining)')
            from nssa.runner import pause
            pause(min(5,remaining))
        finally:
            if log.exists():log.chmod(0o600)


def create_project(d):
    validate(d);updated=deepcopy(d);g=GNS3(d.get('gns3',{}).get('url'))
    created=g.request('POST','/projects',{'name':d.get('gns3',{}).get('project_name',d['project']['name'])})
    updated.setdefault('gns3',{})['project_id']=created['project_id']
    return updated


def cable_pairs(d):return [[(e['device'],e['interface']) for e in l['endpoints']] for l in d['links']]


def ensure_link(g,a,b,links):
    want=frozenset((a,b));actual=[frozenset((e['node_id'],e['adapter_number'],e['port_number']) for e in l['nodes']) for l in links]
    if want in actual:
        item=links[actual.index(want)]
        if item.get('suspend'):raise ValueError('An expected GNS3 cable is suspended. Resume it before preparing.')
        return
    if any(a in p or b in p for p in actual):raise ValueError('A required GNS3 port is already cabled differently. Inspect the topology; no cables were removed.')
    links.append(g.link(a[0],a[1],b[0],b[1],a[2],b[2]))


def resize_management_fabric(g,sw,mappings,links,owned_nodes,progress):
    connected=[l for l in links if any(e['node_id']==sw['node_id'] for e in l['nodes'])]
    for l in connected:
        if l.get('capturing'):raise ValueError('Stop packet captures on the management fabric before adding ports.')
        if any(e['node_id'] not in owned_nodes|{sw['node_id']} for e in l['nodes']):raise ValueError('Management fabric has unrelated connections; expand its ports manually before preparing.')
    checkpoint=RUNTIME/('management-fabric-'+g.project+'.json')
    checkpoint.write_text(json.dumps({'switch':sw,'links':connected},indent=2));checkpoint.chmod(0o600)
    progress('Expanding management fabric; preserving and restoring its cable definitions')
    detached=[];running=sw.get('status')=='started'
    try:
        if running:g.request('POST',g.endpoint('/nodes/'+sw['node_id']+'/stop'))
        for l in connected:
            g.request('DELETE',g.endpoint('/links/'+l['link_id']));detached.append(l)
        g.update_node(sw['node_id'],properties={'ports_mapping':mappings})
    finally:
        errors=[]
        for l in detached:
            data={k:v for k,v in l.items() if k in ['link_id','nodes','filters','link_style','suspend']}
            try:g.request('POST',g.endpoint('/links'),data)
            except ValueError as exc:errors.append(str(exc))
        if running:g.request('POST',g.endpoint('/nodes/'+sw['node_id']+'/start'))
        if errors:raise ValueError('Could not restore every management cable. Recovery definitions are in '+str(checkpoint))


def prepare(d,g=None,progress=lambda x:None):
    validate(d);g=g or GNS3.for_intent(d)
    metadata=g.request('GET',g.endpoint())
    if metadata.get('status')=='closed':g.request('POST',g.endpoint('/open'))
    # Checkpoint the topology before provisioning or migrating declared Linux endpoints.
    snapshot=g.request('GET',g.endpoint())
    p=RUNTIME/('topology-'+g.project+'.json')
    if not p.exists():p.write_text(json.dumps(snapshot,indent=2))
    nodes=g.mapped_nodes(d)
    images=set()
    for name,device in host_devices(d).items():
        node=nodes.get(name)
        if device.get('gns3',{}).get('compute_id','local')!='local' or (node and node.get('compute_id') not in [None,'local']):
            raise ValueError(f'{name}: endpoint automation requires the local GNS3 Docker compute.')
        if node and node.get('node_type') not in ['docker','vpcs']:
            raise ValueError(f'{name}: the declared Linux endpoint is bound to an unsupported node type.')
        if not node or node.get('node_type')=='vpcs':images.add(device.get('gns3',{}).get('image',ENDPOINT_IMAGE))
    for image in sorted(images):ensure_endpoint_image(image,progress)
    for name,device in host_devices(d).items():
        if name in nodes and nodes[name].get('node_type')=='vpcs':
            nodes[name]=replace_vpcs(g,nodes[name],device,progress)
    for index,(name,v) in enumerate(d['devices'].items()):
        if name in nodes:continue
        b=v.get('gns3',{});position={'x':(index%5)*180,'y':(index//5)*160,'name':b.get('name',name)}
        if v['role']=='host':position['name']=docker_node_name(position['name'])
        progress('Creating '+name)
        if b.get('node_id'):raise ValueError(f'{name}: configured node_id does not exist in this project.')
        if v['role']=='host':
            g.create_node(**position,**endpoint_node(v))
        elif b.get('template_id'):
            g.request('POST',g.endpoint('/templates/'+b['template_id']),position)
        else:raise ValueError(f'{name}: choose an installed GNS3 template_id or bind an existing node in Requirements.')
        nodes=g.mapped_nodes(d)
    for n,v in d['devices'].items():
        node=nodes[n]
        if v['role']=='host' and node.get('node_type')!='docker':raise ValueError(f'{n}: Linux probes need a GNS3 Docker endpoint.')
    # A container restart drops exec-applied addressing, so each endpoint carries
    # its declared interface configuration and restores it at boot. GNS3 recreates
    # the container for an environment change, so the node itself is recreated.
    for name,device in host_devices(d).items():
        node=nodes[name]
        container=node.get('properties',{}).get('container_id')
        stale=False
        if container:
            try:docker(['container','inspect',container])
            except ValueError:stale=True
        if stale or node.get('properties',{}).get('environment')!=endpoint_environment(device):
            nodes[name]=replace_endpoint(g,node,device,progress,'recreating the endpoint so it restores its interface configuration after restarts')
    links=g.links()
    for pair in cable_pairs(d):
        ends=[port_for(nodes[n],iface,d['devices'][n].get('gns3')) for n,iface in pair]
        ensure_link(g,*ends,links)
    mg=d.get('management_network')
    if mg:
        # Optional libvirt NAT fabric. Other deployments can supply their own management cabling.
        raw=g.mapped_nodes();num=len(network_devices(d))
        if mg['switch_name'] not in raw:
            g.create_node(name=mg['switch_name'],node_type='ethernet_switch',compute_id='local',x=-300,y=0,
                properties={'ports_mapping':[{'name':f'Ethernet{i}','port_number':i,'type':'access','vlan':1} for i in range(max(32,num+1))]})
        raw=g.mapped_nodes()
        if mg['nat_name'] not in raw:g.create_node(name=mg['nat_name'],node_type='nat',compute_id='local',x=-500,y=0)
        raw=g.mapped_nodes();links=g.links();sw=raw[mg['switch_name']]
        if sw['node_type']!='ethernet_switch':raise ValueError('The declared management fabric must be a GNS3 Ethernet switch.')
        mappings=deepcopy(sw.get('properties',{}).get('ports_mapping',[]))
        if len(mappings)<num+1:
            next_port=max([p['port_number'] for p in mappings]+[-1])+1
            for index in range(max(32,num+1)-len(mappings)):
                port=next_port+index;mappings.append({'name':f'Ethernet{port}','port_number':port,'type':'access','vlan':1})
            resize_management_fabric(g,sw,mappings,links,{node['node_id'] for node in nodes.values()}|{raw[mg['nat_name']]['node_id']},progress)
            links=g.links()
        def attach(endpoint):
            attached=[l for l in links if any((e['node_id'],e['adapter_number'],e['port_number'])==endpoint for e in l['nodes'])]
            if attached:
                peer=next(e for e in attached[0]['nodes'] if (e['node_id'],e['adapter_number'],e['port_number'])!=endpoint)
                if peer['node_id']!=sw['node_id']:raise ValueError('A management interface is connected to a different node. Existing cables were preserved.')
                if attached[0].get('suspend'):raise ValueError('A management cable is suspended.')
                return
            occupied={e['port_number'] for l in links for e in l['nodes'] if e['node_id']==sw['node_id']}
            free=next((p['port_number'] for p in mappings if p['port_number'] not in occupied),None)
            if free is None:raise ValueError('No free port on the declared management fabric.')
            ensure_link(g,endpoint,(sw['node_id'],0,free),links)
        attach((raw[mg['nat_name']]['node_id'],0,0))
        for n,v in network_devices(d).items():attach(port_for(nodes[n],v['management']['interface'],v.get('gns3')))
    if g.url.rstrip('/').endswith('/v3'):
        for name,device in network_devices(d).items():
            node=nodes[name]
            if not node.get('netmiko_device_type') and not any(str(t).startswith('device_type:') for t in node.get('tags',[])):
                g.update_node(node['node_id'],netmiko_device_type='cisco_ios_telnet')
                progress(name+': enabled native IOS console diagnostics')
    managed_nodes=dict(nodes)
    if mg:
        raw=g.mapped_nodes()
        for name in [mg['switch_name'],mg['nat_name']]:managed_nodes[name]=raw[name]
    project_nodes=g.nodes()
    managed_ids={node['node_id'] for node in managed_nodes.values()}
    if all(node['node_id'] in managed_ids for node in project_nodes):
        if any(node.get('status')!='started' for node in managed_nodes.values()):g.start()
    else:
        for node in managed_nodes.values():
            if node.get('status')!='started':g.request('POST',g.endpoint('/nodes/'+node['node_id']+'/start'))
    check_wiring(d,g)
    progress('Declared topology is started. Management SSH has not been established.')
    return {'status':'prepared','devices':list(nodes),'project_id':g.project}


def host_containers(d,g=None):
    nodes=(g or GNS3.for_intent(d)).mapped_nodes(d);result={}
    for name,v in host_devices(d).items():
        n=nodes.get(name,{})
        if n.get('node_type')!='docker' or n.get('status')!='started':raise ValueError(f'{name}: start its Linux Docker endpoint in GNS3.')
        if n.get('compute_id') not in [None,'local']:raise ValueError(f'{name}: remote Docker computes need a controller adapter. This version executes Docker on the local GNS3 compute.')
        cid=n.get('properties',{}).get('container_id')
        if not cid:raise ValueError(f'{name}: GNS3 has no running container ID.')
        result[name]=cid
    return result


def check_wiring(d,g=None):
    g=g or GNS3.for_intent(d);nodes=g.mapped_nodes(d);links=g.links()
    actual={frozenset((e['node_id'],e['adapter_number'],e['port_number']) for e in l['nodes']) for l in links if not l.get('suspend')}
    for name in d['devices']:
        if name not in nodes:raise ValueError(f'GNS3 device {name} is missing.')
        if nodes[name].get('status')!='started':raise ValueError(f'{name} is stopped. Start the lab first.')
    for pair in cable_pairs(d):
        wanted=frozenset(port_for(nodes[n],iface,d['devices'][n].get('gns3')) for n,iface in pair)
        if wanted not in actual:raise ValueError('GNS3 cable differs from requirements: '+' ↔ '.join(f'{n} {i}' for n,i in pair))
    return True
