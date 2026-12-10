"""The bundled Linux endpoint restores its declared interface configuration at container start."""
import importlib.util
from pathlib import Path


def load_host():
    # host.py starts its services only under __main__, so it is importable in tests.
    path = Path(__file__).parent.parent / 'lab' / 'host' / 'host.py'
    spec = importlib.util.spec_from_file_location('nssa_host', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_self_configuration_restores_addresses_and_gateway(monkeypatch):
    host = load_host()
    monkeypatch.setenv('NSSA_ENDPOINT_CONFIG', '{"interfaces":[{"name":"eth0","address":"10.20.10.10/24","gateway":"10.20.10.1"}]}')
    monkeypatch.setattr('os.path.exists', lambda path: True)
    commands = []
    monkeypatch.setattr('subprocess.run', lambda args, **kwargs: commands.append(args))
    host.configure()
    assert commands == [
        ['ip', '-4', 'address', 'flush', 'dev', 'eth0'],
        ['ip', 'address', 'add', '10.20.10.10/24', 'dev', 'eth0'],
        ['ip', 'link', 'set', 'eth0', 'up'],
        ['ip', 'route', 'replace', 'default', 'via', '10.20.10.1', 'dev', 'eth0'],
        ['arping', '-c', '2', '-U', '-I', 'eth0', '10.20.10.10'],
    ]


def test_self_configuration_is_optional_and_skips_missing_gateway(monkeypatch):
    host = load_host()
    monkeypatch.delenv('NSSA_ENDPOINT_CONFIG', raising=False)
    commands = []
    monkeypatch.setattr('subprocess.run', lambda args, **kwargs: commands.append(args))
    host.configure()
    assert commands == []
    monkeypatch.setenv('NSSA_ENDPOINT_CONFIG', '{"interfaces":[{"name":"eth1","address":"10.20.20.10/24"}]}')
    monkeypatch.setattr('os.path.exists', lambda path: True)
    host.configure()
    assert not any('route' in args for args in commands)
    assert ['arping', '-c', '2', '-U', '-I', 'eth1', '10.20.20.10'] in commands


def test_self_configuration_failure_is_logged_not_fatal(monkeypatch, capsys):
    host = load_host()
    monkeypatch.setenv('NSSA_ENDPOINT_CONFIG', '{"interfaces":[{"name":"eth9","address":"10.0.0.1/24"}]}')
    ticks = iter(range(0, 1000, 10))
    monkeypatch.setattr('time.monotonic', lambda: next(ticks))
    monkeypatch.setattr('time.sleep', lambda seconds: None)
    monkeypatch.setattr('os.path.exists', lambda path: False)
    host.configure_quietly()
    assert 'eth9 did not appear' in capsys.readouterr().out
