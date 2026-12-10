from copy import deepcopy
import pytest
import httpx
from nssa import intent
from nssa.compiler import write_artifacts
from nssa.runner import artifact_state,binding_refresh_available,refresh_template_bindings
from nssa.settings import ROOT


def test_template_only_refresh_preserves_validated_ai_output_without_egress(tmp_path,monkeypatch):
    d=intent.load(ROOT/'examples/mvp.yaml')
    write_artifacts(d,tmp_path,provenance={'source':'DeepSeek','completion_id':'original-ai-turn','requirements_sha256':intent.fingerprint(d)})
    before=(tmp_path/'rendered/Border.cfg').read_bytes()
    updated=deepcopy(d)
    updated['devices']['Border']['gns3']['template_id']='11111111-1111-4111-8111-111111111111'
    def no_request(*a,**k):raise AssertionError('Local refresh must not use the network')
    monkeypatch.setattr(httpx,'request',no_request);monkeypatch.setattr(httpx.Client,'post',no_request)
    assert binding_refresh_available(updated,tmp_path)
    result=refresh_template_bindings(updated,tmp_path)
    artifact_state(updated,tmp_path)
    assert (tmp_path/'rendered/Border.cfg').read_bytes()==before
    assert result['provenance']['completion_id']=='original-ai-turn'
    assert result['provenance']['origin_requirements_sha256']==intent.fingerprint(d)
    assert result['provenance']['local_binding_refreshes']==1


@pytest.mark.parametrize('change',['project','address','policy','name','management'])
def test_refresh_rejects_every_non_template_change(tmp_path,change):
    d=intent.load(ROOT/'examples/mvp.yaml');write_artifacts(d,tmp_path)
    updated=deepcopy(d)
    if change=='project':updated['gns3']['project_id']='11111111-1111-4111-8111-111111111111'
    if change=='address':updated['devices']['Border']['interfaces'][1]['address']='10.99.10.1/24'
    if change=='policy':updated['access_lists'][0]['rules'][0]['destination_port']=80
    if change=='name':updated['devices']['Border']['gns3']['name']='Other-Router'
    if change=='management':updated['devices']['Border']['management']['address']='192.168.122.222/24'
    assert not binding_refresh_available(updated,tmp_path)
    with pytest.raises(ValueError,match='requirements changed'):refresh_template_bindings(updated,tmp_path)


def test_refresh_still_rejects_tampered_artifacts(tmp_path):
    d=intent.load(ROOT/'examples/mvp.yaml');write_artifacts(d,tmp_path)
    updated=deepcopy(d);updated['devices']['Border']['gns3']['template_id']='11111111-1111-4111-8111-111111111111'
    with (tmp_path/'rendered/Border.cfg').open('a') as f:f.write('\nmalicious change')
    with pytest.raises(ValueError):refresh_template_bindings(updated,tmp_path)


def test_invalid_previous_artifacts_require_regeneration(tmp_path):
    d=intent.load(ROOT/'examples/mvp.yaml');write_artifacts(d,tmp_path)
    (tmp_path/'requirements.yaml').write_text('invalid: [')
    assert not binding_refresh_available(d,tmp_path)
