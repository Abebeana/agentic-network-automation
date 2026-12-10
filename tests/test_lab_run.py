"""The lab run stops at the first step that is not complete."""
from nssa.lab_run import execute
from nssa.outcome import Complete, Failed


def test_ssh_failure_stops_before_deploy_and_names_the_device():
    called=[]
    def design():
        called.append('design')
        return Complete('design', {'fingerprint': 'abc', 'devices': ['Border']})
    def artifacts():
        called.append('artifacts')
        return Complete('artifacts', {'fingerprint': 'abc', 'devices': ['Border']})
    def prepare():
        called.append('prepare')
        return Complete('prepare', {'project_id': 'project', 'devices': ['Border']})
    def ssh():
        called.append('ssh')
        return Failed('ssh', '192.168.122.201:22 is not reachable: timed out', device='Border')
    def deploy():
        called.append('deploy')
        return Complete('deploy', {'run_id': 'should-not-run'})
    result=execute(lambda event: None, [('design', design), ('artifacts', artifacts), ('prepare', prepare), ('ssh', ssh), ('deploy', deploy)])
    assert called==['design', 'artifacts', 'prepare', 'ssh']
    assert result['verified'] is False and result['device']=='Border' and result['step']=='ssh'
    assert 'not reachable' in result['message']
    assert result['step_timings']['ssh']>=0 and result['workflow_seconds']>=0


def test_run_is_complete_only_with_verification_evidence():
    def step(name, evidence):
        return lambda: Complete(name, evidence)
    events=[]
    result=execute(events.append, [
        ('design', step('design', {'fingerprint': 'abc'})),
        ('verify', step('verify', {'run_id': 'run-1', 'passed': 2, 'failed': 0, 'total': 2, 'deployment_to_reachability_seconds': 4})),
    ])
    assert result['verified'] is True and result['run_id']=='run-1' and '2/2' in result['message']
    assert set(result['step_timings'])=={'design','verify'} and result['workflow_seconds']>=0
    assert all(event.get('seconds',0)>=0 for event in events)


def test_a_step_that_does_not_identify_itself_fails_the_run():
    result=execute(lambda event: None, [('design', lambda: Complete('other', {'fingerprint': 'abc'}))])
    assert result['verified'] is False and result['step']=='design'
