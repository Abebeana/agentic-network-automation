"""Decide and validate the requirements a lab run will build."""
from nssa import intent, planner, workspace
from nssa.outcome import Complete, Failed
from nssa.settings import redact


def _evidence(requirements, action, message):
    return Complete('design', {
        'requirements': requirements,
        'fingerprint': intent.fingerprint(requirements),
        'devices': list(requirements['devices']),
        'links': len(requirements['links']),
        'checks': len(requirements['verification']),
        'action': action,
        'message': message,
    })


def from_saved(current):
    try:
        intent.validate(current)
    except ValueError as exc:
        return Failed('design', str(exc))
    if intent.fingerprint(workspace.active()) != intent.fingerprint(current):
        return Failed('design', 'The saved design changed. Start again with the current requirements.')
    return _evidence(current, 'saved', 'Saved requirements validated.')


def from_request(current, messages, key, model_id, provider_id):
    try:
        decision = planner.decide(current, messages, key, model_id, provider_id)
    except ValueError as exc:
        return Failed('design', redact(str(exc)))
    action = decision.get('action')
    if action == 'clarify':
        return Failed('design', decision.get('message') or 'The design needs a decision before the lab can be built.')
    if action == 'use_saved':
        try:
            intent.validate(current)
        except ValueError as exc:
            return Failed('design', str(exc))
        if intent.fingerprint(workspace.active()) != intent.fingerprint(current):
            return Failed('design', 'The saved design changed before it could be used.')
        return _evidence(current, 'use_saved', decision['message'])
    if action != 'replace' or not isinstance(decision.get('requirements'), dict):
        return Failed('design', 'The design response did not provide a validated replacement.')
    try:
        workspace.save(decision['requirements'], expected_sha=intent.fingerprint(current))
    except ValueError as exc:
        return Failed('design', str(exc))
    return _evidence(workspace.active(), 'replace', decision['message'])
