"""Versioned, topology-independent intent with strict cross-reference validation."""
import hashlib
import ipaddress as ip
import json
import re
from pathlib import Path
from urllib.parse import urlparse
import yaml
from nssa.settings import ROOT

NAME = re.compile(r'^[A-Za-z][A-Za-z0-9_-]{0,62}$')
INTERFACE = re.compile(r'^(?:GigabitEthernet|FastEthernet|TenGigabitEthernet|Ethernet|Loopback|Port-channel|Vlan)\d+(?:/\d+){0,2}(?:\.\d+)?$')
LINUX_IF = re.compile(r'^[A-Za-z][A-Za-z0-9_.-]{0,14}$')


def load(path=None):return parse(Path(path or ROOT / 'requirements.yaml').read_text())


class UniqueLoader(yaml.SafeLoader):pass

def _mapping(loader, node, deep=False):
    result = {}
    for k, v in node.value:
        key = loader.construct_object(k, deep=deep)
        if not isinstance(key, (str,int)) or key in result:raise ValueError(f'Duplicate or invalid YAML key: {key}')
        result[key] = loader.construct_object(v, deep=deep)
    return result
UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def parse(text, *, allow_draft=False):
    try:
        if len(text) > 2_000_000:raise ValueError('Requirements file exceeds 2 MB.')
        data = yaml.load(text, Loader=UniqueLoader)
        validate(data, allow_draft=allow_draft)
        return data
    except (yaml.YAMLError, RecursionError) as exc:raise ValueError(f'Invalid YAML: {exc}') from exc


def fingerprint(data):return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
def dump(d):return yaml.safe_dump(d, sort_keys=False)
def network_devices(d):return {n:v for n,v in d['devices'].items() if v['role'] != 'host'}
def host_devices(d):return {n:v for n,v in d['devices'].items() if v['role'] == 'host'}
def interfaces(d):return {(n,i['name']):i for n,v in d['devices'].items() for i in v['interfaces']}
def management_ip(v):return str(ip.IPv4Interface(v['management']['address']).ip)
def gns3_settings(d):return d.get('gns3', {})


def require(ok, message):
    if not ok:raise ValueError(message)


def integer(value, low, high, label):
    require(type(value) is int and low <= value <= high, f'{label} must be an integer {low}–{high}.')


def identifier(value, label):require(isinstance(value,str) and NAME.fullmatch(value), f'{label} must be a short identifier (letters, numbers, hyphens, underscores).')

def clean(value, label):
    require(isinstance(value,str) and len(value)<=200 and not any(c in value for c in '\r\n\x00{}'), f'{label} must be a single line without template expressions.')


def keys(obj, allowed, label):
    require(isinstance(obj,dict), f'{label} must be an object.')
    require(not set(obj)-set(allowed),f'{label}: unknown fields {set(obj)-set(allowed)}.')


def validate(d, *, allow_draft=False):
    try:_validate(d, allow_draft=allow_draft)
    except (KeyError,TypeError,AttributeError,IndexError,StopIteration,RecursionError) as exc:
        raise ValueError(f'Missing or invalid requirements field: {exc}') from exc
    return d


def _validate(d, *, allow_draft=False):
    keys(d, ['schema_version','project','gns3','management_network','devices','links','vlans','routing','access_lists','verification','performance'], 'Requirements')
    require(d['schema_version']==2, 'Use schema_version: 2.')
    keys(d['project'], ['name','scenario','objective','members','reflection','phase'], 'Project')
    identifier(d['project']['name'],'Project name')
    for f in ['scenario','objective']:require(isinstance(d['project'].get(f,''),str),f'Project {f} must be text.')
    for m in d['project'].get('members',[]):
        keys(m,['name','student_id'],'Project member')
        require(all(isinstance(v,str) for v in m.values()),'Member fields must be text.')
    g=d.get('gns3',{});keys(g,['url','project_id','project_name'],'GNS3')
    u=urlparse(g.get('url','http://127.0.0.1:3081/v3'))
    require(u.scheme in ['http','https'] and u.hostname and not u.username and not u.password and not u.query and not u.fragment,'GNS3 URL must be HTTP(S), without credentials or query parameters.')
    require(u.path.rstrip('/')=='/v3','GNS3 URL must use the GNS3 3.x /v3 API.')
    if g.get('project_id'):require(bool(re.fullmatch(r'[a-fA-F0-9-]{36}', g['project_id'])),'GNS3 project_id must be a UUID.')
    mg=d.get('management_network')
    mgnet=None
    if mg:
        keys(mg,['cidr','switch_name','nat_name'],'Management network')
        mgnet=ip.IPv4Network(mg['cidr'])
        for k in ['switch_name','nat_name']:identifier(mg[k],k)
    devices=d['devices'];require(isinstance(devices,dict) and (allow_draft or len(devices)>0),'Define at least one device.')
    all_if={};addresses={}; mgaddrs=set(); configured_nets=[]; node_names=set()
    for name,v in devices.items():
        identifier(name,'Device name')
        keys(v,['role','platform','management','gns3','interfaces'],'Device '+name)
        require(v['role'] in ['router','switch','host'],f'{name}: role must be router, switch, or host.')
        require(v['platform']==('linux' if v['role']=='host' else 'ios'),f'{name}: supported platforms are ios network devices and linux hosts.')
        binding=v.get('gns3',{});keys(binding,['name','node_id','template_id','compute_id','image','ports'],name+' GNS3 binding')
        node_name=binding.get('name',name);clean(node_name,'GNS3 node name')
        require(node_name not in node_names,'GNS3 node names must be unique.');node_names.add(node_name)
        for f in ['node_id','template_id']:
            if binding.get(f):require(bool(re.fullmatch(r'[a-fA-F0-9-]{36}',binding[f])),f'{f} must be a UUID.')
        if binding.get('image'):require(bool(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/:@-]*',binding['image'])),'Invalid Docker image.')
        for iface,port in binding.get('ports',{}).items():
            keys(port,['adapter','port'],'GNS3 port mapping')
            integer(port['adapter'],0,255,'Adapter');integer(port.get('port',0),0,4095,'Port')
        management=v.get('management')
        if v['role']!='host':
            keys(management,['address','interface','vlan','port','username_env','password_env','secret_env'],name+' management')
            ma=ip.IPv4Interface(management['address'])
            require(ma.ip not in mgaddrs,f'{name}: duplicate management address.');mgaddrs.add(ma.ip)
            require(ma.network.prefixlen>=31 or ma.ip not in [ma.network.network_address,ma.network.broadcast_address],f'{name}: unusable management IP.')
            if mgnet:require(ma.network==mgnet,f'{name}: management address must be in management_network.cidr.')
            require(INTERFACE.fullmatch(management['interface']),f'{name}: invalid management interface.')
            if 'vlan' in management:integer(management['vlan'],1,4094,'Management VLAN')
            integer(management.get('port',22),1,65535,'SSH port')
            for f in ['username_env','password_env','secret_env']:
                if f in management:require(bool(re.fullmatch('[A-Z][A-Z0-9_]*',management[f])),'Credential references must be environment variable names.')
        require(isinstance(v['interfaces'],list),f'{name}: interfaces must be a list.')
        device_networks={}
        for i in v['interfaces']:
            keys(i,['name','mode','address','gateway','vlan','allowed_vlans','description'],'Interface')
            iface=i['name'];mode=i['mode']
            require(bool((LINUX_IF if v['role']=='host' else INTERFACE).fullmatch(iface)),f'{name}: invalid interface {iface}.')
            require((name,iface) not in all_if,f'{name}: duplicate interface {iface}.')
            require(not management or iface not in [management['interface'],f"Vlan{management.get('vlan')}"] and not iface.startswith(management['interface']+'.'),f'{name}: management interface is reserved.')
            allowed=['host'] if v['role']=='host' else ['routed','subinterface','svi'] + (['access','trunk'] if v['role']=='switch' else [])
            require(mode in allowed,f'{name} {iface}: unsupported mode {mode}.')
            if 'description' in i:clean(i['description'],'Interface description')
            if mode in ['access','subinterface','svi']:integer(i['vlan'],1,4094,'VLAN')
            if mode=='subinterface':require('.' in iface,'Subinterfaces require a parent interface and dot suffix.')
            if mode=='svi':require(iface==f"Vlan{i['vlan']}" and v['role']=='switch','SVI requires a switch Vlan<ID> interface.')
            if mode=='trunk':
                require(isinstance(i['allowed_vlans'],list) and len(i['allowed_vlans'])>0,'Trunks require allowed_vlans.')
                for vid in i['allowed_vlans']:integer(vid,1,4094,'Trunk VLAN')
                require(len(i['allowed_vlans'])==len(set(i['allowed_vlans'])),'Duplicate trunk VLAN.')
            require(mode not in ['access','trunk'] or not i.get('address'),'Layer 2 ports cannot have IP addresses.')
            require(mode not in ['host','subinterface','svi'] or i.get('address'),f'{name} {iface}: address is required.')
            if i.get('address'):
                a=ip.IPv4Interface(i['address'])
                if v['role']!='host':
                    require(a.network not in device_networks,
                        f'{name}: connected subnet {a.network} is assigned to both {device_networks.get(a.network)} and {iface}. IOS requires distinct subnets on separate layer-3 interfaces.')
                    device_networks[a.network]=iface
                require(a.network.prefixlen>=31 or a.ip not in [a.network.network_address,a.network.broadcast_address],f'{name}: unusable IP {a}.')
                require(a.ip not in addresses,f'Duplicate data IP {a.ip}.');addresses[a.ip]=(name,iface)
                if mgnet:require(not a.network.overlaps(mgnet),'Data and management subnets must be isolated.')
                configured_nets.append(a.network)
                if i.get('gateway'):
                    gw=ip.IPv4Address(i['gateway']);require(gw in a.network and gw!=a.ip,'Host gateway must be a different IP in its subnet.')
            if mode=='host':require(v['role']=='host','Host interfaces require host devices.')
            all_if[name,iface]=i
    require(not set(addresses)&mgaddrs,'Data and management addresses collide.')
    for n in configured_nets:
        require(not any(n!=o and n.overlaps(o) for o in configured_nets),f'Overlapping unequal subnet: {n}.')
    vids={}
    for vlan in d['vlans']:
        keys(vlan,['id','name','devices'],'VLAN');integer(vlan['id'],1,4094,'VLAN ID');identifier(vlan['name'],'VLAN name')
        require(vlan['id'] not in vids,'VLAN IDs must be unique.');vids[vlan['id']]=vlan
        require(len(vlan['devices'])>0 and len(vlan['devices'])==len(set(vlan['devices'])),'VLAN devices must be nonempty and unique.')
        for sw in vlan['devices']:
            require(sw in devices and devices[sw]['role']=='switch','VLAN devices must refer to switches.')
            require(devices[sw]['management'].get('vlan')!=vlan['id'],'Data VLAN conflicts with management VLAN.')
    for (n,iface),i in all_if.items():
        if 'vlan' in i:
            require(i['vlan'] in vids,f'{n} {iface}: undefined VLAN.')
            if devices[n]['role']=='switch':require(n in vids[i['vlan']]['devices'],f'{n}: VLAN must be installed on this switch.')
        if i['mode']=='trunk':require(all(vid in vids and n in vids[vid]['devices'] for vid in i['allowed_vlans']),f'{n}: trunk VLANs must exist on switch.')
        if i['mode']=='subinterface':require((n,iface.rsplit('.',1)[0]) in all_if and all_if[n,iface.rsplit('.',1)[0]]['mode']=='routed',f'{n}: define the routed parent for {iface}.')
    used=set()
    for l in d['links']:
        keys(l,['endpoints'],'Link');require(len(l['endpoints'])==2,'A link requires two endpoints.')
        ends=[]
        for e in l['endpoints']:
            keys(e,['device','interface'],'Link endpoint');k=(e['device'],e['interface'])
            require(k in all_if,f'Unknown link endpoint {k}.');require(k not in used,f'Interface cabled twice: {k}.')
            require(all_if[k]['mode'] not in ['svi','subinterface'] and not e['interface'].startswith('Loopback'),'Cable endpoints must be physical interfaces.')
            used.add(k);ends.append(k)
        require(ends[0][0]!=ends[1][0],'A cable must join different devices.')
        ia,ib=(all_if[k] for k in ends)
        if ia.get('address') and ib.get('address'):
            left,right=l['endpoints']
            require(ip.IPv4Interface(ia['address']).network==ip.IPv4Interface(ib['address']).network,f'Directly connected IPs must share a subnet: {left["device"]} {left["interface"]} ({ia["address"]}) and {right["device"]} {right["interface"]} ({ib["address"]}). Update both addresses and their routing networks together.')
        if ia['mode']==ib['mode']=='trunk':require(set(ia['allowed_vlans'])==set(ib['allowed_vlans']),'Trunk VLANs must match at both ends.')
    for (n,iface),i in all_if.items():
        if i['mode'] not in ['svi','subinterface'] and not iface.startswith('Loopback'):require((n,iface) in used,f'{n} {iface}: physical data interface needs a link.')
    # Trace each host's untagged VLAN path to its actual declared gateway.
    peers={}
    for link in d['links']:
        a,b=[(e['device'],e['interface']) for e in link['endpoints']];peers[a]=b;peers[b]=a
    def carries(n,iface,vid):
        i=all_if[n,iface]
        return i['mode']=='access' and i['vlan']==vid or i['mode']=='trunk' and vid in i['allowed_vlans']
    for (host,iface),hi in all_if.items():
        if devices[host]['role']!='host' or not hi.get('gateway'):continue
        gateway=next(((n,port) for (n,port),i in all_if.items() if devices[n]['role']!='host' and i.get('address') and str(ip.IPv4Interface(i['address']).ip)==hi['gateway']),None)
        require(gateway is not None,f'{host}: gateway must name a configured layer 3 interface. Add gateway {hi["gateway"]} to an appropriate router subinterface or switch SVI and cable the VLAN path.')
        peer=peers.get((host,iface));require(peer is not None,f'{host}: gateway interface needs a cable.')
        pi=all_if[peer]
        if peer==gateway and pi['mode']=='routed':continue
        require(devices[peer[0]]['role']=='switch' and pi['mode']=='access',f'{host}: use an access port or a direct routed gateway link.')
        vid=pi['vlan'];todo=[peer[0]];seen=set();found=False
        while todo:
            switch=todo.pop()
            if switch in seen:continue
            seen.add(switch)
            gi=all_if[gateway]
            if gateway[0]==switch and gi['mode']=='svi' and gi['vlan']==vid:found=True;break
            for (n,port),i in all_if.items():
                if n!=switch or not carries(n,port,vid) or (n,port) not in peers:continue
                other=peers[n,port];oi=all_if[other]
                if other==gateway and i['mode']=='access' and oi['mode']=='routed':found=True;break
                if other[0]==gateway[0] and gi['mode']=='subinterface' and gi['vlan']==vid and gi['name'].rsplit('.',1)[0]==other[1] and i['mode']=='trunk':found=True;break
                if devices[other[0]]['role']=='switch' and carries(*other,vid):todo.append(other[0])
            if found:break
        require(found,f'{host}: VLAN {vid} has no continuous access/trunk path to its configured gateway.')
    routing_owners=set()
    for r in d['routing']:
        keys(r,['protocol','asn','process_id','devices'],'Routing')
        require(r['protocol'] in ['eigrp','ospf'],'Supported routing protocols: eigrp, ospf.')
        integer(r['asn'] if r['protocol']=='eigrp' else r['process_id'],1,65535,'Routing process')
        require(isinstance(r['devices'],dict) and len(r['devices'])>0,'Routing needs participating devices.')
        for n,c in r['devices'].items():
            require(n in devices and devices[n]['role']!='host','Unknown routing device.')
            require(n not in routing_owners,'One routing process per device is supported; redistribution is not implicit.');routing_owners.add(n)
            keys(c,['networks','passive_interfaces','router_id'],'Routing device')
            if c.get('router_id'):ip.IPv4Address(c['router_id'])
            require(len(c['networks'])>0,'Routing networks must not be empty.')
            for net in c['networks']:
                if r['protocol']=='ospf':keys(net,['prefix','area'],'OSPF network');integer(net['area'],0,4294967295,'OSPF area');net=net['prefix']
                nn=ip.IPv4Network(net)
                require(any(x.get('address') and ip.IPv4Interface(x['address']).network==nn for (dev,_),x in all_if.items() if dev==n),f'{n}: routing networks must name connected data subnets.')
            passive=c.get('passive_interfaces',[])
            require(len(passive)==len(set(passive)) and all((n,x) in all_if for x in passive),f'{n}: invalid passive interfaces.')
    bindings=set();acls={}
    for a in d['access_lists']:
        keys(a,['name','device','interface','direction','rules'],'ACL');identifier(a['name'],'ACL name')
        n=a['device'];key=(n,a['name']);require(key not in acls,'Duplicate ACL on device.');acls[key]=a
        require((n,a['interface']) in all_if and all_if[n,a['interface']]['mode'] in ['routed','subinterface','svi'],'ACL needs a configured layer 3 interface.')
        binding=(n,a['interface'],a['direction']);require(a['direction'] in ['in','out'] and binding not in bindings,'ACL direction must be unique per interface.');bindings.add(binding)
        require(isinstance(a['rules'],list) and len(a['rules'])>0,'ACL needs rules.');seqs=set()
        for rule in a['rules']:
            keys(rule,['seq','action','protocol','source','destination','source_port','destination_port','tcp_flags','icmp_type'],'ACL rule')
            integer(rule['seq'],1,2147483647,'ACL sequence');require(rule['seq'] not in seqs,'Duplicate ACL sequence.');seqs.add(rule['seq'])
            require(rule['action'] in ['permit','deny'] and rule['protocol'] in ['ip','icmp','tcp','udp'],'Unsupported ACL action/protocol.')
            for f in ['source','destination']:
                if rule[f]!='any':ip.IPv4Network(rule[f])
            for f in ['source_port','destination_port']:
                if f in rule:integer(rule[f],1,65535,'ACL port');require(rule['protocol'] in ['tcp','udp'],'Ports require TCP/UDP.')
            require(rule.get('tcp_flags') in [None,'established'] and (not rule.get('tcp_flags') or rule['protocol']=='tcp'),'Only TCP established is supported.')
            require(rule.get('icmp_type') in [None,'echo-reply'] and (not rule.get('icmp_type') or rule['protocol']=='icmp'),'Only ICMP echo-reply is supported.')
    checks=d['verification'];require(isinstance(checks,list) and (allow_draft or len(checks)>0),'Define success checks.');checkmap={}
    for c in checks:
        keys(c,['id','name','kind','device','protocol','expected_neighbors','network','source','destination','expect','port','banner','tls','path','status_code','body_contains','positive_control','deny_counter'],'Check')
        identifier(c['id'],'Check ID');require(c['id'] not in checkmap,'Duplicate check ID.');checkmap[c['id']]=c
        require(c['kind'] in ['adjacency','route','vlans','ping','tcp','http'],'Unknown check kind.')
        if 'name' in c:clean(c['name'],'Check name')
        if c['kind'] in ['adjacency','route']:
            require(c['device'] in network_devices(d),'Check needs a network device.')
            if c['kind']=='route':ip.IPv4Network(c['network']);require(c.get('protocol') in [None,'connected','static','eigrp','ospf'],'Unknown route protocol.')
            else:
                require(c['protocol'] in ['eigrp','ospf'],'Adjacency needs eigrp or ospf.')
                require(len(c['expected_neighbors'])>0 and len(c['expected_neighbors'])==len(set(c['expected_neighbors'])),'Expected neighbors must be nonempty and unique.')
                for addr in c['expected_neighbors']:ip.IPv4Address(addr)
                require(any(r['protocol']==c['protocol'] and c['device'] in r['devices'] for r in d['routing']),'Adjacency protocol must be configured on device.')
        if c['kind'] in ['ping','tcp','http']:
            require(c['source'] in devices,'Probe source must name a device.');ip.IPv4Address(c['destination'])
            require(c.get('expect','allow') in ['allow','deny'],'Probe expect must be allow or deny.')
            if c['kind'] in ['tcp','http']:
                require(devices[c['source']]['role']=='host','TCP/HTTP probes require a Linux host source.');integer(c['port'],1,65535,'Probe port')
            if c['kind']=='http':
                require(c.get('expect','allow')=='allow','Use a TCP check for blocked HTTP traffic.')
                require(type(c.get('tls',False)) is bool,'tls must be true or false.')
                integer(c.get('status_code',200),100,599,'HTTP status')
                require(isinstance(c.get('path','/'),str) and c.get('path','/').startswith('/') and '\n' not in c.get('path','/'),'HTTP path must start with /.')
            if c.get('expect')=='deny':
                require(c.get('positive_control') in checkmap,'Blocked probes need an earlier positive_control check.')
                control=checkmap[c['positive_control']]
                require(control['kind'] in ['ping','tcp','http'] and control.get('expect','allow')=='allow','Positive control must be an allowed reachability check.')
                counter=c['deny_counter'];keys(counter,['device','acl','sequence'],'Deny counter')
                acl=acls.get((counter['device'],counter['acl']))
                require(acl and any(rule['seq']==counter['sequence'] and rule['action']=='deny' for rule in acl['rules']),'Deny counter must name a configured explicit deny rule.')
    p=d['performance']
    if allow_draft and p=={}:return
    keys(p,['ping_check','adjacency_checks','stable_samples','timeout'],'Performance')
    ping=checkmap.get(p['ping_check']);require(ping and ping['kind']=='ping' and ping.get('expect','allow')=='allow','Timing must reference an allowed ping check.')
    for cid in p.get('adjacency_checks',[]):require(cid in checkmap and checkmap[cid]['kind']=='adjacency','Timing adjacency checks must reference adjacency checks.')
    require({c['id'] for c in checks if c['kind']=='adjacency'}==set(p.get('adjacency_checks',[])),'Timing must include every declared adjacency check.')
    integer(p.get('stable_samples',2),2,10,'Stable samples');integer(p.get('timeout',180),10,900,'Convergence timeout')
