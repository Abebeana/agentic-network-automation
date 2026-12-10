"""Management SSH must be proven per device without corrupting shared trust state."""
from contextlib import contextmanager
from types import SimpleNamespace
import threading

import paramiko
import pytest

from nssa import intent
from nssa.outcome import Failed
from nssa.settings import ROOT
from nssa.steps import ssh


@pytest.fixture
def lab():
    d=intent.load(ROOT/'examples/mvp.yaml')
    return d


def test_authentication_failure_does_not_continue_or_rewrite_host_keys(tmp_path,monkeypatch,lab):
    seen=[];path=tmp_path/'known_hosts';path.write_text('# unchanged\n')
    @contextmanager
    def connect(device,**extra):
        seen.append((intent.management_ip(device),extra))
        raise paramiko.AuthenticationException('Authentication failed.')
        yield
    result=ssh.establish(lab,known_hosts=path,connect=connect,reach=lambda device: None,
                         console=lambda *args: pytest.fail('console is not a fallback for an authentication failure'))
    assert isinstance(result,Failed) and result.device=='Border' and 'Authentication failed' in result.error
    assert {item[0] for item in seen}=={'192.168.122.201','192.168.122.211'}
    assert path.read_text()=='# unchanged\n'


def test_unreachable_devices_each_get_one_console_install(tmp_path,lab):
    calls={'console':0}
    def console(*args):
        calls['console']+=1
        return ['hostname Border']
    result=ssh.establish(lab,known_hosts=tmp_path/'known_hosts',console=console,
                         reach=lambda device: '192.168.122.201:22 is not reachable: timed out',
                         connect=lambda *args,**kwargs: pytest.fail('SSH must not be retried after the console install stays unreachable'))
    assert isinstance(result,Failed) and result.device=='Border'
    assert calls['console']==2 and 'not reachable' in result.error


def test_failed_confirmation_is_returned_after_independent_peer_checks(tmp_path,monkeypatch,lab):
    key=paramiko.RSAKey.generate(1024);seen=[]
    @contextmanager
    def connect(device,**extra):
        seen.append((intent.management_ip(device),extra.get('ssh_strict')))
        if intent.management_ip(device)!='192.168.122.201':
            raise TimeoutError('Office SSH check failed.')
        transport=SimpleNamespace(is_authenticated=lambda: True,get_remote_server_key=lambda: key)
        cli=SimpleNamespace(enable=lambda: None,remote_conn_pre=SimpleNamespace(get_transport=lambda: transport),
                            find_prompt=lambda pattern=None: 'Border#',
                            send_command=lambda command, **kwargs: 'running-config was empty.',send_config_set=lambda *a,**k: None,save_config=lambda: None)
        yield cli
    monkeypatch.setattr(ssh,'management_commands',lambda *args: ([],['ip address 10.0.0.1 255.255.255.0']))
    result=ssh.establish(lab,known_hosts=tmp_path/'known_hosts',connect=connect,reach=lambda device: None,
                         console=lambda *args: pytest.fail('console is not used when SSH is reachable'))
    assert isinstance(result,Failed) and result.device=='Border'
    assert set(seen)=={('192.168.122.201',None),('192.168.122.201',True),('192.168.122.211',None)}
    assert (tmp_path/'known_hosts').exists()
    assert paramiko.HostKeys(str(tmp_path/'known_hosts')).check('192.168.122.201',key)


def test_strict_session_confirms_management_lines_without_a_second_push(tmp_path,monkeypatch,lab):
    key=paramiko.RSAKey.generate(1024);office=paramiko.RSAKey.generate(1024);pushes=[]
    keys={'192.168.122.201':key,'192.168.122.211':office}
    def commands(name,device,user,password,secret):
        lines=[f'hostname {name}','ip ssh version 2','line vty 0 4','login local','transport input ssh']
        return ['interface '+device['management']['interface']],lines
    monkeypatch.setattr(ssh,'management_commands',commands)
    @contextmanager
    def matching(device,**extra):
        address=intent.management_ip(device)
        name='Border' if address.endswith('201') else 'Office'
        lines=[f'hostname {name}','ip ssh version 2','line vty 0 4','login local','transport input ssh']
        def send(command, **kwargs):
            assert kwargs.get('expect_string')==__import__('re').escape(name+'#') and kwargs.get('auto_find_prompt') is False
            if command=='show crypto key mypubkey rsa':return 'Key label: '+name
            if command.startswith('show interfaces ') and command.endswith(' switchport'):
                return 'Administrative Mode: static access\nOperational Mode: static access\nAccess Mode VLAN: 999 (AUTOMATION_MANAGEMENT)\n'
            if command.startswith('show spanning-tree interface ') and command.endswith(' portfast'):
                return 'VLAN0999            enabled\n'
            if extra.get('ssh_strict') is True:return '\n'.join(lines)+'\nend\n'
            return 'hostname '+name+'\n'
        transport=SimpleNamespace(is_authenticated=lambda: True,get_remote_server_key=lambda: keys[address])
        yield SimpleNamespace(enable=lambda: None,remote_conn_pre=SimpleNamespace(get_transport=lambda: transport),
                              find_prompt=lambda pattern=None: name+'#',
                              send_command=send,send_config_set=lambda *a,**k: pushes.append(address),save_config=lambda: None)
    result=ssh.establish(lab,known_hosts=tmp_path/'known_hosts',connect=matching,reach=lambda device: None)
    assert result.status=='complete' and result.evidence['devices']['Border']['confirmed'] is True
    assert result.evidence['devices']['Office']['confirmed'] is True
    assert pushes==[]
    known=paramiko.HostKeys(str(tmp_path/'known_hosts'))
    assert known.check('192.168.122.201',key) and known.check('192.168.122.211',office)


def test_switch_management_is_proven_from_switchport_and_portfast():
    device={'management':{'address':'192.168.122.206/24','interface':'GigabitEthernet3/3','vlan':999}}
    _,expected=ssh.management_commands('ASW1',device,'automation','secret1','secret1')
    assert 'vlan 999' not in expected and 'spanning-tree portfast' not in expected
    outputs={
        'show running-config':'\n'.join(expected)+'\nend\n',
        'show interfaces GigabitEthernet3/3 switchport':'Administrative Mode: static access\nOperational Mode: static access\nAccess Mode VLAN: 999 (AUTOMATION_MANAGEMENT)\n',
        'show spanning-tree interface GigabitEthernet3/3 portfast':'VLAN0999            enabled\n',
    }
    cli=SimpleNamespace(find_prompt=lambda pattern=None:'ASW1#',send_command=lambda command,**kwargs: outputs[command])
    assert ssh.session_problem(cli,device,expected) is None
    outputs['show interfaces GigabitEthernet3/3 switchport']='Administrative Mode: static access\nOperational Mode: static access\nAccess Mode VLAN: 1 (default)\n'
    assert ssh.session_problem(cli,device,expected)=='switchport is missing Access Mode VLAN: 999 (AUTOMATION_MANAGEMENT)'


def test_key_generation_notice_does_not_hide_a_present_rsa_key():
    output='% Key pair was generated at: 14:27:44 UTC Nov 21 2026\nKey name: Abebe.nssa.lab\n'
    assert ssh.rsa_problem(output) is None
    assert ssh.rsa_problem('% Please define a domain-name first.')=='the device rejected the key read: % Please define a domain-name first.'
    assert ssh.rsa_problem('No keys')=='RSA host key was not present.'


def test_running_config_read_stops_when_the_prompt_or_the_config_is_incomplete():
    fragment=SimpleNamespace(find_prompt=lambda pattern=None: 'Abebe')
    with pytest.raises(ValueError, match='exec prompt'):
        ssh.read_output(fragment, 'show running-config')
    seen={}
    def send(command, **kwargs):
        seen.update(kwargs)
        return 'hostname Abebe\ninterface GigabitEthernet0/3\n'
    output=ssh.read_output(SimpleNamespace(find_prompt=lambda pattern=None: 'Abebe#', send_command=send), 'show running-config')
    assert seen['expect_string']=='Abebe\\#' and seen['auto_find_prompt'] is False
    assert ssh.config_problem(output, ['hostname Abebe','interface GigabitEthernet0/3'])=='running-config did not include its end marker.'


def test_management_bootstrap_uses_exactly_four_bounded_workers(monkeypatch,lab):
    devices={f'R{index}':{} for index in range(6)}
    monkeypatch.setattr(ssh,'network_devices',lambda requirements:devices)
    lock=threading.Lock();gate=threading.Event();started=set();active=[0];maximum=[0]
    def prove(requirements,name,device,progress,known_hosts,connect,reach,console,trust_lock):
        assert trust_lock is not None
        with lock:
            started.add(name);active[0]+=1;maximum[0]=max(maximum[0],active[0])
            if len(started)>=4:gate.set()
        assert gate.wait(2)
        with lock:active[0]-=1
        return {'confirmed':True}
    monkeypatch.setattr(ssh,'prove',prove)
    result=ssh.establish(lab)
    assert result.status=='complete' and set(result.evidence['devices'])==set(devices)
    assert maximum[0]==4


def test_fragmented_exec_prompt_uses_the_established_device_prompt():
    cli=SimpleNamespace(find_prompt=lambda pattern=None:'#',base_prompt='SW2')
    assert ssh.exec_prompt(cli)=='SW2#'
