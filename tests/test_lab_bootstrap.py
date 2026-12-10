import pytest
from nssa import lab
from netmiko.exceptions import NetmikoTimeoutException
from netmiko.base_connection import BaseConnection


def test_console_waits_through_slow_first_boot(monkeypatch,tmp_path):
    class Console:
        RETURN='\n'
        def write_channel(self,_):pass
        def read_until_pattern(self,**kwargs):return '#'
        def read_channel_timing(self,**kwargs):return 'R1(config)#'
        def check_config_mode(self,pattern=r'[>#]'):
            return BaseConnection.check_config_mode(self,check_string=')#',pattern=pattern)
    now=[0];calls=[];events=[];connected=Console()
    assert not connected.check_config_mode()  # A fragmented pattern read.
    monkeypatch.setattr(lab,'RUNTIME',tmp_path)
    monkeypatch.setattr(lab.time,'monotonic',lambda:now[0])
    monkeypatch.setattr(lab.time,'sleep',lambda seconds:now.__setitem__(0,now[0]+seconds))
    def connect(**kwargs):
        calls.append(kwargs);now[0]+=25
        if len(calls)<=4:raise NetmikoTimeoutException('Still booting')
        return connected
    monkeypatch.setattr(lab,'ConnectHandler',connect)
    assert lab.console_connection('R1',{'node_id':'test','console':5000},'automation','password','secret',events.append) is connected
    assert len(calls)==5
    assert events and 'remaining' in events[0]
    assert connected.check_config_mode()  # The full settled prompt is checked.


def test_console_boot_wait_is_bounded_and_keeps_private_trace(monkeypatch,tmp_path):
    now=[0];calls=[]
    monkeypatch.setattr(lab,'RUNTIME',tmp_path)
    monkeypatch.setattr(lab.time,'monotonic',lambda:now[0])
    monkeypatch.setattr(lab.time,'sleep',lambda seconds:now.__setitem__(0,now[0]+seconds))
    def connect(**kwargs):
        calls.append(kwargs);now[0]+=100
        trace=tmp_path/'console-test.log';trace.write_text('boot diagnostics')
        raise NetmikoTimeoutException('Console prompt unavailable')
    monkeypatch.setattr(lab,'ConnectHandler',connect)
    with pytest.raises(ValueError,match='Console prompt unavailable'):
        lab.console_connection('R1',{'node_id':'test','console':5000},'automation','password','secret',lambda _:None)
    assert len(calls)==3
    assert (tmp_path/'console-test.log').stat().st_mode & 0o777==0o600
