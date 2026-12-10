"""Run one lab from design through verification, stopping at the first incomplete step."""
import json
import time

from nssa.outcome import Complete, Failed
from nssa.runner import checkpoint, exclusive
from nssa.settings import LOGS, redact


def _public(evidence):
    return {key: value for key, value in evidence.items() if key != 'requirements'}


def _record(result, completed, total):
    result['workflow_seconds'] = round(total, 2)
    run_id = result.get('run_id') or (completed[-1]['evidence'].get('run_id') if completed else None)
    if run_id:
        folder = LOGS / run_id
        if folder.is_dir():
            (folder / 'workflow.json').write_text(json.dumps({
                'run_id': run_id, 'status': result['status'], 'workflow_seconds': result['workflow_seconds'],
                'step_timings': result['step_timings']}, indent=2))
    return result


def _failed(result, completed, total, failed_seconds=None):
    done = ', '.join(item['step'] for item in completed) or 'none'
    output = {
        'status': 'failed', 'verified': False, 'step': result.step, 'device': result.device,
        'error': result.error, 'message': result.report() + f' Completed steps: {done}.', 'steps': completed,
        'step_timings': {item['step']: item['seconds'] for item in completed},
    }
    if failed_seconds is not None:output['step_timings'][result.step] = failed_seconds
    return _record(output, completed, total)


def _succeeded(completed, total):
    evidence = completed[-1]['evidence']
    timing = evidence['deployment_to_reachability_seconds']
    message = (f"Verification complete. {evidence['passed']}/{evidence['total']} checks passed, "
               f"{evidence['failed']} failed. Run {evidence['run_id']}. "
               f"Deployment-to-reachability: {timing} seconds.")
    output = {'status': 'complete', 'verified': True, 'message': message, 'evidence': evidence,
              'steps': completed, 'run_id': evidence['run_id'],
              'step_timings': {item['step']: item['seconds'] for item in completed}}
    return _record(output, completed, total)


def execute(progress, steps):
    completed = []
    total_started = time.monotonic()
    for name, function in steps:
        progress({'kind': 'step', 'step': name, 'status': 'running'})
        step_started = time.monotonic()
        result = function()
        checkpoint()
        seconds = round(time.monotonic() - step_started, 2)
        if isinstance(result, Failed):
            progress({'kind': 'step', 'step': result.step, 'status': 'failed', 'device': result.device, 'error': result.error, 'seconds': seconds})
            return _failed(result, completed, time.monotonic() - total_started, seconds)
        if not isinstance(result, Complete) or result.step != name:
            failed = Failed(name, 'The step did not return a complete result.')
            progress({'kind': 'step', 'step': name, 'status': 'failed', 'error': failed.error, 'seconds': seconds})
            return _failed(failed, completed, time.monotonic() - total_started, seconds)
        progress({'kind': 'step', 'step': name, 'status': 'complete', 'seconds': seconds})
        completed.append({'step': name, 'seconds': seconds, 'evidence': _public(result.evidence)})
        if name == 'verify' and result.evidence.get('failed'):
            failed = Failed('verify', 'Verification recorded a failed check.')
            return _failed(failed, completed, time.monotonic() - total_started)
    verify = completed[-1]['evidence'] if completed else {}
    if not verify.get('run_id') or verify.get('passed') != verify.get('total'):
        return _failed(Failed('verify', 'The run ended without verification evidence.'), completed, time.monotonic() - total_started)
    return _succeeded(completed, time.monotonic() - total_started)


def _run(progress, design, key, model_id, provider_id, started):
    from nssa.steps import artifacts as artifact_step
    from nssa.steps import deploy as deploy_step
    from nssa.steps import prepare as prepare_step
    from nssa.steps import ssh as ssh_step
    from nssa.steps import verify as verify_step
    held = {}

    def note(line):
        progress({'kind': 'progress', 'message': redact(str(line))})

    def design_step():
        result = design()
        if isinstance(result, Complete):
            held['requirements'] = result.evidence['requirements']
        return result

    def artifacts():
        result = artifact_step.complete(held['requirements'], note, key, model_id, provider_id)
        if isinstance(result, Complete):
            held['requirements'] = result.evidence['requirements']
        return result

    def prepare():
        return prepare_step.complete(held['requirements'], note)

    def ssh():
        result = ssh_step.establish(held['requirements'], note)
        if isinstance(result, Complete):
            held['ssh'] = result.evidence
        return result

    def deploy():
        return deploy_step.complete(held['requirements'], note, started, held.get('ssh'))

    def verify():
        return verify_step.complete(held['requirements'], note, started)

    return execute(progress, [
        ('design', design_step), ('artifacts', artifacts), ('prepare', prepare),
        ('ssh', ssh), ('deploy', deploy), ('verify', verify),
    ])


def finish_saved(requirements, progress=lambda event: None, clicked_at=None, key=None, model_id=None, provider_id=None):
    from nssa.steps.design import from_saved
    started = time.monotonic() if clicked_at is None else clicked_at
    with exclusive(reentrant=True):
        return _run(progress, lambda: from_saved(requirements), key, model_id, provider_id, started)


def finish_request(requirements, messages, key, model_id, provider_id, progress=lambda event: None):
    from nssa.steps.design import from_request
    started = time.monotonic()
    with exclusive(reentrant=True):
        return _run(progress, lambda: from_request(requirements, messages, key, model_id, provider_id), key, model_id, provider_id, started)
