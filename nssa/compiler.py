"""Compile general intent to structured variables, inventory and trusted automation."""
from copy import deepcopy
import hashlib
import ipaddress as ip
import json
from pathlib import Path
import shutil
import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from nssa.intent import validate, fingerprint, network_devices, management_ip
from nssa.settings import ROOT


def acl_address(value):
    if value=='any':return value
    n=ip.IPv4Network(value)
    return f'host {n.network_address}' if n.prefixlen==32 else f'{n.network_address} {n.hostmask}'


def acl_line(r):
    s=f"{r['seq']} {r['action']} {r['protocol']} {acl_address(r['source'])}"
    if 'source_port' in r:s+=f" eq {r['source_port']}"
    s+=' '+acl_address(r['destination'])
    if 'destination_port' in r:s+=f" eq {r['destination_port']}"
    if r.get('tcp_flags'):s+=' '+r['tcp_flags']
    if r.get('icmp_type'):s+=' '+r['icmp_type']
    return s


def desired_state(d):
    validate(d);state={}
    for name,v in network_devices(d).items():
        s={'device_role':v['role'], 'interfaces':[], 'vlans':[], 'acls':[], 'eigrp':None, 'ospf':None,
           'ip_routing':v['role']=='router' or any(i['mode'] in ['svi','routed','subinterface'] and i.get('address') for i in v['interfaces'])}
        for i in v['interfaces']:
            a=ip.IPv4Interface(i['address']) if i.get('address') else None
            s['interfaces'].append({'name':i['name'],'description':i.get('description',i['name']), 'mode':i['mode'],
                                    'address':str(a.ip) if a else None,'netmask':str(a.netmask) if a else None,
                                    'vlan':i.get('vlan'),'allowed_vlans':i.get('allowed_vlans',[]),'acl_in':None,'acl_out':None})
        s['vlans']=[{'id':vlan['id'],'name':vlan['name']} for vlan in d['vlans'] if name in vlan['devices']]
        for a in d['access_lists']:
            if a['device']!=name:continue
            s['acls'].append({'name':a['name'],'rules':deepcopy(sorted(a['rules'],key=lambda r:r['seq']))})
            next(i for i in s['interfaces'] if i['name']==a['interface'])['acl_'+a['direction']]=a['name']
        for r in d['routing']:
            if name not in r['devices']:continue
            c=r['devices'][name];nets=[]
            for n in c['networks']:
                nn=ip.IPv4Network(n if isinstance(n,str) else n['prefix'])
                nets.append({'network':str(nn.network_address),'wildcard':str(nn.hostmask),**({'area':n['area']} if isinstance(n,dict) else {})})
            info={'networks':nets,'passive_interfaces':c.get('passive_interfaces',[]),'router_id':c.get('router_id')}
            info['asn' if r['protocol']=='eigrp' else 'process_id']=r['asn' if r['protocol']=='eigrp' else 'process_id']
            s[r['protocol']]=info
        state[name]=s
    return state


def state_difference(expected, candidate, path='host_vars'):
    if type(expected) is not type(candidate):return f'{path}: expected {type(expected).__name__}, received {type(candidate).__name__}'
    if isinstance(expected,dict):
        if set(expected)!=set(candidate):return f'{path}: missing fields {sorted(set(expected)-set(candidate))}, extra fields {sorted(set(candidate)-set(expected))}'
        for key in expected:
            difference=state_difference(expected[key],candidate[key],path+'.'+key)
            if difference:return difference
    elif isinstance(expected,list):
        if len(expected)!=len(candidate):return f'{path}: expected {len(expected)} items, received {len(candidate)}'
        for index,(a,b) in enumerate(zip(expected,candidate)):
            difference=state_difference(a,b,f'{path}[{index}]')
            if difference:return difference
    elif expected!=candidate:return f'{path}: expected {expected!r}, received {candidate!r}'
    return None


def assert_state(d,candidate):
    difference=state_difference(desired_state(d),candidate)
    if difference:raise ValueError('AI output changed required desired state. '+difference+'. Nothing was written or deployed.')
    return candidate


def render(state):
    env=Environment(loader=FileSystemLoader(ROOT/'ansible/templates'),undefined=StrictUndefined,trim_blocks=True,lstrip_blocks=True)
    env.globals['acl_line']=acl_line
    return {name:env.get_template('device.j2').render(**v,hostname=name)+'\n' for name,v in state.items()}


def inventory(d):
    groups={role:{'hosts':{}} for role in ['routers','switches']}
    for name,v in network_devices(d).items():
        m=v['management']
        env=lambda key,default:"{{ lookup('ansible.builtin.env', '"+m.get(key,default)+"') }}"
        groups['routers' if v['role']=='router' else 'switches']['hosts'][name]={
            'ansible_host':management_ip(v), 'ansible_port':m.get('port',22),
            'ansible_user':env('username_env','NSSA_USERNAME'), 'ansible_password':env('password_env','NSSA_PASSWORD'),
            'ansible_become_password':env('secret_env',m.get('password_env','NSSA_PASSWORD'))}
    return {'all':{'children':{'network':{'vars':{'ansible_connection':'ansible.netcommon.network_cli','ansible_network_os':'cisco.ios.ios',
            'ansible_network_cli_ssh_type':'paramiko','ansible_become':True,'ansible_become_method':'enable'},'children':groups}}}}


def file_hash(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_artifacts(d,folder,state=None,provenance=None):
    validate(d);state=assert_state(d,state) if state is not None else desired_state(d);folder=Path(folder)
    for sub in ['host_vars','rendered','group_vars','templates']:(folder/sub).mkdir(parents=True,exist_ok=True)
    # Old artifacts must not leave ghost devices in a regenerated project.
    for sub,ext in [('host_vars','*.yml'),('rendered','*.cfg')]:
        for p in (folder/sub).glob(ext):p.unlink()
    for name,v in state.items():(folder/'host_vars'/f'{name}.yml').write_text(yaml.safe_dump(v,sort_keys=False))
    for name,config in render(state).items():(folder/'rendered'/f'{name}.cfg').write_text(config)
    (folder/'inventory.yml').write_text(yaml.safe_dump(inventory(d),sort_keys=False))
    for source in [ROOT/'ansible/site.yml',ROOT/'ansible/ansible.cfg',ROOT/'ansible/templates/device.j2']:
        target=folder/source.relative_to(ROOT/'ansible')
        if source.resolve()!=target.resolve():shutil.copy2(source,target)
    (folder/'requirements.yaml').write_text(yaml.safe_dump(d,sort_keys=False))
    hashes={str(p.relative_to(folder)):file_hash(p) for p in folder.rglob('*') if p.is_file() and p.name!='manifest.json'}
    m={'schema_version':2,'compiler_contract':2,'requirements_sha256':fingerprint(d),'source':(provenance or {}).get('source','compiler'),
       'provenance':provenance or {},'devices':list(state),'files':hashes}
    (folder/'manifest.json').write_text(json.dumps(m,indent=2));return m
