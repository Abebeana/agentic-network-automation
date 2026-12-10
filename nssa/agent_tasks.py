"""Background agent runs and private, durable conversation/activity records."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import threading
import time
import uuid

from nssa import lab_agent, workspace
from nssa.runner import OperationStopped, stop_all as stop_lab_operations
from nssa.settings import RUNTIME, _SECRETS, redact


ACTIVE={'queued','running'}


def scope(url):return hashlib.sha256(url.rstrip('/').encode()).hexdigest()[:20]


def read_json(path,default):
    try:return json.loads(path.read_text())
    except (OSError,ValueError):return deepcopy(default)


def activity_label(event):
    timing = f" · {event['seconds']:.2f}s" if isinstance(event.get('seconds'), (int, float)) else ''
    if event['kind']=='connected':return 'Connected. Planning the next step…'
    if event['kind']=='progress':return str(event['message'])
    if event['kind']=='step':
        name=str(event.get('step') or 'step')
        if event.get('status')=='failed':
            device=' on '+event['device'] if event.get('device') else ''
            return name+' failed'+device+': '+str(event.get('error') or '')+timing
        if event.get('status')=='running':return name+'…'
        return name+' · done'+timing
    name=event.get('tool','Action').replace('_',' ').capitalize()
    suffix={'running':'…','succeeded':' · done','failed':' · failed','unknown':' · outcome uncertain'}
    return name+suffix.get(event.get('status'),'')+timing


class AgentTasks:
    def __init__(self,root=None,run=None):
        self.root=Path(root or RUNTIME/'agent-tasks')
        self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.lock=threading.RLock()
        self.executor=ThreadPoolExecutor(max_workers=1,thread_name_prefix='network-agent')
        self.run=run
        self.futures={}
        self.tasks={p.stem:read_json(p,{}) for p in self.root.glob('run-*.json')}
        self.tasks={r['id']:r for r in self.tasks.values() if r.get('id')}
        for task in self.tasks.values():
            if task['status'] in ACTIVE:
                task.update(status='interrupted',finished_at=time.time(),
                    error='The application restarted before this run finished. Inspect the lab before continuing.')
                self._write('run-'+task['id'],task)
                chat=self.conversation(task['url'])
                if chat.get('task_id')==task['id']:
                    chat['messages'].append({'role':'assistant','content':task['error']})
                    self._write('chat-'+scope(task['url']),chat)

    def _write(self,name,data):
        path=self.root/(name+'.json');temporary=path.with_suffix('.tmp')
        with open(temporary,'w',opener=lambda p,flags:os.open(p,flags,0o600)) as handle:
            handle.write(redact(json.dumps(data,default=str)))
        temporary.replace(path)

    def conversation(self,url):
        with self.lock:
            return read_json(self.root/('chat-'+scope(url)+'.json'),
                {'messages':[],'actions':[],'workflow':{}})

    def save_conversation(self,url,chat):
        with self.lock:self._write('chat-'+scope(url),chat)

    def running(self):
        with self.lock:return any(t['status'] in ACTIVE for t in self.tasks.values())

    def stop_all(self):
        stopped = stop_lab_operations()
        with self.lock:
            for task_id,task in self.tasks.items():
                future = self.futures.get(task_id)
                if task['status'] not in ACTIVE or future is None or not future.cancel():continue
                message = 'The run was stopped by the user before it started.'
                task.update(status='interrupted',finished_at=time.time(),updated_at=time.time(),error=message)
                self._write('run-'+task_id,task)
                chat = self.conversation(task['url'])
                if chat.get('task_id')==task_id:
                    chat['messages'].append({'role':'assistant','content':message})
                    self._write('chat-'+scope(task['url']),chat)
        return stopped

    def latest(self,url):
        with self.lock:
            tasks=[t for t in self.tasks.values() if t['url'].rstrip('/')==url.rstrip('/')]
            return deepcopy(max(tasks,key=lambda t:t['started_at'])) if tasks else None

    def start(self,current,messages,key,model_id,provider_id,state=None):
        with self.lock:
            if self.running():raise ValueError('The agent is already working. Open its current conversation to follow progress.')
            if key:_SECRETS.add(key)
            stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S-')+uuid.uuid4().hex[:8]
            url=current['gns3']['url'];workflow=deepcopy(state or {})
            task={'id':stamp,'url':url,'project_name':current['gns3'].get('project_name') or current['project']['name'],
                  'status':'queued','started_at':time.time(),'updated_at':time.time(),'finished_at':None,
                  'activity':'Starting the agent…','lines':[],'actions':[],'workflow_outcomes':{}}
            self.tasks[stamp]=task;self._write('run-'+stamp,task)
            self._write('chat-'+scope(url),{'messages':deepcopy(messages),'actions':[],
                        'workflow':deepcopy(workflow),'task_id':stamp})
            self.futures[stamp]=self.executor.submit(self._run,stamp,deepcopy(current),
                deepcopy(messages),key,model_id,provider_id,workflow)
            return stamp

    def _progress(self,task_id,event):
        with self.lock:
            task=self.tasks[task_id]
            task.update(updated_at=time.time(),activity=redact(activity_label(event)))
            task['lines']=(task['lines']+[task['activity']])[-100:]
            if event['kind'] in {'tool','step'} and event.get('status')!='running':
                task['actions']=(task['actions']+[deepcopy(event)])[-128:]
            try:
                active=workspace.active()['gns3']
                if active.get('url','').rstrip('/')==task['url'].rstrip('/'):
                    task['project_name']=active.get('project_name') or task['project_name']
            except (OSError,ValueError,KeyError):pass
            self._write('run-'+task_id,task)

    def _run(self,task_id,current,messages,key,model_id,provider_id,workflow):
        with self.lock:
            self.tasks[task_id]['status']='running';self._write('run-'+task_id,self.tasks[task_id])
        result=None
        try:
            result=(self.run or lab_agent.run)(current,messages,key,model_id,provider_id,
                progress=lambda event:self._progress(task_id,event),state=workflow)
            message=result['message']
            with self.lock:
                recorded=list(self.tasks[task_id]['actions'])
            lab_actions=[event for event in recorded if event.get('tool') in {'deploy_lab','verify_lab'} or event.get('step') in {'deploy','verify','ssh'}]
            lab_failed=result.get('status')=='failed' or result.get('verified') is False
            if result.get('verified') is not True:
                lab_failed=lab_failed or any(event.get('status')=='failed' for event in lab_actions)
            unfinished=bool(lab_actions) and result.get('verified') is not True
            status='failed' if lab_failed or unfinished else 'complete'
            error=None if status=='complete' else message
        except BaseException as exc:
            status='interrupted' if isinstance(exc,OperationStopped) or not isinstance(exc,Exception) else 'failed'
            message=redact(str(exc)) or 'The agent stopped before finishing.';error=message
        with self.lock:
            task=self.tasks[task_id]
            task.update(status=status,finished_at=time.time(),updated_at=time.time(),error=error)
            if result:task['agent_run_id']=result.get('run_id')
            self._write('run-'+task_id,task)
            chat={'messages':messages+[{'role':'assistant','content':message}],
                  'actions':deepcopy(task['actions']),'workflow':workflow,'task_id':task_id}
            self._write('chat-'+scope(task['url']),chat)
        return result
