import json
from pathlib import Path

import httpx
import pytest

from nssa.ai_json import ResponseFormatError, response_object
from nssa import ai, intent, planner, workspace
from nssa.compiler import desired_state, write_artifacts
from nssa.settings import ROOT


@pytest.mark.parametrize('suffix',['','\n','\nDraft ready.','\nThe network uses four VLANs.'])
def test_single_object_with_plain_trailing_text(suffix):
    obj={'message':'Ready','nested':{'label':'Braces inside strings: } { [ ]'}}
    assert response_object(json.dumps(obj)+suffix)==obj


@pytest.mark.parametrize('wrapper',['```json\n{}\n```','```\n{}\n```\nDraft ready.','\ufeff \n```JSON\n{}\n```'])
def test_one_markdown_wrapped_object(wrapper):
    obj={'message':'Ready','requirements':None}
    assert response_object(wrapper.replace('{}',json.dumps(obj)))==obj


@pytest.mark.parametrize('raw',[
    '{} {}', '{}\n{"other":2}', '{}\nHere is another: {"other":2}',
    '{}\n[1,2]', '{}\ntrue', '{}\n42', '{}\n"another document"',
    '{}}, "extra": 1}', '{}\n{not complete', '{}\n]',
    '```json\n{}\n{}\n```', '```json\n{}',
    '{"outer":{"message":"Ready"}', '{"message":"Ready",',
    'Here is the object: {}', '[]', 'null',
    '{"message":"first","message":"second"}', '{"value":NaN}',
])
def test_ambiguous_truncated_or_invalid_output_is_not_salvaged(raw):
    with pytest.raises(ResponseFormatError):response_object(raw)


def test_school_draft_extra_data_is_decoded_and_validated_without_retry(monkeypatch,tmp_path):
    network=json.loads((ROOT/'tests/fixtures/school-network.json').read_text())
    content=json.dumps({'message':'School network ready.','requirements':network})+'\nThis design provides separate student, teacher, admin and HR VLANs.'
    # The exact category reported by the user previously exhausted every repair.
    with pytest.raises(json.JSONDecodeError,match='Extra data'):json.loads(content)
    calls=[]
    def post(*args,**kwargs):
        calls.append(kwargs)
        return httpx.Response(200,json={'choices':[{'message':{'content':content}}]})
    monkeypatch.setattr(httpx.Client,'post',post)
    d=planner.propose(workspace.blank('School','http://localhost:3081/v3'),[{'role':'user','content':'Five routers, two switches, students teachers admin HR VLANs.'}],key='test-key')['requirements']
    intent.validate(d)
    write_artifacts(d,tmp_path)
    assert len(calls)==1
    assert len(list((tmp_path/'rendered').glob('*.cfg')))==7


def test_extra_wrapping_never_bypasses_network_validation(monkeypatch,tmp_path):
    network=json.loads((ROOT/'tests/fixtures/school-network.json').read_text());network['links']=[]
    content=json.dumps({'message':'Ready','requirements':network})+'\nDraft ready.'
    monkeypatch.setattr(planner,'RUNTIME',tmp_path)
    monkeypatch.setattr(httpx.Client,'post',lambda *a,**k:httpx.Response(200,json={'choices':[{'message':{'content':content}}]}))
    with pytest.raises(planner.DraftValidationError) as exc:
        planner.propose(workspace.blank('School','http://localhost:3081/v3'),[{'role':'user','content':'Create this school network.'}],key='test-key')
    assert any('physical data interface needs a link' in issue for issue in exc.value.issues)


def test_ambiguous_documents_trigger_clean_response_repair(monkeypatch):
    content=json.dumps({'message':'How many sites?','requirements':None})
    calls=[]
    def post(*args,**kwargs):
        calls.append(kwargs['json'])
        return httpx.Response(200,json={'choices':[{'message':{'content':content+' {}' if len(calls)==1 else content}}]})
    monkeypatch.setattr(httpx.Client,'post',post)
    result=planner.propose(workspace.blank('School','http://localhost:3081/v3'),[{'role':'user','content':'A school network.'}],key='test-key')
    assert len(calls)==2
    assert 'exactly one complete JSON object' in calls[1]['messages'][-1]['content']
    assert result['requirements'] is None


def test_extra_closing_brace_repair_identifies_the_trailing_character(monkeypatch):
    content=json.dumps({'message':'How many sites?','requirements':None});calls=[]
    def post(*args,**kwargs):
        calls.append(kwargs['json'])
        raw=content+('}' if len(calls)==1 else '')
        return httpx.Response(200,json={'choices':[{'message':{'content':raw}}]})
    monkeypatch.setattr(httpx.Client,'post',post)
    result=planner.propose(workspace.blank('School','http://localhost:3081/v3'),[{'role':'user','content':'A school network.'}],key='test-key')
    assert len(calls)==2 and result['requirements'] is None
    assert "trailing data: '}'" in calls[1]['messages'][-1]['content']


def test_ansible_generation_uses_the_same_parser(monkeypatch):
    d=intent.load(ROOT/'examples/mvp.yaml')
    state=desired_state(d)
    content='```json\n'+json.dumps({'host_vars':state,'explanation':'Ready','checks':['ping']})+'\n```\nConfiguration is ready.'
    monkeypatch.setattr(httpx.Client,'post',lambda *a,**k:httpx.Response(200,json={'choices':[{'message':{'content':content}}]}))
    result,_=ai.generate(d,key='test-key')
    assert result['host_vars']==state
