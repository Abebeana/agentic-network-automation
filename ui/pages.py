from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import queue
import time

import pandas as pd
import streamlit as st
import yaml

from nssa import ai,automation as lab_automation,intent,workspace
from nssa.compiler import write_artifacts
from nssa.gns3 import GNS3
from nssa.runner import verify as verify_run,history,read_manifest,exclusive,binding_refresh_available,refresh_template_bindings
from nssa.settings import ROOT,LOGS,api_key,model,gns3_url,redact,provider
from ui.design import heading,stat,topology,result_rows,badge,stage,empty


@st.cache_resource
def worker_pool():return ThreadPoolExecutor(max_workers=2)


@st.cache_data(ttl=5,show_spinner=False)
def lab_status(url,project,bindings):
    g=GNS3(url,project)
    try:version=g.version()['version']
    except Exception as exc:return {'version':None,'nodes':{},'error':str(exc)}
    try:
        nodes=g.mapped_nodes({'devices':json.loads(bindings)}) if project else {}
        return {'version':version,'nodes':nodes,'error':None}
    except Exception as exc:return {'version':version,'nodes':{},'error':str(exc)}


def requirements():return workspace.active()


def status():
    d=requirements();g=d.get('gns3',{})
    return lab_status(g.get('url',gns3_url()),g.get('project_id'),json.dumps(d['devices'],sort_keys=True))


def recorded_results(d):
    """Deployment and verification are separate records. Show checks from the verification that follows the latest deployment."""
    runs=history(d)
    deployment=next((r for r in runs if r.get('kind')=='deployment'),None)
    verification=next((r for r in runs if r.get('kind')=='verification'),None)
    if deployment and deployment.get('checks') and (not verification or str(deployment.get('run_id',''))>str(verification.get('run_id',''))):
        verification=deployment
    elif verification and deployment and str(verification.get('run_id',''))<str(deployment.get('run_id','')):
        verification=None
    return deployment,verification


def busy():
    from ui.agent_activity import tasks
    job=st.session_state.get('job');return bool(tasks().running() or (job and not job['future'].done()))


def submit(label,fn):
    if busy():st.warning('An operation is running.');return
    messages=queue.Queue()
    st.session_state['job']={'label':label,'future':worker_pool().submit(fn,messages.put),'messages':messages,'lines':[]}


@st.fragment(run_every=2)
def job_panel():
    job=st.session_state.get('job')
    if not job:return
    while not job['messages'].empty():job['lines'].append(redact(str(job['messages'].get())))
    future=job['future'];state='running' if not future.done() else 'complete'
    if future.done():
        try:
            result=future.result()
            if isinstance(result,dict) and result.get('status')=='failed':state='error'
        except Exception as exc:
            state='error'
            if str(exc) not in job['lines']:job['lines'].append(redact(str(exc)))
    box=st.status(job['label']+(' · Running' if state=='running' else ' · Done' if state=='complete' else ' · Failed'),expanded=state=='error',state=state)
    box.code('\n'.join(job['lines'][-20:]) or 'Starting…',language='text',wrap_lines=True)
    if future.done() and st.button('Dismiss',key='dismiss_job'):
        del st.session_state['job'];lab_status.clear();st.rerun()


def save_requirements(d, *, expected_sha=None):
    workspace.save(d, expected_sha=expected_sha)
    changed_project()


def changed_project():
    lab_status.clear()
    st.session_state['requirements_revision']=st.session_state.get('requirements_revision',0)+1


@st.dialog('Projects',width='large')
def project_dialog():
    project_launcher(requirements())


def project_launcher(d):
    action=st.radio('Action',['New','Open','Import'],horizontal=True,label_visibility='collapsed')
    with st.expander('Server'):
        url=st.text_input('Server URL',d.get('gns3',{}).get('url',gns3_url()))
    try:
        if action=='New':
            name=st.text_input('Name',placeholder='My-Network')
            examples=sorted((ROOT/'examples').glob('*.yaml'))
            starter=st.selectbox('Starting point',['Blank network','Current design',*examples],format_func=lambda p:p if isinstance(p,str) else p.stem.replace('-',' ').title())
            if st.button('Create project',type='primary',disabled=busy() or not name.strip()):
                source=workspace.blank(name.strip(),url) if starter=='Blank network' else d if starter=='Current design' else intent.load(starter)
                workspace.create(source,name.strip(),url);changed_project();st.rerun()
        elif action=='Open':
            choices={p['project_id']:p for p in GNS3(url).projects()}
            selected=st.selectbox('Project',list(choices),index=None,format_func=lambda k:choices[k]['name']+' · '+k[:8])
            if not choices:st.caption('No projects on this server.')
            if st.button('Open project',type='primary',disabled=busy() or not selected):
                workspace.open_project(url,selected);changed_project();st.rerun()
        else:
            upload=st.file_uploader('Requirements',type=['yaml','yml','json'])
            if upload is None:return
            imported=intent.parse(upload.getvalue().decode(),allow_draft=True)
            badge(f'{len(imported["devices"])} devices · Valid','good')
            destination=st.radio('Destination',['Current project','New project'],horizontal=True)
            if destination=='New project':
                name=st.text_input('Name',imported['project']['name'])
                if st.button('Create from file',type='primary',disabled=busy() or not name.strip()):
                    workspace.create(imported,name.strip(),url);changed_project();st.rerun()
            else:
                confirmed=st.checkbox('Replace saved requirements')
                if st.button('Import requirements',type='primary',disabled=busy() or not confirmed):
                    target_url,pid=workspace.identity(d)
                    if pid:workspace.open_project(target_url,pid,uploaded=imported);changed_project()
                    else:save_requirements(workspace.apply_design(imported,d))
                    st.rerun()
    except (ValueError,UnicodeDecodeError) as exc:st.error(str(exc))


def ready(d):
    try:intent.validate(d);return True
    except ValueError as exc:
        st.warning('Requirements incomplete.')
        with st.expander('Details'):st.write(str(exc))
        return False


def is_fresh(d,manifest):
    return bool(manifest and manifest.get('compiler_contract')==2 and manifest.get('requirements_sha256')==intent.fingerprint(d))


def require_project(d):
    if d.get('gns3',{}).get('project_id'):return True
    empty('No project connected','Choose a project from the sidebar.')
    return False


def project_runs(d):
    scope=workspace.identity(d)
    return [r for r in history() if (workspace.identity({'gns3':r.get('gns3') or {}})==scope if scope[1] else r.get('requirements_sha256')==intent.fingerprint(d))]


def overview():
    d=requirements();s=status();deployment,verification=recorded_results(d);manifest=read_manifest()
    heading('Overview')
    checks=verification.get('checks',[]) if verification else []
    a,b,c,e=st.columns(4)
    up=sum(s['nodes'].get(n,{}).get('status')=='started' for n in d['devices'])
    with a:stat('Devices',len(d['devices']),f'{up} running')
    with b:stat('VLANs',len(d['vlans']),f'{len(d["links"])} links')
    with c:stat('Checks',f'{sum(x["status"]=="PASS" for x in checks)} / {len(checks)}' if checks else '—','Passed' if checks else 'Not run')
    with e:
        value=verification.get('deployment_to_reachability_seconds') if verification else None
        stat('Reachability',f'{value:.2f}s' if value is not None else '—','Last deployment')
    left,right=st.columns([2.5,1],gap='large')
    with left:
        with st.container(border=True,key='topology-panel'):
            title,action=st.columns([4,1])
            with title:st.subheader('Topology')
            with action:
                if st.button('Refresh',icon=':material/refresh:',disabled=busy()):lab_status.clear();st.rerun()
            if d['devices']:topology(d,s['nodes'])
            else:empty('Your network starts here','Add devices in Requirements.')
            protocols=' / '.join(r['protocol'].upper() for r in d['routing']) or 'Connected'
            st.caption(f'{protocols} · {len(d["access_lists"])} ACLs')
    with right:
        with st.container(border=True,key='card-progress'):
            st.subheader('Progress')
            try:intent.validate(d);valid=True
            except ValueError:valid=False
            stage('Requirements','Ready' if valid else 'Draft','good' if valid else '')
            stage('Artifacts','Ready' if is_fresh(d,manifest) else 'Generate','good' if is_fresh(d,manifest) else '')
            deployed=deployment.get('status') if deployment else None
            stage('Deployment',deployed.title() if deployed else 'Not run','bad' if deployed=='failed' else 'good' if deployed in {'passed','configured'} else '')
            stage('Verification',f'{sum(x["status"]=="PASS" for x in checks)}/{len(checks)} passed' if checks else 'Not run','good' if checks and all(x['status']=='PASS' for x in checks) else '')
        if not d.get('gns3',{}).get('project_id'):st.caption('Connect a project from the sidebar.')


def _records(rows,columns):return pd.DataFrame(rows,columns=columns).fillna('')
def _csv(value):return [x.strip() for x in str(value).split(',') if x.strip()]
def _section(text):return yaml.load(text,Loader=intent.UniqueLoader)


def requirements_page():
    d=requirements();revision=intent.fingerprint(d)[:12]+'-'+str(st.session_state.get('requirements_revision',0))
    title,action=st.columns([4,1])
    with title:heading('Requirements')
    with action:
        if st.button('AI assistant',icon=':material/auto_awesome:',width='stretch'):
            from ui.assistant import requirements_dialog
            requirements_dialog()
    devices=[];ifaces=[];links=[]
    for n,v in d['devices'].items():
        m=v.get('management',{});g=v.get('gns3',{})
        devices.append({'name':n,'role':v['role'],'management_address':m.get('address',''),'management_interface':m.get('interface',''),'management_vlan':str(m.get('vlan','')),
                        'gns3_name':g.get('name',n),'template_id':g.get('template_id',''),'image':g.get('image','')})
        for i in v['interfaces']:ifaces.append({'device':n,'name':i['name'],'mode':i['mode'],'address':i.get('address',''),'gateway':i.get('gateway',''),'vlan':str(i.get('vlan','')),'allowed_vlans':','.join(map(str,i.get('allowed_vlans',[]))),'description':i.get('description','')})
    for l in d['links']:
        a,b=l['endpoints'];links.append({'device_a':a['device'],'interface_a':a['interface'],'device_b':b['device'],'interface_b':b['interface']})
    with st.form('structured_requirements_'+str(revision)):
        tabs=st.tabs(['Devices','Connections','Routing','Policies','Checks'])
        with tabs[0]:
            with st.expander('Design details'):
                name=st.text_input('Design identifier',d['project']['name'])
                scenario=st.text_input('Scenario',d['project'].get('scenario',''))
                objective=st.text_area('Objective',d['project'].get('objective',''))
            edited_devices=st.data_editor(_records(devices,['name','role','management_address','management_interface','management_vlan','gns3_name','template_id','image']),num_rows='dynamic',hide_index=True,width='stretch',key='devices_'+str(revision),column_order=['name','role','management_address','management_interface'],column_config={'name':'Device','role':st.column_config.SelectboxColumn('Role',options=['router','switch','host'],required=True),'management_address':'Management IP','management_interface':'SSH interface','management_vlan':'Mgmt VLAN','gns3_name':'Node','template_id':'Template','image':'Image'})
        with tabs[1]:
            edited_interfaces=st.data_editor(_records(ifaces,['device','name','mode','address','gateway','vlan','allowed_vlans','description']),num_rows='dynamic',hide_index=True,width='stretch',key='interfaces_'+str(revision),column_order=['device','name','mode','address','vlan','gateway','allowed_vlans'],column_config={'device':'Device','name':'Port','mode':st.column_config.SelectboxColumn('Mode',options=['routed','subinterface','svi','access','trunk','host'],required=True),'address':'IP address','gateway':'Gateway','vlan':'VLAN','allowed_vlans':'Allowed VLANs','description':'Description'})
            st.subheader('Links')
            edited_links=st.data_editor(_records(links,['device_a','interface_a','device_b','interface_b']),num_rows='dynamic',hide_index=True,width='stretch',key='links_'+str(revision),column_config={'device_a':'Device A','interface_a':'Port A','device_b':'Device B','interface_b':'Port B'})
        with tabs[2]:
            vr=[{'id':str(v['id']),'name':v['name'],'devices':','.join(v['devices'])} for v in d['vlans']]
            edited_vlans=st.data_editor(_records(vr,['id','name','devices']),num_rows='dynamic',hide_index=True,width='stretch',key='vlans_'+str(revision),column_config={'id':'VLAN','name':'Name','devices':'Devices'})
            routing=st.text_area('Routing processes',yaml.safe_dump(d['routing'],sort_keys=False),height=300,key='routing_'+str(revision))
        with tabs[3]:
            policies=st.text_area('ACL policies',yaml.safe_dump(d['access_lists'],sort_keys=False),height=410,key='acl_'+str(revision))
        with tabs[4]:
            checks=st.text_area('Success checks',yaml.safe_dump(d['verification'],sort_keys=False),height=410,key='checks_'+str(revision))
            timing=st.text_area('Timing criteria',yaml.safe_dump(d['performance'],sort_keys=False),height=170,key='timing_'+str(revision))
        if st.form_submit_button('Save requirements',type='primary',disabled=busy()):
            try:
                updated=deepcopy(d);updated['project'].update(name=name,scenario=scenario,objective=objective);updated['devices']={}
                for row in edited_devices.fillna('').to_dict('records'):
                    n=str(row['name']).strip();role=row['role'];prior=deepcopy(d['devices'].get(n,{}));m=prior.get('management',{});g=prior.get('gns3',{})
                    if n in updated['devices']:raise ValueError('Duplicate device name: '+n)
                    g['name']=row['gns3_name'] or n
                    for f in ['template_id','image']:
                        if row[f]:g[f]=str(row[f])
                        else:g.pop(f,None)
                    v={'role':role,'platform':'linux' if role=='host' else 'ios','gns3':g,'interfaces':[]}
                    if role!='host':
                        m.update(address=str(row['management_address']),interface=str(row['management_interface']))
                        if str(row['management_vlan']).strip():m['vlan']=int(row['management_vlan'])
                        else:m.pop('vlan',None)
                        v['management']=m
                    updated['devices'][n]=v
                for row in edited_interfaces.fillna('').to_dict('records'):
                    i={'name':str(row['name']),'mode':row['mode']};n=row['device']
                    if n not in updated['devices']:raise ValueError('Unknown interface device: '+str(n))
                    for f in ['address','gateway','description']:
                        if row[f]:i[f]=str(row[f])
                    if str(row['vlan']).strip():i['vlan']=int(row['vlan'])
                    if row['allowed_vlans']:i['allowed_vlans']=[int(x) for x in _csv(row['allowed_vlans'])]
                    updated['devices'][n]['interfaces'].append(i)
                updated['links']=[{'endpoints':[{'device':r['device_a'],'interface':r['interface_a']},{'device':r['device_b'],'interface':r['interface_b']}]} for r in edited_links.fillna('').to_dict('records')]
                updated['vlans']=[{'id':int(r['id']),'name':r['name'],'devices':_csv(r['devices'])} for r in edited_vlans.fillna('').to_dict('records')]
                updated.update(routing=_section(routing),access_lists=_section(policies),verification=_section(checks),performance=_section(timing))
                save_requirements(updated);st.toast('Saved');st.rerun()
            except (ValueError,TypeError,KeyError,yaml.YAMLError) as exc:st.error(str(exc))
    with st.expander('Advanced'):
        with st.form('full_document_'+str(revision)):
            text=st.text_area('Requirements document',intent.dump(d),height=600,key='document_'+str(revision))
            if st.form_submit_button('Save document',disabled=busy()):
                try:
                    parsed=intent.parse(text,allow_draft=True)
                    if workspace.identity(parsed)!=workspace.identity(d):raise ValueError('Change projects from the sidebar.')
                    save_requirements(parsed);st.rerun()
                except ValueError as exc:st.error(str(exc))
        st.download_button('YAML',intent.dump(d),'requirements.yaml','application/yaml')
        st.download_button('JSON',json.dumps(d,indent=2),'requirements.json','application/json')


def generate_artifacts(d):
    selected_provider=st.session_state.get('provider_id',provider())
    key=st.session_state.get('api_key_'+selected_provider,'') or api_key(selected_provider)
    selected_model=st.session_state.get('model_id_'+selected_provider,model(selected_provider));frozen=deepcopy(d)
    def run(progress):
        with exclusive():
            progress('Generating configuration')
            result,provenance=ai.generate(frozen,key,selected_model,selected_provider)
            write_artifacts(frozen,ROOT/'ansible',result['host_vars'],provenance)
            progress('Configuration validated')
        return provenance
    submit('Generation',run)


def automation():
    d=requirements();manifest=read_manifest()
    heading('AI & Artifacts')
    if not ready(d):return
    selected_provider=st.session_state.get('provider_id',provider())
    label='DeepSeek' if selected_provider=='deepseek' else 'OpenRouter'
    refresh=not is_fresh(d,manifest) and binding_refresh_available(d)
    with st.container(border=True,key='card-generation'):
        left,right=st.columns([3,1])
        with left:
            st.subheader('Generate configuration')
            st.caption(label+' · '+st.session_state.get('model_id_'+selected_provider,model(selected_provider)))
        with right:badge('Up to date' if is_fresh(d,manifest) else 'Bindings changed' if refresh else 'Needs generation','good' if is_fresh(d,manifest) else '')
        if refresh:
            if st.button('Update bindings',icon=':material/sync:',type='primary',disabled=busy()):
                frozen=deepcopy(d)
                def run(progress):
                    with exclusive():
                        progress('Validating existing configuration')
                        result=refresh_template_bindings(frozen)
                        progress('Bindings updated locally')
                        return result
                submit('Binding update',run)
        elif st.button('Generate',icon=':material/auto_awesome:',type='primary',disabled=busy()):
            generate_artifacts(d)
    if is_fresh(d,manifest):
        with st.container(border=True,key='card-artifacts'):
            st.subheader('Artifacts')
            files=sorted(p for p in (ROOT/'ansible').rglob('*') if p.is_file() and p.suffix in ['.yml','.yaml','.j2','.cfg','.json'])
            if files:
                selected=st.selectbox('File',files,format_func=lambda p:str(p.relative_to(ROOT/'ansible')))
                with st.expander('Preview'):st.code(selected.read_text(),language='json' if selected.suffix=='.json' else 'yaml',line_numbers=True)
                st.download_button('Download',selected.read_bytes(),selected.name,icon=':material/download:')
            with st.expander('Generation details'):
                st.json(manifest.get('provenance',{}))


def deployment():
    d=requirements()
    heading('Deploy')
    if not require_project(d) or not ready(d):return
    with st.container(border=True,key='card-deploy'):
        st.subheader('Deploy & verify')
        st.caption(f'{len(d["devices"])} devices · {len(d["links"])} links · {len(d["verification"])} checks')
        st.write('Set up the lab, apply your design, and run all checks automatically.')
        if st.button('Deploy',icon=':material/play_arrow:',type='primary',disabled=busy()):
            clicked=time.monotonic();frozen=deepcopy(d)
            selected=st.session_state.get('provider_id',provider())
            key=st.session_state.get('api_key_'+selected,'') or api_key(selected)
            selected_model=st.session_state.get('model_id_'+selected,model(selected))
            submit('Deployment',lambda p:lab_automation.deploy(frozen,p,clicked,key,selected_model,selected))


def verification():
    d=requirements()
    heading('Verification')
    if not require_project(d) or not ready(d):return
    if st.button('Run checks',icon=':material/task_alt:',type='primary',disabled=busy()):
        submit('Verification',lambda p:verify_run(deepcopy(d),p))
    runs=history(d)
    if not runs:empty('No results yet','Run checks or deploy your network.');return
    selected=st.selectbox('Run',runs,format_func=lambda r:f'{r["run_id"]} · {r["status"].title()}')
    checks=selected.get('checks',[]);a,b,c=st.columns(3)
    with a:stat('Passed',sum(x['status']=='PASS' for x in checks))
    with b:stat('Failed',sum(x['status']!='PASS' for x in checks))
    with c:
        value=selected.get('deployment_to_reachability_seconds')
        stat('Reachability',f'{value:.2f}s' if value is not None else '—')
    if selected.get('error'):
        st.error('Run failed.')
        with st.expander('Error details'):st.code(selected['error'],wrap_lines=True)
    show=st.radio('Results',['All','Failed','Passed'],horizontal=True,label_visibility='collapsed')
    visible=[c for c in checks if show=='All' or (c['status']=='PASS')==(show=='Passed')]
    if visible:result_rows(visible)
    else:st.caption('No matching checks.')


def logs_page():
    d=requirements();heading('Run Logs')
    runs=project_runs(d)
    if not runs:empty('No runs yet','Deployment and verification logs appear here.');return
    selected=st.selectbox('Run',runs,format_func=lambda r:f'{r["run_id"]} · {r["kind"].title()} · {r["status"].title()}')
    folder=LOGS/selected['run_id'];allowed=['.log','.json','.yaml','.yml','.cfg','.gns3']
    files=sorted(p for p in folder.rglob('*') if p.is_file() and 'backups' not in p.parts and p.suffix in allowed and not p.is_symlink())
    with st.container(border=True,key='card-log'):
        if not files:st.caption('No files for this run.');return
        chosen=st.selectbox('File',files,format_func=lambda p:str(p.relative_to(folder)))
        st.code(chosen.read_text(),language='json' if chosen.suffix=='.json' else 'text',wrap_lines=True,height=400)
        st.download_button('Download',chosen.read_bytes(),chosen.name,icon=':material/download:')


def settings_page():
    d=requirements();heading('Settings')
    options=['deepseek','openrouter'];current=st.session_state.get('provider_id',provider())
    selected_provider=st.selectbox('Provider',options,index=options.index(current) if current in options else 0,format_func=lambda x:'DeepSeek' if x=='deepseek' else 'OpenRouter')
    label='DeepSeek' if selected_provider=='deepseek' else 'OpenRouter'
    with st.form('settings'):
        key=st.text_input('API key',value=st.session_state.get('api_key_'+selected_provider,''),type='password',placeholder='Configured in .env' if api_key(selected_provider) else 'Enter key')
        model_id=st.text_input('Model',st.session_state.get('model_id_'+selected_provider,model(selected_provider)))
        if st.form_submit_button('Save',type='primary',disabled=busy()):
            st.session_state['provider_id']=selected_provider
            st.session_state['api_key_'+selected_provider]=key
            st.session_state['model_id_'+selected_provider]=model_id
            st.toast('Saved')
    with st.expander('Connection'):
        st.code(d.get('gns3',{}).get('url',gns3_url()),language='text')
        if st.button('Test connection'):
            try:st.success('Connected · '+GNS3(d.get('gns3',{}).get('url')).version()['version'])
            except ValueError:st.error('GNS3 unavailable.')
        if st.button('Test MCP', disabled=busy()):
            from nssa.mcp_client import probe
            try:
                with st.spinner('Checking the app’s MCP connection…'):result=probe(d)
                st.success(f"MCP connected · {result['tools']} lab tools available to the app")
            except ValueError as exc:st.error(str(exc))
