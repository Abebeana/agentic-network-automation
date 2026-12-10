"""Bounded, project-scoped access to real deployment and agent failure evidence."""
import json
from pathlib import Path
import re

from nssa import runner, workspace
from nssa.settings import RUNTIME
from nssa.mcp_client import clean


def brief(row):
    result={k:row[k] for k in ['run_id','kind','status','project_name','started_at','finished_at','error',
            'deployment_to_reachability_seconds'] if k in row}
    checks=row.get('checks',[])
    result['passed']=sum(c.get('status')=='PASS' for c in checks)
    result['failed']=sum(c.get('status')!='PASS' for c in checks)
    return clean(result)


def project_runs(d):
    identity=workspace.identity(d)
    if not identity[1]:return []
    return [r for r in runner.history() if workspace.identity({'gns3':r.get('gns3') or {}})==identity]


def context(d):
    rows=project_runs(d)
    row=next((r for r in rows if r.get('kind')=='deployment'),rows[0] if rows else None)
    return brief(row) if row else None


def tail(path,limit=6000):
    if not path.is_file() or path.is_symlink():return ''
    with path.open('rb') as handle:
        handle.seek(0,2);handle.seek(max(0,handle.tell()-limit))
        return clean(handle.read().decode(errors='replace'))


def inspect_run(d,run_id=None):
    rows=project_runs(d)
    if run_id is None:
        row=next((r for r in rows if r.get('kind')=='deployment'),rows[0] if rows else None)
        if row is None:return {'message':'No deployment or verification runs are recorded for this project.'}
        run_id=row['run_id']
    if not re.fullmatch(r'\d{8}T\d{6}Z?-[a-f0-9]{6,8}',run_id):raise ValueError('Use a recorded run ID, not a file path.')
    row=next((r for r in rows if r['run_id']==run_id),None)
    if row:
        folder=runner.LOGS/run_id
        if folder.is_symlink():raise ValueError('Run log links are not supported.')
        logs={name:tail(folder/name) for name in ['deployment.log','verification.log'] if (folder/name).is_file()}
        result={'summary':brief(row),'recent_runs':[brief(r) for r in rows[:5]],'logs':logs,'checks':[
            {**{k:v for k,v in c.items() if k!='detail'},'detail':clean(str(c.get('detail','')))[:600]}
            for c in row.get('checks',[])]}
        evidence='\n'.join(logs.values())
        failures=list(dict.fromkeys(line for line in evidence.splitlines() if '[ERROR]' in line or 'host key mismatch for' in line))[-12:]
        if failures:result['error_evidence']=failures
        if 'host key mismatch for' in evidence:
            result['diagnosis']='Ansible rejected saved SSH identities for recreated lab devices. Native MCP console device-type tags are a separate setting and do not cause this SSH deployment error.'
        return clean(result)
    path=RUNTIME/'agent-runs'/(run_id+'.jsonl')
    if not path.is_file() or path.is_symlink():raise ValueError('No matching run exists in this project.')
    records=[]
    for line in path.read_text().splitlines():
        try:records.append(json.loads(line))
        except ValueError:continue
    identity=workspace.identity(d)
    explicit=[r for r in records if r.get('gns3')]
    matches=any(workspace.identity(r)==identity for r in explicit) if explicit else any(r.get('project_id')==identity[1] for r in records)
    if not identity[1] or not matches:raise ValueError('This agent run belongs to another project.')
    last=records[-1] if records else {}
    result={'run_id':run_id,'kind':'agent','status':last.get('status'),'error':clean(last.get('error')),
            'last_actions':[{k:r[k] for k in ['tool','status','error'] if k in r} for r in records if r.get('tool')][-12:],
            'latest_deployment':context(d)}
    if last.get('message'):result['message']=clean(last['message'])[:5000]
    return clean(result)
