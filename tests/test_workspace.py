"""Project lifecycle tests through the API adapter, persistence and Streamlit UI."""
from copy import deepcopy
import httpx
import pytest
from streamlit.testing.v1 import AppTest
from nssa import intent, workspace
from nssa.settings import ROOT


@pytest.fixture
def lab(tmp_path, monkeypatch):
    initial = intent.load(ROOT / 'examples/mvp.yaml')
    (tmp_path / 'requirements.yaml').write_text(intent.dump(initial))
    monkeypatch.setattr(workspace, 'ROOT', tmp_path)
    monkeypatch.setattr(workspace, 'RUNTIME', tmp_path / 'runtime')
    (tmp_path / 'runtime').mkdir()
    monkeypatch.setattr('nssa.runner.RUNTIME', tmp_path / 'runtime')
    projects = {};calls = []

    def request(method, url, json=None, **kwargs):
        calls.append((method, url, json))
        server, route = url.split('/v3', 1)
        server += '/v3'
        key = (server, route.split('/')[2]) if route.startswith('/projects/') else None
        if method == 'POST' and route == '/projects':
            key = (server, json['project_id'])
            projects[key] = {**json, 'status': 'opened'}
            body = projects[key]
        elif route == '/projects':
            body = [p for (host, _), p in projects.items() if host == server]
        elif key not in projects:
            return httpx.Response(404, request=httpx.Request(method, url))
        elif route.endswith('/open'):
            projects[key]['status'] = 'opened';body = projects[key]
        else:body = projects[key]
        return httpx.Response(200, json=body, request=httpx.Request(method, url))

    monkeypatch.setattr('nssa.gns3.httpx.request', request)
    return initial, projects, calls


def test_create_switch_reopen_restores_each_network(lab):
    initial, projects, calls = lab
    a = workspace.create(initial, 'Campus-A', 'http://localhost:3081/v3')
    a['project']['objective'] = 'Keep this campus policy'
    workspace.save(a)
    b = workspace.create(workspace.blank('Branch-B', 'http://localhost:3081/v3'), 'Branch-B', 'http://localhost:3081/v3')
    assert not b['devices']
    assert a['gns3']['project_id'] != b['gns3']['project_id']
    projects[workspace.identity(a)]['status'] = 'closed'
    reopened = workspace.open_project(*workspace.identity(a))
    assert reopened == a
    assert workspace.active() == a
    assert projects[workspace.identity(a)]['status'] == 'opened'
    assert workspace.open_project(*workspace.identity(b)) == b
    assert any(method == 'POST' and url.endswith('/open') for method, url, _ in calls)


def test_foreign_project_opens_blank_without_carrying_outgoing_requirements(lab):
    initial, projects, _ = lab
    a = workspace.create(initial, 'Campus-A', 'http://localhost:3081/v3')
    pid = '11111111-1111-4111-8111-111111111111'
    projects[('http://other:3081/v3', pid)] = {'name': 'Existing GNS3 Lab', 'project_id': pid, 'status': 'closed'}
    opened = workspace.open_project('http://other:3081/v3', pid)
    assert opened['gns3']['project_name'] == 'Existing GNS3 Lab'
    assert not opened['devices']
    assert workspace.saved(*workspace.identity(a)) == a


def test_upload_rebinds_and_checkpoints_only_selected_project(lab):
    initial, _, calls = lab
    a = workspace.create(initial, 'Campus-A', 'http://localhost:3081/v3')
    b = workspace.create(initial, 'Campus-B', 'http://localhost:3081/v3')
    imported = deepcopy(a)
    imported['project']['objective'] = 'Uploaded new policy'
    for device in imported['devices'].values():
        device.setdefault('gns3', {})['node_id'] = '11111111-1111-4111-8111-111111111111'
    calls.clear()
    updated = workspace.open_project(*workspace.identity(b), uploaded=imported)
    assert workspace.identity(updated) == workspace.identity(b)
    assert updated['project']['objective'] == 'Uploaded new policy'
    assert all(not v.get('gns3', {}).get('node_id') for v in updated['devices'].values())
    assert workspace.saved(*workspace.identity(a)) == a
    assert list(workspace.project_path(*workspace.identity(b)).parent.glob('requirements-*.yaml'))
    assert all(method == 'GET' for method, _, _ in calls)  # No topology mutation on import.


def test_server_scoping_even_for_identical_uuid(lab):
    initial, projects, _ = lab
    a = workspace.create(initial, 'Campus-A', 'http://localhost:3081/v3')
    pid = a['gns3']['project_id']
    projects[('http://other:3081/v3', pid)] = {'project_id': pid, 'name': 'Other', 'status': 'opened'}
    b = workspace.open_project('http://other:3081/v3', pid)
    assert not b['devices']
    assert workspace.saved(*workspace.identity(a)) == a
    assert workspace.project_path(*workspace.identity(a)) != workspace.project_path(*workspace.identity(b))


def test_new_project_drops_old_node_bindings_and_failure_preserves_active(lab, monkeypatch):
    initial, _, _ = lab
    for v in initial['devices'].values():v.setdefault('gns3', {})['node_id'] = '11111111-1111-4111-8111-111111111111'
    created = workspace.create(initial, 'New-Network', 'http://localhost:3081/v3')
    assert all(not v.get('gns3', {}).get('node_id') for v in created['devices'].values())
    def unavailable(*args, **kwargs):raise httpx.ConnectError('unavailable')
    monkeypatch.setattr('nssa.gns3.httpx.request', unavailable)
    with pytest.raises(ValueError, match='GNS3 request failed'):
        workspace.create(initial, 'Failed-Network', 'http://localhost:3081/v3')
    assert workspace.active() == created


def test_drafts_are_editable_but_not_deployable(lab):
    d = workspace.blank('Empty-Lab', 'http://localhost:3081/v3')
    workspace.save(d)
    assert workspace.active() == d
    with pytest.raises(ValueError, match='at least one device'):intent.validate(d)
    with pytest.raises(ValueError, match='at least one device'):intent.parse(intent.dump(d))
    d['links'] = [{'endpoints': [{'device': 'Missing', 'interface': 'eth0'}]*2}]
    with pytest.raises(ValueError):intent.validate(d, allow_draft=True)


def test_projects_ui_creates_then_reopens_network(lab):
    def page():
        from ui.pages import project_launcher,requirements
        project_launcher(requirements())
    app = AppTest.from_function(page, default_timeout=30).run()
    assert not app.exception
    next(i for i in app.text_input if i.label == 'Name').set_value('UI-Lab').run()
    next(b for b in app.button if b.label == 'Create project').click()
    app.run()
    assert not app.exception
    assert workspace.active()['gns3']['project_name'] == 'UI-Lab'
    pid = workspace.active()['gns3']['project_id']
    app.radio[0].set_value('Open').run()
    next(s for s in app.selectbox if s.label == 'Project').select(pid).run()
    next(b for b in app.button if b.label == 'Open project').click()
    app.run()
    assert not app.exception
    assert workspace.active()['gns3']['project_id'] == pid


def test_blank_requirements_editor_and_operational_pages_render(lab):
    workspace.save(workspace.blank('Empty-Lab', 'http://localhost:3081/v3'))
    def page():
        from ui.pages import requirements_page
        requirements_page()
    app = AppTest.from_function(page, default_timeout=30).run()
    assert not app.exception
    assert len(app.tabs) == 5
    def deployment():
        from ui.pages import deployment
        deployment()
    app = AppTest.from_function(deployment, default_timeout=30).run()
    assert not app.exception
    assert not any(b.label == 'Prepare' for b in app.button)


def test_artifacts_from_another_project_are_rejected(lab, tmp_path):
    from nssa.compiler import write_artifacts
    from nssa.runner import artifact_state
    initial, _, _ = lab
    a = workspace.create(initial, 'Campus-A', 'http://localhost:3081/v3')
    b = workspace.create(initial, 'Campus-B', 'http://localhost:3081/v3')
    folder = tmp_path / 'artifacts'
    write_artifacts(a, folder)
    artifact_state(a, folder)
    with pytest.raises(ValueError, match='Requirements changed'):artifact_state(b, folder)


def test_stale_ai_draft_cannot_overwrite_another_active_project(lab):
    initial,_,_=lab
    original=workspace.active()
    fingerprint=intent.fingerprint(original)
    switched=workspace.create(initial,'Other-Network','http://localhost:3081/v3')
    with pytest.raises(ValueError,match='Requirements changed'):
        workspace.save(original,expected_sha=fingerprint)
    assert workspace.active()==switched
