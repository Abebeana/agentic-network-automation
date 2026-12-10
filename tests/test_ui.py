from pathlib import Path
import pytest
from streamlit.testing.v1 import AppTest
from nssa.settings import ROOT
from nssa import intent


@pytest.fixture(autouse=True)
def isolated_design(monkeypatch):
    d=intent.load(ROOT/'examples/mvp.yaml')
    monkeypatch.setattr('ui.pages.requirements',lambda:d)
    monkeypatch.setattr('ui.pages.status',lambda:{'version':None,'nodes':{},'error':'Offline'})
    monkeypatch.setattr('ui.pages.history',lambda *_:[])


def test_overview_shows_verification_after_a_configured_deployment(monkeypatch):
    d=intent.load(ROOT/'examples/mvp.yaml')
    d['gns3']['project_id']='11111111-1111-4111-8111-111111111111'
    monkeypatch.setattr('ui.pages.requirements',lambda:d)
    monkeypatch.setattr('ui.pages.history',lambda *_:[
        {'run_id':'20261122T130254Z-ver','kind':'verification','status':'passed','deployment_to_reachability_seconds':12.5,
         'checks':[{'status':'PASS'},{'status':'PASS'}]},
        {'run_id':'20261122T130200Z-dep','kind':'deployment','status':'configured','checks':[]},
    ])
    def page():
        from ui.pages import overview
        overview()
    app=AppTest.from_function(page,default_timeout=30).run()
    assert not app.exception
    html=' '.join(item.value for item in app.get('html'))
    assert '2 / 2' in html and '12.50s' in html and '2/2 passed' in html and 'Configured' in html


def test_overview_renders_generic_counts():
    app=AppTest.from_file(ROOT/'app.py',default_timeout=30).run()
    assert not app.exception
    assert app.title[0].value=='Overview'
    assert not any('submission' in x.value.lower() for x in app.markdown)


def test_requirements_editor_has_mutable_topology_and_checks():
    def page():
        from ui.pages import requirements_page
        requirements_page()
    app=AppTest.from_function(page,default_timeout=30).run()
    assert not app.exception
    assert len(app.tabs)==5
    assert {'Routing processes','ACL policies','Success checks','Timing criteria','Requirements document'} <= {i.label for i in app.text_area}


def test_artifact_inspector_renders():
    def page():
        from ui.pages import automation
        automation()
    app=AppTest.from_function(page,default_timeout=30).run()
    assert not app.exception
    assert any(b.label=='Generate' for b in app.button)


def test_settings_hides_key():
    def page():
        from ui.pages import settings_page
        settings_page()
    app=AppTest.from_function(page,default_timeout=30).run()
    assert not app.exception
    assert app.text_input[0].value==''


@pytest.mark.parametrize('example',['mvp.yaml','branch-ospf.yaml','branch-eigrp.yaml'])
def test_overview_renders_new_names_and_topology_sizes(monkeypatch,example):
    d=intent.load(ROOT/'examples'/example)
    monkeypatch.setattr('ui.pages.requirements',lambda:d)
    def page():
        from ui.pages import overview
        overview()
    app=AppTest.from_function(page,default_timeout=30).run()
    assert not app.exception
    assert app.title[0].value=='Overview'


def test_structured_form_saves_all_sections_together(monkeypatch):
    from nssa.intent import load
    d=load(ROOT/'examples/mvp.yaml');saved=[]
    monkeypatch.setattr('ui.pages.requirements',lambda:d)
    monkeypatch.setattr('ui.pages.save_requirements',lambda updated:saved.append(updated))
    def page():
        from ui.pages import requirements_page
        requirements_page()
    app=AppTest.from_function(page,default_timeout=30).run()
    scenario=next(i for i in app.text_input if i.label=='Scenario');scenario.set_value('Manufacturing floor')
    next(b for b in app.button if b.label=='Save requirements').click()
    app.run()
    assert not app.exception
    assert saved and saved[0]['project']['scenario']=='Manufacturing floor'
    assert saved[0]['gns3']==d['gns3']
    assert saved[0]['devices']==d['devices']
    intent.validate(saved[0])


@pytest.mark.parametrize('page_name',['overview','requirements_page','automation','deployment','verification','logs_page'])
def test_work_pages_inherit_project_without_switch_controls(monkeypatch,page_name):
    d=intent.load(ROOT/'examples/mvp.yaml')
    d['gns3']['project_id']='11111111-1111-4111-8111-111111111111'
    monkeypatch.setattr('ui.pages.requirements',lambda:d)
    monkeypatch.setattr('ui.pages.status',lambda:{'version':'3.1.0a7','nodes':{},'error':None})
    monkeypatch.setattr('ui.pages.GNS3.templates',lambda self:[])
    def page(name):
        from ui import pages
        getattr(pages,name)()
    app=AppTest.from_function(page,args=(page_name,),default_timeout=30).run()
    assert not app.exception
    assert not ({'Project','Destination','Action','Existing GNS3 project'} & {w.label for kind in (app.selectbox,app.radio) for w in kind})
    assert not any('project' in b.label.lower() for b in app.button)


def test_global_shell_has_one_project_control_and_one_navigation():
    app=AppTest.from_file(ROOT/'app.py',default_timeout=30).run()
    assert not app.exception
    assert len([b for b in app.sidebar.button if b.key=='project-menu'])==1
    links=app.sidebar.get('page_link')
    assert len(links)==7
    assert len({link.proto.label for link in links})==7
    assert not app.get('sidebar_nav')


def test_run_logs_are_scoped_to_project_across_requirement_revisions(monkeypatch):
    from ui.pages import project_runs
    d=intent.load(ROOT/'examples/mvp.yaml')
    d['gns3']['project_id']='11111111-1111-4111-8111-111111111111'
    from copy import deepcopy
    other=deepcopy(d['gns3']);other['project_id']='22222222-2222-4222-8222-222222222222'
    different_server=deepcopy(d['gns3']);different_server['url']='http://other:3081/v3'
    rows=[{'run_id':'old-revision','gns3':d['gns3'],'requirements_sha256':'old'},
          {'run_id':'other-project','gns3':other},
          {'run_id':'other-server','gns3':different_server}]
    monkeypatch.setattr('ui.pages.history',lambda:rows)
    assert [r['run_id'] for r in project_runs(d)]==['old-revision']


def test_verification_filter_preserves_error_details(monkeypatch):
    d=intent.load(ROOT/'examples/mvp.yaml')
    d['gns3']['project_id']='11111111-1111-4111-8111-111111111111'
    monkeypatch.setattr('ui.pages.requirements',lambda:d)
    monkeypatch.setattr('ui.pages.history',lambda *_:[{'run_id':'sample','status':'failed','checks':[
        {'id':'allowed','name':'Allowed ping','seconds':1,'status':'PASS','detail':'reply'},
        {'id':'blocked','name':'Blocked access','seconds':2,'status':'ERROR','detail':'probe unavailable'}]}])
    def page():
        from ui.pages import verification
        verification()
    app=AppTest.from_function(page,default_timeout=30).run()
    assert not app.exception
    app.radio[0].set_value('Failed').run()
    assert not app.exception
    assert [e.label for e in app.expander]==['ERROR · Blocked access']
    assert app.code[0].value=='probe unavailable'


def test_chat_generation_handoff_opens_artifacts_page():
    app=AppTest.from_file(ROOT/'app.py',default_timeout=30)
    app.session_state['show_generated_artifacts']=True
    app.run()
    assert not app.exception
    assert app.title[0].value=='AI & Artifacts'
    assert 'show_generated_artifacts' not in app.session_state


def test_deploy_handles_prerequisites_without_a_fresh_manifest(monkeypatch):
    d=intent.load(ROOT/'examples/mvp.yaml');d['gns3']['project_id']='11111111-1111-4111-8111-111111111111'
    monkeypatch.setattr('ui.pages.requirements',lambda:d)
    monkeypatch.setattr('ui.pages.read_manifest',lambda:None)
    monkeypatch.setattr('ui.pages.GNS3.templates',lambda self:[])
    queued=[];calls=[]
    monkeypatch.setattr('ui.pages.submit',lambda label,fn:queued.append(fn))
    monkeypatch.setattr('ui.pages.lab_automation.deploy',lambda *args:calls.append(args))
    def page():
        from ui.pages import deployment
        deployment()
    app=AppTest.from_function(page,default_timeout=30).run()
    assert not app.exception
    deploy=next(b for b in app.button if b.label=='Deploy')
    assert not deploy.disabled
    assert not any(e.label=='Advanced' for e in app.expander)
    deploy.click().run()
    assert not app.exception and len(queued)==1
    queued[0](lambda _:None)
    assert calls and calls[0][0]==d
