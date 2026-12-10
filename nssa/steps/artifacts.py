"""Produce artifacts that match the requirements, or return the generation error."""
from nssa import ai, intent, workspace
from nssa.compiler import write_artifacts
from nssa.outcome import Complete, DeviceError, Failed
from nssa import runner


def _proof(requirements, manifest, source):
    fingerprint = intent.fingerprint(requirements)
    if manifest.get('requirements_sha256') != fingerprint or manifest.get('devices') != list(intent.network_devices(requirements)):
        return Failed('artifacts', 'Generated artifacts do not match the validated requirements.')
    return Complete('artifacts', {
        'requirements': requirements,
        'fingerprint': fingerprint,
        'devices': list(manifest['devices']),
        'source': source,
    })


def complete(requirements, progress, key, model_id, provider_id):
    from nssa.automation import bind_appliances
    try:
        requirements = bind_appliances(requirements, progress)
    except DeviceError as exc:
        return Failed('artifacts', exc.error, device=exc.device)
    except ValueError as exc:
        return Failed('artifacts', str(exc))
    folder = runner.ROOT / 'ansible'
    try:
        _, manifest = runner.artifact_state(requirements, folder)
        progress('Using artifacts that match the validated requirements')
        return _proof(requirements, manifest, manifest.get('source') or 'existing')
    except ValueError as stale:
        stale_reason = str(stale)
    try:
        templates_only = runner.binding_refresh_available(requirements, folder)
    except ValueError as exc:
        return Failed('artifacts', str(exc))
    if templates_only:
        try:
            runner.refresh_template_bindings(requirements, folder)
            _, manifest = runner.artifact_state(requirements, folder)
        except ValueError as exc:
            return Failed('artifacts', str(exc))
        progress('Refreshed appliance bindings on the existing configuration')
        return _proof(requirements, manifest, 'template-binding-refresh')
    progress('Generating configuration for ' + stale_reason)
    try:
        result, provenance = ai.generate(requirements, key, model_id, provider_id)
        write_artifacts(requirements, folder, result['host_vars'], provenance)
        _, manifest = runner.artifact_state(requirements, folder)
    except ValueError as exc:
        return Failed('artifacts', str(exc))
    return _proof(workspace.active() if intent.fingerprint(workspace.active()) == intent.fingerprint(requirements) else requirements, manifest, (manifest.get('provenance') or {}).get('source') or manifest.get('source') or 'generated')
