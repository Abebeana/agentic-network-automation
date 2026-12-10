"""GNS3 3.x API and private server credentials must stay correctly scoped."""
import json
import httpx
import pytest
from nssa.gns3 import GNS3
from nssa import settings, workspace


def test_v3_uses_scoped_key(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'RUNTIME', tmp_path)
    url = 'http://localhost:3081/v3'
    (tmp_path / 'gns3-credentials.json').write_text(json.dumps({url: {'api_key': 'test-secret'}}))
    calls = []

    def request(method, target, **kwargs):
        calls.append((target, kwargs['headers']))
        return httpx.Response(200, json={'version': '3.1.0a7'}, request=httpx.Request(method, target))

    monkeypatch.setattr('nssa.gns3.httpx.request', request)
    GNS3(url).version()
    GNS3('http://other:3081/v3').version()
    assert calls == [
        (url + '/version', {'Authorization': 'Bearer test-secret'}),
        ('http://other:3081/v3/version', {}),
    ]


def test_v2_and_unversioned_urls_are_rejected():
    for url in ['http://localhost:3080', 'http://localhost:3080/v2']:
        with pytest.raises(ValueError, match='GNS3 3.x'):
            GNS3(url)
        with pytest.raises(ValueError, match='GNS3 3.x'):
            workspace.blank('Current-Schema', url)


def test_non_v3_server_version_is_rejected(monkeypatch):
    def request(method, target, **kwargs):
        return httpx.Response(200, json={'version': '2.2.0'}, request=httpx.Request(method, target))

    monkeypatch.setattr('nssa.gns3.httpx.request', request)
    with pytest.raises(ValueError, match='GNS3 3.x'):
        GNS3('http://localhost:3081/v3').version()
