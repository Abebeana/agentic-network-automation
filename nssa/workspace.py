"""Persist requirements by GNS3 server and project UUID, with an active CLI copy."""
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import re
import uuid

from nssa import intent
from nssa.gns3 import GNS3
from nssa.runner import exclusive
from nssa.settings import ROOT, RUNTIME, gns3_url


def project_path(url, project_id):
    scope = url.rstrip('/') + '\n' + project_id
    return RUNTIME / 'projects' / hashlib.sha256(scope.encode()).hexdigest() / 'requirements.yaml'


def blank(name, url):
    d = {'schema_version': 2, 'project': {'name': name, 'scenario': '', 'objective': ''},
         'gns3': {'url': url.rstrip('/'), 'project_id': None, 'project_name': name},
         'devices': {}, 'links': [], 'vlans': [], 'routing': [], 'access_lists': [],
         'verification': [], 'performance': {}}
    return intent.validate(d, allow_draft=True)


def active():
    return intent.parse((ROOT / 'requirements.yaml').read_text(), allow_draft=True)


def saved(url, project_id):
    path = project_path(url, project_id)
    if not path.exists():return None
    d = intent.parse(path.read_text(), allow_draft=True)
    if identity(d) != (url.rstrip('/'), project_id):
        raise ValueError('Saved requirements do not match this GNS3 project.')
    return d


def identity(d):
    g = d.get('gns3', {})
    return g.get('url', gns3_url()).rstrip('/'), g.get('project_id')


def _write(path, d):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    text = intent.dump(d)
    if path != ROOT / 'requirements.yaml' and path.exists() and path.read_text() != text:
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')
        backup = path.parent / ('requirements-' + stamp + '.yaml')
        backup.write_bytes(path.read_bytes());backup.chmod(0o600)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(text);temporary.chmod(0o600);temporary.replace(path)


def _archive(d):
    url, pid = identity(d)
    path = project_path(url, pid) if pid else RUNTIME / 'projects' / 'unbound' / 'requirements.yaml'
    _write(path, d)


def save(d, *, expected_sha=None):
    intent.validate(d, allow_draft=True)
    with exclusive():
        if expected_sha is not None and intent.fingerprint(active()) != expected_sha:
            raise ValueError('Requirements changed. Start a new chat to use the latest design.')
        # Preserve the previous project before replacing the active file.
        if (ROOT / 'requirements.yaml').exists():_archive(active())
        _archive(d)
        _write(ROOT / 'requirements.yaml', d)


def bind(d, url, metadata):
    updated = deepcopy(d)
    if identity(d) != (url.rstrip('/'), metadata['project_id']):
        for device in updated['devices'].values():device.get('gns3', {}).pop('node_id', None)
    updated['gns3'] = {'url': url.rstrip('/'), 'project_id': metadata['project_id'], 'project_name': metadata['name']}
    return intent.validate(updated, allow_draft=True)


def create(d, name, url):
    candidate = deepcopy(d)
    candidate['project']['name'] = name
    candidate['gns3'] = {'url': url.rstrip('/'), 'project_id': None, 'project_name': name}
    for device in candidate['devices'].values():device.get('gns3', {}).pop('node_id', None)
    intent.validate(candidate, allow_draft=True)
    with exclusive():
        # Checkpoint before contacting GNS3; the supplied ID allows recovery if the response is lost.
        if (ROOT / 'requirements.yaml').exists():_archive(active())
        pid = str(uuid.uuid4())
        candidate['gns3']['project_id'] = pid
        _archive(candidate)
        meta = GNS3(url).request('POST', '/projects', {'name': name, 'project_id': pid})
        updated = bind(candidate, url, meta)
        _archive(updated);_write(ROOT / 'requirements.yaml', updated)
    return updated


def activate(url, metadata, *, use_lock=True):
    """Bind the app to a project already opened/created through native MCP."""
    with exclusive() if use_lock else nullcontext():
        current = active()
        _archive(current)
        pid = metadata['project_id']
        d = saved(url, pid)
        if d is None:
            name = re.sub(r'[^A-Za-z0-9_-]', '-', metadata['name'])
            if not name or not name[0].isalpha():name = 'Network-' + name
            d = current if identity(current) == (url.rstrip('/'), pid) else blank(name[:63], url)
        updated = bind(d, url, metadata)
        _archive(updated);_write(ROOT / 'requirements.yaml', updated)
        return updated


def open_project(url, project_id, uploaded=None):
    with exclusive():
        current = active()
        _archive(current)
        g = GNS3(url, project_id)
        meta = g.request('GET', g.endpoint())
        if meta.get('status') == 'closed':g.request('POST', g.endpoint('/open'), {})
        # Never carry the outgoing project's intent into an unrelated topology.
        d = uploaded if uploaded is not None else saved(url, project_id)
        if d is None:
            name = re.sub(r'[^A-Za-z0-9_-]', '-', meta['name'])
            if not name or not name[0].isalpha():name = 'Network-' + name
            d = current if identity(current) == (url.rstrip('/'), project_id) else blank(name[:63], url)
        updated = bind(d, url, meta)
        _archive(updated);_write(ROOT / 'requirements.yaml', updated)
    return updated


def apply_design(d, target):
    """Examples and uploads replace intent while retaining the explicit active binding."""
    url, pid = identity(target)
    if pid:
        return bind(d, url, {'project_id': pid, 'name': target['gns3'].get('project_name', target['project']['name'])})
    updated = deepcopy(d)
    updated['gns3'] = {'url': url, 'project_id': None, 'project_name': updated['project']['name']}
    for device in updated['devices'].values():device.get('gns3', {}).pop('node_id', None)
    return updated
