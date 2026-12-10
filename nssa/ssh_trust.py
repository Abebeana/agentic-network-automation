"""Refresh only this lab's SSH identities after authenticated management access."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
import os
import tempfile

from paramiko import HostKeys
from paramiko.hostkeys import HostKeyEntry

from nssa.intent import management_ip, network_devices
from nssa.lab import connection
from nssa.settings import RUNTIME


def matches(host,stored):
    if host==stored:return True
    if not stored.startswith('|1|'):return False
    try:return HostKeys.hash_host(host,stored)==stored
    except (ValueError,AssertionError):return False


def write_keys(path,replacements):
    """Replace named host keys and prove the stored entries match those keys."""
    if not replacements:return 0
    target=Path(path) if path is not None else Path.home()/'.ssh/known_hosts'
    before=target.read_bytes() if target.exists() else b''
    known=HostKeys()
    if before:known.load(str(target))
    changed={host:key for host,key in replacements.items() if not known.check(host,key)}
    if changed:
        lines=[]
        for line in before.decode().splitlines(keepends=True):
            if not line.strip() or line.lstrip().startswith('#'):
                lines.append(line);continue
            try:entry=HostKeyEntry.from_line(line.strip())
            except Exception as exc:raise ValueError('The SSH trust store has an entry that cannot be read: '+str(exc)) from exc
            retained=[stored for stored in entry.hostnames if not any(matches(host,stored) for host in changed)]
            if len(retained)==len(entry.hostnames):lines.append(line)
            elif retained:
                entry.hostnames=retained;lines.append(entry.to_line())
        if lines and not lines[-1].endswith('\n'):lines[-1]+='\n'
        for host,key in changed.items():lines.append(HostKeyEntry([host],key).to_line())
        target.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        if before:
            backups=RUNTIME/'known-hosts-backups';backups.mkdir(exist_ok=True,mode=0o700)
            backup=backups/(datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')+'.known_hosts')
            backup.write_bytes(before);backup.chmod(0o600)
        temporary=None
        try:
            with tempfile.NamedTemporaryFile('w',dir=target.parent,prefix='.network-lab-',delete=False) as handle:
                temporary=Path(handle.name);handle.writelines(lines);os.chmod(temporary,0o600)
            if (target.read_bytes() if target.exists() else b'')!=before:
                raise ValueError('The SSH trust store changed during deployment. Retry with its current contents.')
            os.replace(temporary,target);temporary=None
        finally:
            if temporary and temporary.exists():temporary.unlink()
    stored=HostKeys();stored.load(str(target))
    for host,key in replacements.items():
        if not stored.check(host,key):
            raise ValueError(host+': stored host key does not match the authenticated server key.')
    return len(changed)


def record_authenticated_key(host,key,path=None):
    if not host or key is None:raise ValueError('An authenticated host key is required before it can be stored.')
    return write_keys(path,{host:key})


def sync_management_host_keys(d,progress=lambda x:None,path=None):
    devices=network_devices(d)
    if not devices:return 0
    def identity(item):
        name,device=item
        with connection(device) as cli:
            cli.enable()
            transport=cli.remote_conn_pre.get_transport()
            if not transport or not transport.is_authenticated():
                raise ValueError(name+': authenticate SSH management before updating its host key.')
            key=transport.get_remote_server_key()
        address=management_ip(device);port=device['management'].get('port',22)
        return name,address if port==22 else f'[{address}]:{port}',key
    # Authenticate every device before changing any trust-store entry.
    with ThreadPoolExecutor(max_workers=5) as pool:identities=list(pool.map(identity,devices.items()))
    changed=write_keys(path,{host:key for _,host,key in identities})
    if changed:
        for name,_,_ in identities:progress(name+': refreshed the authenticated lab SSH identity')
    return changed
