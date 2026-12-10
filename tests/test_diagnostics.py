from copy import deepcopy
import json

import pytest

from nssa import diagnostics, intent, runner
from nssa.settings import ROOT


@pytest.fixture
def current(tmp_path,monkeypatch):
    d=intent.load(ROOT/'examples/mvp.yaml')
    d['gns3'].update(url='http://localhost:3081/v3',project_id='11111111-1111-4111-8111-111111111111')
    monkeypatch.setattr(runner,'LOGS',tmp_path/'logs');runner.LOGS.mkdir()
    monkeypatch.setattr(diagnostics,'RUNTIME',tmp_path)
    return d


def record(d,run_id,error):
    folder=runner.LOGS/run_id;folder.mkdir()
    row={'run_id':run_id,'kind':'deployment','status':'failed','gns3':d['gns3'],
         'requirements_sha256':'an-older-design','error':error,'checks':[]}
    (folder/'summary.json').write_text(json.dumps(row))
    (folder/'deployment.log').write_text('[ERROR]: Task failed: host key mismatch for 192.168.122.201\nusername automation secret DO_NOT_SEND\n')
    return row


def test_inspects_real_logs_for_current_project_across_design_revisions(current):
    own=record(current,'20261120T194619Z-abcdef','Ansible failed')
    other=deepcopy(current);other['gns3']['project_id']='22222222-2222-4222-8222-222222222222'
    record(other,'20261120T204619Z-fedcba','Other project')
    result=diagnostics.inspect_run(current)
    assert result['summary']['run_id']==own['run_id']
    assert 'host key mismatch' in result['logs']['deployment.log']
    assert 'DO_NOT_SEND' not in json.dumps(result)
    assert 'do not cause this SSH' in result['diagnosis']
    assert [r['run_id'] for r in result['recent_runs']]==[own['run_id']]
    assert diagnostics.context(current)['run_id']==own['run_id']
    with pytest.raises(ValueError,match='No matching run'):diagnostics.inspect_run(current,'20261120T204619Z-fedcba')


def test_inspects_agent_failure_with_related_deployment_evidence(current,tmp_path):
    record(current,'20261120T194619Z-abcdef','Ansible failed')
    folder=tmp_path/'agent-runs';folder.mkdir()
    rows=[{'status':'running','gns3':current['gns3']},
          {'tool':'device_show_run','status':'failed'},
          {'status':'failed','error':'ReadTimeout: MCP transport timed out'}]
    (folder/'20261120T195814-1234abcd.jsonl').write_text('\n'.join(json.dumps(r) for r in rows))
    result=diagnostics.inspect_run(current,'20261120T195814-1234abcd')
    assert 'ReadTimeout' in result['error']
    assert result['latest_deployment']['error']=='Ansible failed'
    assert result['last_actions'][0]['tool']=='device_show_run'


def test_inspection_rejects_arbitrary_file_paths(current):
    with pytest.raises(ValueError,match='recorded run ID'):diagnostics.inspect_run(current,'../../.env')
