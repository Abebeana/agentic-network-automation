"""Frozen Ansible runs, project-scoped reconciliation and honest failure evidence."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime,timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import threading
import time
import uuid
import yaml
from nssa.compiler import assert_state,render,write_artifacts,file_hash,inventory
from nssa.intent import validate,fingerprint,host_devices,network_devices
from nssa.lab import check_wiring,host_containers,connection
from nssa.settings import ROOT,RUNTIME,LOGS,credentials,redact,device_credentials,gns3_url


_operation_lock = ContextVar('network_lab_operation_lock', default=None)
_cancel_scope = ContextVar('network_lab_operation_cancel', default=None)
_thread_holder = threading.local()
_cancel_registry = set()
_cancel_registry_lock = threading.Lock()


class OperationStopped(Exception):
    pass


def checkpoint():
    cancelled = _cancel_scope.get()
    if cancelled is not None and cancelled.is_set():
        raise OperationStopped('The lab operation was stopped by the user.')


def pause(seconds):
    cancelled = _cancel_scope.get()
    if cancelled is None:
        time.sleep(seconds)
    elif cancelled.wait(seconds):
        raise OperationStopped('The lab operation was stopped by the user.')


def stop_all():
    with _cancel_registry_lock:operations = list(_cancel_registry)
    for cancelled in operations:cancelled.set()
    return len(operations)


def _holder_allows(lock_path):
    """The holding thread can re-enter even if a library replaces the task context."""
    return getattr(_thread_holder, 'reentrant', False) and getattr(_thread_holder, 'path', None) == lock_path


@contextmanager
def exclusive(*, reentrant=False):
    lock_path = str((RUNTIME/'operation.lock').resolve())
    if _holder_allows(lock_path) or _operation_lock.get() == (lock_path, True):
        checkpoint()
        yield
        return
    with (RUNTIME/'operation.lock').open('w') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError as exc:raise ValueError('Another lab operation is running. Wait for it to finish.') from exc
        cancelled = threading.Event()
        with _cancel_registry_lock:_cancel_registry.add(cancelled)
        token = _operation_lock.set((lock_path, reentrant))
        cancel_token = _cancel_scope.set(cancelled)
        _thread_holder.path = lock_path
        _thread_holder.reentrant = reentrant
        try:
            checkpoint()
            yield
        finally:
            with _cancel_registry_lock:_cancel_registry.discard(cancelled)
            _cancel_scope.reset(cancel_token)
            _operation_lock.reset(token)
            _thread_holder.path = None
            _thread_holder.reentrant = False
            fcntl.flock(lock,fcntl.LOCK_UN)


def read_manifest(folder=None):
    p=Path(folder or ROOT/'ansible')/'manifest.json'
    if not p.exists():return None
    try:value=json.loads(p.read_text())
    except json.JSONDecodeError as exc:raise ValueError(f'Artifact manifest is not valid JSON: {exc}') from exc
    if not isinstance(value,dict):raise ValueError('Artifact manifest must be a JSON object.')
    return value


def artifact_state(d,folder=None):
    folder=Path(folder or ROOT/'ansible');m=read_manifest(folder)
    if not m or m.get('compiler_contract')!=2 or m.get('requirements_sha256')!=fingerprint(d):raise ValueError('Requirements changed. Generate and validate artifacts before deploying.')
    state={name:yaml.safe_load((folder/'host_vars'/f'{name}.yml').read_text()) for name in m['devices']};assert_state(d,state)
    if yaml.safe_load((folder/'inventory.yml').read_text())!=inventory(d):raise ValueError('Inventory changed after generation. Regenerate artifacts.')
    for name,config in render(state).items():
        if (folder/'rendered'/f'{name}.cfg').read_text()!=config:raise ValueError('Rendered configuration changed after generation. Regenerate artifacts.')
    for rel,digest in m.get('files',{}).items():
        p=(folder/rel).resolve()
        if not p.is_relative_to(folder.resolve()) or not p.is_file() or file_hash(p)!=digest:raise ValueError('Artifact integrity check failed. Regenerate artifacts.')
    return state,m


def binding_refresh_available(d,folder=None):
    """True only when the saved artifacts differ by appliance template ids."""
    from nssa.intent import load
    folder=Path(folder or ROOT/'ansible')
    if not (folder/'requirements.yaml').is_file() or not (folder/'manifest.json').is_file():return False
    try:source=load(folder/'requirements.yaml')
    except ValueError:return False
    m=read_manifest(folder)
    if not m or m.get('compiler_contract')!=2 or m.get('requirements_sha256')!=fingerprint(source):return False
    if fingerprint(d)==fingerprint(source):return False
    def without_templates(value):
        value=deepcopy(value)
        for device in value['devices'].values():
            device.get('gns3',{}).pop('template_id',None)
            if device.get('gns3')=={}:device.pop('gns3')
        return value
    return without_templates(source)==without_templates(d)


def refresh_template_bindings(d,folder=None):
    """Revalidate existing outputs and update template metadata; no provider or GNS3 call."""
    from nssa.intent import load
    folder=Path(folder or ROOT/'ansible')
    if not binding_refresh_available(d,folder):raise ValueError('Network requirements changed. Generate new artifacts.')
    source=load(folder/'requirements.yaml')
    state,m=artifact_state(source,folder)
    provenance=deepcopy(m.get('provenance') or {})
    provenance.setdefault('origin_requirements_sha256',provenance.get('requirements_sha256',fingerprint(source)))
    provenance['requirements_sha256']=fingerprint(d)
    provenance['local_binding_refreshes']=provenance.get('local_binding_refreshes',0)+1
    return write_artifacts(d,folder,state,provenance)


def ansible_env():
    env=os.environ.copy();user,password=credentials()
    env.update(NSSA_USERNAME=user,NSSA_PASSWORD=password,ANSIBLE_CONFIG=str(ROOT/'ansible/ansible.cfg'),ANSIBLE_LOCAL_TEMP='/tmp/nssa-ansible',
        ANSIBLE_PERSISTENT_CONTROL_PATH_DIR='/tmp/nssa-ansible-pc',ANSIBLE_HOST_KEY_CHECKING='True',ANSIBLE_SSH_HOST_KEY_CHECKING='True',ANSIBLE_NOCOLOR='1')
    return env


def cleanup(old,new,existing_interfaces=None):
    commands=[]
    # Only interfaces previously owned by this project are reset. Management is never in state.
    if old:
        for i in sorted(old.get('interfaces',[]),key=lambda i:'.' not in i['name']):
            name=i['name']
            virtual='.' in name or name.startswith(('Vlan','Loopback','Port-channel'))
            if not virtual or existing_interfaces is None or name in existing_interfaces:
                commands.append(('no interface ' if virtual else 'default interface ')+name)
        for v in old.get('vlans',[]):
            if v['id'] not in {x['id'] for x in new['vlans']}:commands.append(f'no vlan {v["id"]}')
    for a in (old or {}).get('acls',[])+new['acls']:commands.append('no ip access-list extended '+a['name'])
    for proto,key,cmd in [('eigrp','asn','no router eigrp '),('ospf','process_id','no router ospf ')]:
        for s in [old or {},new]:
            if s.get(proto):commands.append(cmd+str(s[proto][key]))
        for pid in (old or {}).get('managed_'+proto+'_ids',[]):commands.append(cmd+str(pid))
    return list(dict.fromkeys(commands))


def live_interfaces(d):
    def one(item):
        name,device=item
        with connection(device) as cli:
            cli.enable()
            from nssa.steps.ssh import read_output
            output=read_output(cli, 'show running-config | include ^interface')
        lines=[line.strip() for line in output.splitlines() if line.strip()]
        if any(line.startswith('%') for line in lines):
            raise ValueError(name+': interface inspection was rejected: '+output)
        interfaces=[]
        for line in lines:
            parts=line.split()
            if len(parts)!=2 or parts[0]!='interface':
                raise ValueError(name+': interface inspection could not be proven from '+repr(line)+'.')
            interfaces.append(parts[1])
        if not interfaces:raise ValueError(name+': no interface evidence was returned; reconciliation was stopped.')
        return name,set(interfaces)
    devices=network_devices(d);found={}
    if devices:
        with ThreadPoolExecutor(max_workers=min(4,len(devices))) as pool:
            found.update(pool.map(one,devices.items()))
    return found


def binding_identity(name,binding):
    binding=binding or {};m=binding.get('management') or {};g=binding.get('gns3') or {}
    return {'address':m.get('address'),'interface':m.get('interface'),'vlan':m.get('vlan'),'port':m.get('port',22),'node':g.get('node_id') or g.get('name',name)}


def state_path(d):
    g=d.get('gns3',{})
    scope=json.dumps({'url':g.get('url',gns3_url()).rstrip('/'),'project_id':g.get('project_id')},sort_keys=True)
    return RUNTIME/('applied-'+hashlib.sha256(scope.encode()).hexdigest()[:20]+'.json')


def new_run(kind):
    rid=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:6];folder=LOGS/rid;folder.mkdir()
    return folder,{'run_id':rid,'kind':kind,'started_at':datetime.now(timezone.utc).isoformat(),'status':'running','deployment_to_reachability_seconds':None,'checks':[]}

def save_summary(folder,s):
    p=folder/'summary.json';temp=folder/'summary.tmp';temp.write_text(json.dumps(s,indent=2));temp.replace(p)

def history(d=None):
    rows=[]
    for p in sorted(LOGS.glob('*/summary.json'),reverse=True):
        try:
            r=json.loads(p.read_text())
            if d is None or r.get('requirements_sha256')==fingerprint(d):rows.append(r)
        except (ValueError,OSError):continue
    return rows


def endpoint_commands(d,containers):
    items=[]
    for n,v in host_devices(d).items():
        for i in v['interfaces']:
            prefix=['docker','exec',containers[n],'ip'];iface=i['name']
            args=[['-4','address','flush','dev',iface],['address','add',i['address'],'dev',iface],['link','set',iface,'up']]
            if i.get('gateway'):args.append(['route','replace','default','via',i['gateway'],'dev',iface])
            for argv in args:items.append({'name':n+' '+iface,'argv':prefix+argv})
    return items


def run_ansible(cmd,env,folder,emit):
    # Private raw output is removed after the redacted durable log has been saved.
    output_path=folder/'ansible-output.tmp'
    with output_path.open('w') as output:
        output_path.chmod(0o600)
        process=subprocess.Popen(cmd,env=env,stdout=output,stderr=subprocess.STDOUT,text=True,start_new_session=True)
        offset=0;deadline=time.monotonic()+600
        try:
            while process.poll() is None:
                checkpoint()
                if time.monotonic()>deadline:raise ValueError('Ansible exceeded the ten-minute deployment limit.')
                raw=output_path.read_text()
                for line in raw[offset:].splitlines():
                    if line.strip():emit(line)
                offset=len(raw);time.sleep(.5)
            for line in output_path.read_text()[offset:].splitlines():
                if line.strip():emit(line)
        finally:
            if process.poll() is None:
                os.killpg(process.pid,signal.SIGTERM)
                try:process.wait(timeout=10)
                except subprocess.TimeoutExpired:os.killpg(process.pid,signal.SIGKILL);process.wait()
            output_path.unlink(missing_ok=True)
    if process.returncode:raise ValueError(f'Ansible failed (exit {process.returncode}). Review deployment.log.')


def _finish(folder,d,s):
    checks=s.get('checks',[])
    s['verification_counts']={'total':len(checks),'passed':sum(c.get('status')=='PASS' for c in checks),
                              'failed':sum(c.get('status')!='PASS' for c in checks)}
    s['finished_at']=datetime.now(timezone.utc).isoformat();save_summary(folder,s)


def interface_signature(entry):
    return tuple(sorted((i.get('name'), i.get('address'), i.get('netmask'), i.get('vlan'), tuple(i.get('allowed_vlans') or [])) for i in entry.get('interfaces', [])))


def reassign_removed(old, state, node_names):
    """Carry managed state onto the one current device that still has those interfaces."""
    moves=[]
    for name in sorted(set(old)-set(state)):
        if name in node_names:
            raise ValueError('Previously managed devices were removed: '+name+'. Keep them declared with empty data interfaces to clean them before removing their bindings.')
        signature=interface_signature(old[name])
        if not signature:
            raise ValueError(name+': its GNS3 node is gone and it has no managed interfaces to identify where its configuration remains.')
        matches=[current for current,entry in state.items() if interface_signature(entry)==signature]
        if len(matches)!=1:
            raise ValueError(f'{name}: its GNS3 node is gone and {len(matches)} current devices have its managed interfaces, so the old configuration cannot be cleaned.')
        successor=matches[0]
        if successor in old:
            raise ValueError(f'{name}: {successor} already has managed state, so the removed configuration cannot be cleaned on it.')
        old[successor]=old.pop(name)
        moves.append((name,successor))
    return moves


def changed_bindings(old, state, recorded, current, moved):
    return [n for n in set(old)&set(state) if n not in moved and binding_identity(n,recorded.get(n))!=binding_identity(n,current[n])]


def deploy(d,progress=lambda x:None,clicked_at=None,artifact_dir=None):
    del clicked_at
    with exclusive():
        validate(d);folder,s=new_run('deployment');s.update(requirements_sha256=fingerprint(d),project_name=d['project']['name'],gns3=d.get('gns3'))
        (folder/'requirements.yaml').write_text(yaml.safe_dump(d,sort_keys=False));save_summary(folder,s);log=[]
        def emit(line):
            clean=redact(str(line));log.append(clean);(folder/'deployment.log').write_text('\n'.join(log));progress(clean)
        try:
            emit('Validating generated artifacts and GNS3 wiring')
            state,m=artifact_state(d,artifact_dir)
            for device in d['devices'].values():
                if device['role']!='host':device_credentials(device)
            s.update(ai_source=m['source'],ai_model=m.get('provenance',{}).get('model'))
            check_wiring(d);containers=host_containers(d)
            from nssa.gns3 import save_topology
            save_topology(d,folder)
            artifacts=folder/'artifacts';write_artifacts(d,artifacts,state,m['provenance']);(folder/'backups').mkdir(mode=0o700)
            previous=state_path(d);record=json.loads(previous.read_text()) if previous.exists() else {};old=record.get('state',{})
            current_bindings={n:{'management':v.get('management'),'gns3':v.get('gns3')} for n,v in d['devices'].items() if v['role']!='host'}
            from nssa.gns3 import GNS3
            node_names={node['name'] for node in GNS3.for_intent(d).nodes()}
            moves=reassign_removed(old,state,node_names)
            for old_name,new_name in moves:
                emit(f'{old_name} is not in the project. {new_name} has the same managed interfaces, so {old_name} cleanup will run on {new_name}.')
            changed=changed_bindings(old,state,record.get('bindings',{}),current_bindings,{new for _,new in moves})
            if changed:raise ValueError(changed[0]+': management/node binding changed since deployment. Restore its original binding and remove owned configuration before rebinding.')
            variables={'artifact_dir':str(artifacts),'run_dir':str(folder),'endpoint_commands':endpoint_commands(d,containers)}
            existing=live_interfaces(d) if any(old.get(n) for n in state) else {}
            variables['cleanup_by_device']={n:cleanup(old.get(n),state[n],existing.get(n)) for n in state}
            varfile=folder/'deployment-vars.json';varfile.write_text(json.dumps(variables,indent=2))
            executable=ROOT/'.venv/bin/ansible-playbook'
            cmd=[str(executable),'-i',str(artifacts/'inventory.yml'),str(artifacts/'site.yml'),'-e','@'+str(varfile)]
            emit('Checking Ansible playbook syntax')
            check=subprocess.run(cmd+['--syntax-check'],env=ansible_env(),capture_output=True,text=True,timeout=45)
            emit(check.stdout+check.stderr)
            if check.returncode:raise ValueError('Ansible syntax check failed.')
            merged={}
            for n,now in state.items():
                prior=old.get(n,{})
                merged[n]={**now}
                for field,key in [('interfaces','name'),('vlans','id'),('acls','name')]:merged[n][field]=list({i[key]:i for i in prior.get(field,[])+now[field]}.values())
                for proto,key in [('eigrp','asn'),('ospf','process_id')]:merged[n]['managed_'+proto+'_ids']=sorted(set(prior.get('managed_'+proto+'_ids',[])+[x[proto][key] for x in [prior,now] if x.get(proto)]))
            previous.write_text(json.dumps({'state':merged,'bindings':current_bindings},indent=2))
            emit('Deploying the frozen desired state with Ansible over SSH')
            run_ansible(cmd,ansible_env(),folder,emit)
            previous.write_text(json.dumps({'state':state,'bindings':current_bindings},indent=2))
            s['status']='configured'
        except Exception as exc:s.update(status='failed',error=redact(str(exc)));emit(s['error'])
        finally:_finish(folder,d,s)
        return s


def wait_management(d,progress=lambda x:None,timeout=None):
    """Give powered-on devices time to boot IOS and open management SSH before checks run."""
    from nssa.steps.ssh import unreachable
    devices=network_devices(d)
    if not devices:return
    limit=timeout if timeout is not None else max(420,int(d['performance'].get('timeout',180)))
    deadline=time.monotonic()+limit;down=sorted(devices)
    while down:
        with ThreadPoolExecutor(max_workers=min(4,len(down))) as pool:
            problems=dict(zip(down,pool.map(lambda name:unreachable(devices[name]),down)))
        down=[name for name in down if problems[name]]
        if not down:return
        if time.monotonic()>=deadline:break
        progress('Waiting for management SSH on: '+', '.join(down))
        pause(5)
    raise ValueError('Management SSH did not come up on: '+', '.join(down)+'. If the devices have finished booting, run the deployment workflow once; it reinstalls management access from the console.')


def verify(d,progress=lambda x:None,clicked_at=None):
    with exclusive():
        validate(d);folder,s=new_run('verification');s.update(requirements_sha256=fingerprint(d),project_name=d['project']['name'],gns3=d.get('gns3'))
        (folder/'requirements.yaml').write_text(yaml.safe_dump(d,sort_keys=False));save_summary(folder,s)
        try:
            check_wiring(d);containers=host_containers(d)
            from nssa.gns3 import save_topology
            save_topology(d,folder)
            from nssa.verification import run_checks,wait_reachable
            progress('Confirming management SSH is up before running checks')
            wait_management(d,progress)
            if clicked_at is not None:
                progress('Waiting for the declared routing adjacencies and end-to-end ping')
                metric=wait_reachable(d,containers,clicked_at,progress=progress)
                s['deployment_to_reachability_seconds']=metric
                progress(f'Deployment-to-Reachability Time: {metric:.2f} seconds')
            s['checks']=run_checks(d,containers,folder,progress)
            failed=[c['id'] for c in s['checks'] if c.get('status')!='PASS']
            s['status']='passed' if s['checks'] and not failed else 'failed'
            if failed:s['error']='Verification failed: '+', '.join(failed)
        except Exception as exc:
            s.update(status='failed',error=redact(str(exc)))
            (folder/'verification.log').write_text(s['error'])
        finally:_finish(folder,d,s)
        return s
