"""Intent-driven read-only checks and deployment-to-reachability measurement."""
import concurrent.futures
import ipaddress as ip
import json
import re
import subprocess
import time
from nssa.intent import network_devices
from nssa.lab import connection
from nssa.steps.ssh import read_output
from nssa.settings import redact


def route_command(c):
    return 'show ip route '+str(ip.IPv4Network(c['network']).network_address)


def collect_device(d,name):
    v=d['devices'][name]
    commands=['show ip interface brief','show ip access-lists','show ip route']
    for r in d['routing']:
        if name in r['devices']:commands.append('show ip '+r['protocol']+' neighbors' if r['protocol']=='eigrp' else 'show ip ospf neighbor')
    if v['role']=='switch':commands+=['show vlan brief','show interfaces trunk']
    for c in d['verification']:
        if c['kind']=='route' and c['device']==name:commands.append(route_command(c))
    with connection(v) as c:
        c.enable();return name,{cmd:read_output(c, cmd) for cmd in dict.fromkeys(commands)}


def collect(d,names=None):
    result={}
    def one(name):
        try:return collect_device(d,name)
        except Exception as exc:return name,{'error':redact(str(exc))}
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        for name,outputs in pool.map(one,names or network_devices(d)):result[name]=outputs
    return result


def output_for(outputs,device,command):
    data=outputs.get(device,{})
    if 'error' in data:raise ValueError(device+': '+data['error'])
    if command not in data:raise ValueError(f'{device}: missing observation {command}.')
    raw=data[command]
    if re.search(r'% (?:Invalid|Error|Incomplete|Ambiguous)',raw):raise ValueError(f'{device}: operational command failed: {raw}')
    return raw


def adjacency(c,outputs):
    command='show ip eigrp neighbors' if c['protocol']=='eigrp' else 'show ip ospf neighbor'
    raw=output_for(outputs,c['device'],command)
    if c['protocol']=='eigrp':actual=set(re.findall(r'^\s*\d+\s+(\d+\.\d+\.\d+\.\d+)\s+',raw,re.M))
    else:actual=set(re.findall(r'^\s*(\d+\.\d+\.\d+\.\d+)\s+\d+\s+FULL\S*\s+',raw,re.M))
    want=set(c['expected_neighbors'])
    return actual==want,f'Expected: {sorted(want)}\nObserved stable neighbors: {sorted(actual)}\n{raw}'


def neighbors(d,outputs):
    checks=[c for c in d['verification'] if c['kind']=='adjacency']
    details=[];ok=bool(checks)
    for c in checks:
        good,detail=adjacency(c,outputs);ok=ok and good;details.append(c['device']+': '+detail)
    return ok,'\n'.join(details)


def python_probe(container,code,timeout=15):
    p=subprocess.run(['docker','exec',container,'python','-c',code],capture_output=True,text=True,timeout=timeout)
    if p.returncode in [125,126,127]:raise ValueError('Probe runner unavailable: '+p.stderr)
    return p.returncode==0,p.stdout+p.stderr


def ping(container,address):
    p=subprocess.run(['docker','exec',container,'ping','-n','-c','2','-W','2',address],capture_output=True,text=True,timeout=12)
    if p.returncode not in [0,1]:raise ValueError('Ping execution failed: '+p.stdout+p.stderr)
    return p.returncode==0 and bool(re.search(r'[1-9]\d* (?:packets )?received',p.stdout)),p.stdout+p.stderr


def tcp(container,address,port=22,banner=None):
    code=f"import socket;s=socket.create_connection(({address!r},{port}),3);s.settimeout(3);"
    if banner:code+=f"b=s.recv(1024).decode(errors='replace');print(b);assert {banner!r} in b;"
    else:code+="print('TCP connected');"
    return python_probe(container,code+'s.close()')


def http(container,c):
    url=f"{'https' if c.get('tls') else 'http'}://{c['destination']}:{c['port']}{c.get('path','/')}"
    code=f"import urllib.request,ssl;r=urllib.request.urlopen({url!r},context=ssl._create_unverified_context(),timeout=5);b=r.read(1048576).decode(errors='replace');print('HTTP',r.status,b);assert r.status=={c.get('status_code',200)};assert {c.get('body_contains','')!r} in b"
    return python_probe(container,code)


def probe(d,c,containers):
    source=d['devices'][c['source']]
    if source['role']=='host':
        container=containers[c['source']]
        if c['kind']=='ping':return ping(container,c['destination'])
        if c['kind']=='tcp':return tcp(container,c['destination'],c['port'],c.get('banner'))
        return http(container,c)
    with connection(source) as cli:
        cli.enable()
        raw=read_output(cli, 'ping '+c['destination'])
    return bool(re.search(r'Success rate is (?:[1-9]\d*) percent',raw)),raw


def deny_counter(d,counter):
    with connection(d['devices'][counter['device']]) as cli:
        cli.enable()
        raw=read_output(cli, 'show ip access-lists '+counter['acl'])
    line=next((l for l in raw.splitlines() if re.match(r'^\s*'+str(counter['sequence'])+r'\s+deny\s',l)),None)
    if line is None:raise ValueError('Required ACL deny sequence is absent: '+raw)
    m=re.search(r'\(([\d,]+) match',line)
    return int(m.group(1).replace(',','')) if m else 0,raw


def destination_control(d,c,containers):
    dest=c['destination']
    owner=next(((n,v) for n,v in d['devices'].items() if any(i.get('address') and str(ip.IPv4Interface(i['address']).ip)==dest for i in v['interfaces'])),None)
    if owner is None:raise ValueError('Blocked probe destination must have an explicit address in the requirements for independent health control.')
    n,v=owner
    if v['role']=='host':
        if c['kind']=='ping':ok,raw=ping(containers[n],dest)
        else:ok,raw=tcp(containers[n],dest,c['port'],c.get('banner'))
    else:
        with connection(v) as cli:
            cli.enable()
            raw=read_output(cli, 'show ip interface brief')
        ok=bool(re.search(re.escape(dest)+r'\s+\S+\s+\S+\s+up\s+up',raw))
    if not ok:raise ValueError('Destination positive control failed: '+raw)
    return raw


def expand_vlans(text):
    result=set()
    for piece in text.strip().split(','):
        if re.fullmatch(r'\d+',piece):result.add(int(piece))
        elif re.fullmatch(r'\d+-\d+',piece):
            a,b=map(int,piece.split('-'));result.update(range(a,min(b,4094)+1))
    return result


def short(interface):
    for a,b in [('TenGigabitEthernet','Te'),('GigabitEthernet','Gi'),('FastEthernet','Fa'),('Ethernet','Eth')]:interface=interface.replace(a,b)
    return interface


def vlan_check(d,outputs):
    details=[]
    for v in d['vlans']:
        for n in v['devices']:
            raw=output_for(outputs,n,'show vlan brief')
            # VLAN records can wrap their access ports onto following lines.
            rows=re.findall(r'^\s*\d+\s+.*?(?=^\s*\d+\s+|\Z)',raw,re.M|re.S)
            line=next((r for r in rows if re.match(r'^\s*'+str(v['id'])+r'\s',r)),'')
            if not re.search(r'^\s*'+str(v['id'])+r'\s+'+re.escape(v['name'])+r'\s+active\b',line):return False,f'{n}: VLAN {v["id"]} missing/inactive/name mismatch.\n{raw}'
            for i in d['devices'][n]['interfaces']:
                if i['mode']=='access' and i['vlan']==v['id'] and not re.search(r'(?<!\w)'+re.escape(short(i['name']))+r'(?![\w/])',line):return False,f'{n}: access membership missing for {i["name"]}.\n{raw}'
            details.append(f'{n}: VLAN {v["id"]} active, membership correct')
    for n,dev in network_devices(d).items():
        trunks=[i for i in dev['interfaces'] if i['mode']=='trunk']
        if not trunks:continue
        raw=output_for(outputs,n,'show interfaces trunk')
        marker='Vlans in spanning tree forwarding state and not pruned'
        if marker not in raw:return False,f'{n}: no forwarding trunk evidence.\n{raw}'
        forwarding=raw.split(marker,1)[1]
        for i in trunks:
            m=re.search(r'^\s*'+re.escape(short(i['name']))+r'\s+([\d,-]+)\s*$',forwarding,re.M)
            if not m or not set(i['allowed_vlans'])<=expand_vlans(m.group(1)):return False,f'{n} {i["name"]}: expected VLANs not forwarding.\n{raw}'
            details.append(f'{n} {i["name"]}: VLANs forwarding')
    return bool(details),'\n'.join(details) or 'No VLAN configuration was defined.'


def evaluate(d,c,containers,outputs,results):
    kind=c['kind']
    if kind=='adjacency':return adjacency(c,outputs)
    if kind=='vlans':return vlan_check(d,outputs)
    if kind=='route':
        raw=output_for(outputs,c['device'],route_command(c))
        found=bool(re.search(r'Routing entry for '+re.escape(c['network'])+r'(?:\s|$)',raw))
        if c.get('protocol'):found=found and bool(re.search(r'Known via "'+c['protocol']+r'(?: \d+)?"',raw))
        return found,raw
    if c.get('expect','allow')=='allow':return probe(d,c,containers)
    control=results.get(c['positive_control'])
    if not control or control['status']!='PASS':return False,'Required positive control did not pass. A timeout cannot establish policy enforcement.'
    health=destination_control(d,c,containers);before,_=deny_counter(d,c['deny_counter'])
    allowed,raw=probe(d,c,containers);after,counters=deny_counter(d,c['deny_counter'])
    return not allowed and after>before,f'Destination control: {health}\nProbe allowed: {allowed}\nExplicit deny counter {before} → {after}\n{raw}\n{counters}'


def wait_reachable(d,containers,start,progress=lambda x:None,timeout=None):
    p=d['performance'];deadline=time.monotonic()+(timeout if timeout is not None else p.get('timeout',180));stable=0
    checkmap={c['id']:c for c in d['verification']};adj=[checkmap[cid] for cid in p.get('adjacency_checks',[])];ping_check=checkmap[p['ping_check']]
    required=p.get('stable_samples',2);vlan_required=any(c['kind']=='vlans' for c in d['verification'])
    observed=list(dict.fromkeys(c['device'] for c in adj))
    if vlan_required:
        observed=list(dict.fromkeys(observed+[n for n,dev in network_devices(d).items()
            if any(i['mode']=='trunk' for i in dev['interfaces']) or n in {sw for v in d['vlans'] for sw in v['devices']}]))
    while time.monotonic()<deadline:
        try:
            outputs=collect(d,observed) if observed else {}
            routing=all(adjacency(c,outputs)[0] for c in adj);reachable,detail=probe(d,ping_check,containers)
            vlans=vlan_check(d,outputs)[0] if vlan_required else True
            stable=stable+1 if routing and vlans and reachable else 0
            progress(f'Convergence sample {stable}/{required}: routing {routing}, VLANs {vlans}, ping {reachable}')
            if stable>=required:return round(time.monotonic()-start,2)
        except Exception as exc:stable=0;progress('Waiting for operational state: '+redact(str(exc))[:200])
        from nssa.runner import pause
        pause(2)
    raise ValueError('Declared routing, VLAN, and reachability state did not stabilize before the timeout. Timing remains unset.')


def run_checks(d,containers,folder,progress=lambda x:None):
    results=[];by_id={};outputs=collect(d);evidence={'devices':outputs}
    try:
        for c in d['verification']:
            started=time.monotonic()
            try:
                ok,detail=evaluate(d,c,containers,outputs,by_id);status='PASS' if ok else 'FAIL'
            except Exception as exc:status,detail='ERROR',redact(str(exc))
            result={'id':c['id'],'name':c.get('name',c['id'].replace('_',' ')),'kind':c['kind'],'status':status,'detail':redact(detail),'seconds':round(time.monotonic()-started,2)}
            results.append(result);by_id[c['id']]=result;progress(f'{c["id"]} {status} · {result["name"]}')
            (folder/'tests.json').write_text(json.dumps(results,indent=2))
    finally:
        (folder/'observations.json').write_text(json.dumps(evidence,indent=2))
        (folder/'verification.log').write_text('\n\n'.join(f'{r["id"]} {r["status"]} {r["name"]}\n{r["detail"]}' for r in results))
    return results
