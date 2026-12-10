"""Create, cable, and start the declared lab. This step does not establish SSH."""
from nssa.outcome import Complete, DeviceError, Failed


def complete(requirements, progress):
    from nssa.automation import prepare
    try:
        result = prepare(requirements, progress)
    except DeviceError as exc:
        return Failed('prepare', exc.error, device=exc.device)
    except ValueError as exc:
        return Failed('prepare', str(exc))
    devices = result.get('devices') if isinstance(result, dict) else None
    project_id = result.get('project_id') if isinstance(result, dict) else None
    if result.get('status') != 'prepared' or not devices or not project_id:
        return Failed('prepare', 'Preparation did not return the started topology.')
    return Complete('prepare', {'project_id': project_id, 'devices': list(devices)})
