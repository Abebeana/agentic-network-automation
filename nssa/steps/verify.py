"""Run the declared checks and accept only recorded passes."""
from nssa.outcome import Complete, Failed


def complete(requirements, progress, started):
    from nssa.runner import verify
    summary = verify(requirements, progress, clicked_at=started)
    checks = summary.get('checks')
    counts = summary.get('verification_counts') or {}
    if not isinstance(checks, list) or not isinstance(counts, dict):
        return Failed('verify', summary.get('error') or 'Verification did not record check evidence.')
    recorded = len(checks)
    passed = sum(item.get('status') == 'PASS' for item in checks)
    failed = recorded - passed
    if counts.get('total') != recorded or counts.get('passed') != passed or counts.get('failed') != failed:
        return Failed('verify', 'Verification counts do not match the recorded checks.')
    if summary.get('status') != 'passed' or not checks or failed:
        detail = summary.get('error') or 'Verification did not pass every check.'
        return Failed('verify', detail)
    timing = summary.get('deployment_to_reachability_seconds')
    if not isinstance(timing, (int, float)):
        return Failed('verify', 'Deployment-to-reachability was not measured.')
    return Complete('verify', {
        'run_id': summary['run_id'],
        'total': recorded,
        'passed': passed,
        'failed': failed,
        'checks': [{'id': item['id'], 'status': item['status']} for item in checks],
        'deployment_to_reachability_seconds': timing,
    })
