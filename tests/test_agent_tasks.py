from copy import deepcopy
import json
from pathlib import Path
import threading
import time

import pytest
from streamlit.testing.v1 import AppTest

from nssa import intent
from nssa.agent_tasks import AgentTasks, activity_label
from nssa.settings import ROOT


def test_activity_labels_include_measured_duration():
    assert activity_label({'kind':'step','step':'ssh','status':'complete','seconds':4.65})=='ssh · done · 4.65s'
    assert activity_label({'kind':'tool','tool':'deploy_lab','status':'succeeded','seconds':65.87})=='Deploy lab · done · 65.87s'


@pytest.fixture
def current():
    d=intent.load(ROOT/'examples/mvp.yaml')
    d['gns3'].update(url='http://localhost:3081/v3',project_id='11111111-1111-4111-8111-111111111111')
    return d


def test_agent_keeps_working_without_chat_and_restores_transcript(current,tmp_path):
    started=threading.Event();release=threading.Event()
    def run(d,messages,*args,progress,state):
        progress({'kind':'progress','message':'Preparing topology'})
        started.set();assert release.wait(5)
        state['proposal']={'message':'Saved draft'}
        return {'message':'Deployment verified.','run_id':'agent-run','verified':True}
    manager=AgentTasks(tmp_path,run)
    messages=[{'role':'user','content':'Deploy the current lab.'}]
    before=time.monotonic();task_id=manager.start(current,messages,'private-test-key','model','deepseek')
    assert time.monotonic()-before<1 and started.wait(2)
    assert manager.running()
    assert manager.latest(current['gns3']['url'])['activity']=='Preparing topology'
    assert manager.conversation(current['gns3']['url'])['messages']==messages
    with pytest.raises(ValueError,match='already working'):manager.start(current,messages,'key','model','deepseek')
    # No browser/session callback is involved in finishing or saving the result.
    release.set();manager.futures[task_id].result(timeout=3)
    assert not manager.running() and manager.latest(current['gns3']['url'])['status']=='complete'
    manager.executor.shutdown()
    restored=AgentTasks(tmp_path)
    chat=restored.conversation(current['gns3']['url'])
    assert chat['messages'][-1]=={'role':'assistant','content':'Deployment verified.'}
    assert chat['workflow']['proposal']['message']=='Saved draft'
    assert restored.latest(current['gns3']['url'])['agent_run_id']=='agent-run'
    assert all(p.stat().st_mode & 0o777==0o600 for p in tmp_path.glob('*.json'))
    assert all('private-test-key' not in p.read_text() for p in tmp_path.glob('*.json'))
    restored.executor.shutdown()


def test_unresolved_deployment_failure_is_visible(current,isolated_agent_tasks):
    manager=isolated_agent_tasks
    def run(d,messages,*args,progress,state):
        progress({'kind':'tool','tool':'deploy_lab','status':'failed'})
        return {'message':'Deployment failed because a device is unavailable.'}
    manager.run=run
    task_id=manager.start(current,[{'role':'user','content':'Deploy.'}],'key','model','deepseek')
    manager.futures[task_id].result(timeout=3)
    row=manager.latest(current['gns3']['url'])
    assert row['status']=='failed' and row['error']
    assert manager.conversation(current['gns3']['url'])['messages'][-1]['content'].startswith('Deployment failed')


def test_successful_deployment_clears_recovered_prerequisite_failure(current,isolated_agent_tasks):
    manager=isolated_agent_tasks
    def run(d,messages,*args,progress,state):
        progress({'kind':'tool','tool':'deploy_lab','status':'failed'})
        progress({'kind':'tool','tool':'deploy_lab','status':'succeeded'})
        progress({'kind':'step','step':'verify','status':'complete'})
        return {'message':'Regenerated configuration, deployed, and verified.','verified':True}
    manager.run=run
    task_id=manager.start(current,[{'role':'user','content':'Deploy.'}],'key','model','deepseek')
    manager.futures[task_id].result(timeout=3)
    row=manager.latest(current['gns3']['url'])
    assert row['status']=='complete' and not row['error']


def test_restart_marks_unfinished_run_interrupted(current,tmp_path):
    task={'id':'unfinished','url':current['gns3']['url'],'project_name':'Lab','status':'running','started_at':time.time()}
    (tmp_path/'run-unfinished.json').write_text(json.dumps(task))
    manager=AgentTasks(tmp_path)
    row=manager.latest(current['gns3']['url'])
    assert row['status']=='interrupted' and not manager.running()
    assert 'restarted' in row['error']
    manager.executor.shutdown()


def test_failure_is_saved_without_exposing_key(current,isolated_agent_tasks):
    manager=isolated_agent_tasks
    def run(*args,**kwargs):raise ValueError('Provider error using private-provider-key')
    manager.run=run
    task_id=manager.start(current,[{'role':'user','content':'Inspect.'}],'private-provider-key','model','deepseek')
    manager.futures[task_id].result(timeout=3)
    assert manager.latest(current['gns3']['url'])['status']=='failed'
    chat=manager.conversation(current['gns3']['url'])
    assert 'private-provider-key' not in chat['messages'][-1]['content']


def test_global_panel_shows_running_task_and_reopens_chat(current,monkeypatch,isolated_agent_tasks):
    manager=isolated_agent_tasks;started=threading.Event();release=threading.Event()
    def run(d,messages,*args,progress,state):
        progress({'kind':'progress','message':'Waiting for routers to boot'})
        started.set();assert release.wait(5)
        return {'message':'Finished.'}
    manager.run=run
    monkeypatch.setattr('ui.pages.requirements',lambda:current)
    task_id=manager.start(current,[{'role':'user','content':'Build the lab.'}],'key','model','deepseek')
    assert started.wait(2)
    def page():
        from ui.agent_activity import agent_panel
        agent_panel()
    try:
        app=AppTest.from_function(page,default_timeout=10).run()
        assert not app.exception
        assert any('Network assistant · Running' in x.value for x in app.markdown)
        assert any('Waiting for routers to boot' in x.value for x in app.markdown)
        assert any(b.label=='Open chat' and not b.disabled for b in app.button)
        app.button(key='open-agent-chat').click().run()
        assert app.session_state['reopen_network_assistant'] is True
        assert manager.running()
    finally:
        release.set();manager.futures[task_id].result(timeout=3)


def test_stop_all_interrupts_lock_owner_and_releases_lock(current,monkeypatch,isolated_agent_tasks):
    from nssa import runner
    manager=isolated_agent_tasks
    monkeypatch.setattr(runner,'RUNTIME',current and manager.root.parent)
    started=threading.Event()
    def run(*args,**kwargs):
        with runner.exclusive():
            started.set()
            runner.pause(30)
    manager.run=run
    task_id=manager.start(current,[{'role':'user','content':'Build the lab.'}],'key','model','deepseek')
    assert started.wait(2)
    assert manager.stop_all()==1
    manager.futures[task_id].result(timeout=3)
    assert manager.latest(current['gns3']['url'])['status']=='interrupted'
    with runner.exclusive():pass


def test_lock_failure_button_stops_and_continues_original_request(current,monkeypatch,isolated_agent_tasks):
    manager=isolated_agent_tasks
    monkeypatch.setattr('ui.pages.requirements',lambda:current)
    monkeypatch.setattr('ui.lab_assistant.api_key',lambda *_:'fake-key')
    original='Create a brand-new GNS3 project called Hospital-OSPF-E2E and build and verify it.'
    messages=[{'role':'user','content':original},{'role':'assistant','content':'The lab-operation lock is busy.'}]
    task={'id':'locked','url':current['gns3']['url'],'project_name':'Hospital','status':'failed',
          'started_at':time.time()-1,'finished_at':time.time(),'error':'The requested action could not acquire the lab-operation lock.',
          'activity':'Project create failed','lines':[],'actions':[]}
    manager.tasks['locked']=task
    manager.save_conversation(current['gns3']['url'],{'messages':messages,'actions':[],'workflow':{},'task_id':'locked'})
    continued=[]
    monkeypatch.setattr(manager,'start',lambda *args,**kwargs:continued.append((args,kwargs)))
    def page():
        from ui.lab_assistant import lab_chat
        lab_chat()
    app=AppTest.from_function(page,default_timeout=10).run()
    assert not app.exception
    button=next(b for b in app.button if b.label=='Stop all & continue')
    button.click().run()
    assert not app.exception and len(continued)==1
    args,kwargs=continued[0]
    assert args[1][-1]['role']=='user' and original in args[1][-1]['content']
    assert 'Inspect current state first' in args[1][-1]['content']
    assert kwargs['state']=={}
    assert 'agent_continue' not in app.session_state
