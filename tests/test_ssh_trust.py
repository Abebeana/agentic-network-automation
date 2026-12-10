from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import paramiko
import pytest

from nssa import intent, ssh_trust
from nssa.settings import ROOT


@pytest.fixture(scope='module')
def keys():return [paramiko.RSAKey.generate(1024) for _ in range(3)]


@pytest.mark.parametrize('port',[22,2222])
def test_recreated_lab_keys_are_updated_without_changing_other_hosts(tmp_path,monkeypatch,keys,port):
    old,new,other=keys;d=intent.load(ROOT/'examples/mvp.yaml')
    d['devices']['Office']['management']['port']=port
    office='192.168.122.211' if port==22 else '[192.168.122.211]:2222'
    hashed=paramiko.HostKeys.hash_host('192.168.122.201')
    original=('# Keep this comment\n'+f'{hashed},unrelated.example {old.get_name()} {old.get_base64()}\n'
              +f'{office} {old.get_name()} {old.get_base64()}\n'
              +f'203.0.113.20 {other.get_name()} {other.get_base64()}\n')
    path=tmp_path/'.ssh/known_hosts';path.parent.mkdir();path.write_text(original)
    monkeypatch.setattr(ssh_trust,'RUNTIME',tmp_path)
    @contextmanager
    def connection(device):
        transport=SimpleNamespace(is_authenticated=lambda:True,get_remote_server_key=lambda:new)
        yield SimpleNamespace(enable=lambda:None,remote_conn_pre=SimpleNamespace(get_transport=lambda:transport))
    monkeypatch.setattr(ssh_trust,'connection',connection)
    assert ssh_trust.sync_management_host_keys(d,path=path)==2
    known=paramiko.HostKeys(str(path))
    assert known.check('192.168.122.201',new) and known.check(office,new)
    assert known.check('unrelated.example',old) and known.check('203.0.113.20',other)
    assert path.read_text().startswith('# Keep this comment\n')
    assert path.stat().st_mode & 0o777==0o600
    backup=next((tmp_path/'known-hosts-backups').iterdir())
    assert backup.read_text()==original
    after=path.read_bytes()
    assert ssh_trust.sync_management_host_keys(d,path=path)==0
    assert path.read_bytes()==after


def test_failed_authentication_does_not_change_any_host_key(tmp_path,monkeypatch,keys):
    d=intent.load(ROOT/'examples/mvp.yaml');path=tmp_path/'known_hosts';path.write_text('# unchanged\n')
    @contextmanager
    def connection(device):
        transport=SimpleNamespace(is_authenticated=lambda:False)
        yield SimpleNamespace(enable=lambda:None,remote_conn_pre=SimpleNamespace(get_transport=lambda:transport))
    monkeypatch.setattr(ssh_trust,'connection',connection)
    with pytest.raises(ValueError,match='authenticate SSH management'):
        ssh_trust.sync_management_host_keys(d,path=path)
    assert path.read_text()=='# unchanged\n'
