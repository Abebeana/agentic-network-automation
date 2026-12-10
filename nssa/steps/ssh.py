"""Prove management SSH for every IOS device with bounded per-device concurrency."""
from concurrent.futures import ThreadPoolExecutor
import re
import socket
import threading

from nssa.intent import management_ip, network_devices
from nssa.outcome import Failed
from nssa.settings import redact


MAX_WORKERS = 4

def acceptable_account(user, password, secret):
    def body(value, extra, limit):
        return isinstance(value, str) and 1 <= len(value) <= limit and all(character.isalnum() or character in extra for character in value)
    return bool(user) and user[0].isalpha() and body(user, '_-', 31) and body(password, '_@!.-', 25) and body(secret, '_@!.-', 25)


def management_commands(name, device, user, password, secret):
    import ipaddress as ip
    management = device['management']
    address = ip.IPv4Interface(management['address'])
    commands = ['no ip domain-lookup', 'ip domain-name nssa.lab', f'username {user} privilege 15 secret {password}', f'enable secret {secret}']
    expected = [f'hostname {name}']
    if management.get('vlan'):
        vlan = management['vlan']
        commands += ['vlan ' + str(vlan), 'name AUTOMATION_MANAGEMENT', 'exit', f"interface {management['interface']}", 'switchport mode access', f'switchport access vlan {vlan}', 'spanning-tree portfast', 'no shutdown', 'exit', f'interface Vlan{vlan}']
        expected += [f"interface {management['interface']}", 'switchport mode access', f'switchport access vlan {vlan}', f'interface Vlan{vlan}']
    else:
        commands += [f"interface {management['interface']}"]
        expected += [f"interface {management['interface']}"]
    commands += [f'ip address {address.ip} {address.netmask}', 'no shutdown', 'exit', 'ip ssh version 2', 'line vty 0 4', 'login local', 'transport input ssh', 'exit']
    expected += [f'ip address {address.ip} {address.netmask}', 'ip ssh version 2', 'line vty 0 4', 'login local', 'transport input ssh']
    return commands, expected


def config_problem(output, expected):
    if not isinstance(output, str) or not output.strip():
        return 'running-config was empty.'
    stripped = [line.strip() for line in output.splitlines() if line.strip()]
    rejected = [line for line in stripped if line.startswith('%')]
    if rejected:
        return 'the device rejected the read: ' + rejected[0]
    if 'end' not in stripped:
        return 'running-config did not include its end marker.'
    missing = [line for line in expected if line not in stripped]
    if missing:
        return 'running-config is missing ' + '; '.join(missing)
    return None


def switch_problem(cli, device):
    management = device['management']
    vlan = management.get('vlan')
    if not vlan:
        return None
    interface = management['interface']
    access = read_output(cli, f'show interfaces {interface} switchport')
    lines = [line.strip() for line in access.splitlines() if line.strip()]
    rejected = next((line for line in lines if line.startswith('%')), None)
    if rejected:
        return 'the device rejected the switchport read: ' + rejected
    required = [f'Access Mode VLAN: {vlan} (AUTOMATION_MANAGEMENT)', 'Administrative Mode: static access', 'Operational Mode: static access']
    missing = [line for line in required if line not in lines]
    if missing:
        return 'switchport is missing ' + '; '.join(missing)
    portfast = read_output(cli, f'show spanning-tree interface {interface} portfast')
    shown = [' '.join(line.split()) for line in portfast.splitlines() if line.strip()]
    rejected = next((line for line in shown if line.startswith('%')), None)
    if rejected:
        return 'the device rejected the portfast read: ' + rejected
    enabled = f'VLAN{int(vlan):04d} enabled'
    if enabled not in shown:
        return 'Portfast is not enabled for VLAN ' + str(vlan) + '.'
    return None


def session_problem(cli, device, expected):
    problem = config_problem(read_output(cli, 'show running-config'), expected)
    if problem:
        return problem
    return switch_problem(cli, device)


def rsa_problem(output):
    if not isinstance(output, str) or not output.strip():
        return 'RSA host key output was empty.'
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if any(line.startswith('Key name:') or line.startswith('Key label:') for line in lines):
        return None
    rejected = next((line for line in lines if line.startswith('%')), None)
    if rejected:
        return 'the device rejected the key read: ' + rejected
    return 'RSA host key was not present.'


def exec_prompt(cli):
    prompt = cli.find_prompt(pattern='#')
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError('The device did not return an exec prompt.')
    prompt = prompt.strip().splitlines()[-1].strip()
    base = str(getattr(cli, 'base_prompt', '') or '').strip().rstrip('#>')
    if prompt == '#' and len(base) > 1:prompt = base + '#'
    if len(prompt) < 2 or not prompt.endswith('#') or '(' in prompt:
        raise ValueError('The session is not at an IOS exec prompt: ' + prompt)
    return prompt


def read_output(cli, command):
    prompt = exec_prompt(cli)
    output = cli.send_command(command, expect_string=re.escape(prompt), auto_find_prompt=False, read_timeout=90)
    if not isinstance(output, str):
        raise ValueError(command + ' did not return text.')
    return output


def unreachable(device):
    address = management_ip(device)
    port = int(device['management'].get('port', 22))
    try:
        with socket.create_connection((address, port), 8):
            return None
    except OSError as exc:
        return f'{address}:{port} is not reachable: {exc}'


def _failed(device, error):
    return Failed('ssh', redact(str(error)), device=device)


def console_install(requirements, name, device, progress):
    from nssa.gns3 import GNS3
    from nssa.lab import console_connection
    from nssa.settings import device_credentials
    node = GNS3.for_intent(requirements).mapped_nodes(requirements).get(name)
    if not node or node.get('console') in (None, ''):
        return _failed(name, 'GNS3 did not provide a console port.')
    try:
        user, password, secret = device_credentials(device)
    except ValueError as exc:
        return _failed(name, exc)
    if not acceptable_account(user, password, secret):
        return _failed(name, 'Management credentials are not valid IOS console credentials.')
    commands, expected = management_commands(name, device, user, password, secret)
    try:
        with console_connection(name, node, user, password, secret, progress) as console:
            console.enable()
            console.send_config_set([f'hostname {name}'], cmd_verify=False)
            console.set_base_prompt()
            try:
                console.send_config_set(commands, cmd_verify=False)
            except Exception as exc:
                # A syslog line can hide the echoed end command. The configuration
                # is already on the device; continue from the exec prompt.
                if "Pattern not detected" not in str(exc):
                    raise
                progress(name + ': console output interrupted the prompt read')
                console.write_channel('\n')
            problem = session_problem(console, device, expected)
            if problem:
                return _failed(name, problem)
            key_problem = rsa_problem(read_output(console, 'show crypto key mypubkey rsa'))
            if key_problem:
                console.send_config_set(['crypto key generate rsa modulus 2048'], cmd_verify=False, read_timeout=90)
                key_problem = rsa_problem(read_output(console, 'show crypto key mypubkey rsa'))
                if key_problem:
                    return _failed(name, key_problem)
            console.save_config()
    except Exception as exc:
        return _failed(name, exc)
    return expected


def _confirm_session(cli, device, commands, expected):
    problem = session_problem(cli, device, expected)
    key_problem = rsa_problem(read_output(cli, 'show crypto key mypubkey rsa'))
    if not problem and not key_problem:
        return None
    if problem:
        cli.send_config_set(commands, cmd_verify=False)
    if key_problem:
        cli.send_config_set(['crypto key generate rsa modulus 2048'], cmd_verify=False, read_timeout=90)
    problem = session_problem(cli, device, expected)
    if problem:
        return problem
    key_problem = rsa_problem(read_output(cli, 'show crypto key mypubkey rsa'))
    if key_problem:
        return key_problem
    cli.save_config()
    return None


def prove(requirements, name, device, progress, known_hosts=None, connect=None, reach=None, console=None, trust_lock=None):
    from nssa.lab import connection
    from nssa.settings import device_credentials
    from nssa.ssh_trust import record_authenticated_key
    connect = connect or connection
    reach = reach or unreachable
    console = console or console_install
    progress(f'{name}: checking management SSH reachability')
    problem = reach(device)
    if problem:
        progress(f'{name}: management SSH is down; installing it from the console')
        installed = console(requirements, name, device, progress)
        if isinstance(installed, Failed):
            return installed
        problem = reach(device)
        if problem:
            return _failed(name, problem)
    try:
        user, password, secret = device_credentials(device)
    except ValueError as exc:
        return _failed(name, exc)
    try:
        with connect(device) as cli:
            cli.enable()
            transport = cli.remote_conn_pre.get_transport()
            if transport is None or transport.is_authenticated() is not True:
                return _failed(name, 'SSH authentication did not complete.')
            key = transport.get_remote_server_key()
    except Exception as exc:
        return _failed(name, exc)
    if key is None:
        return _failed(name, 'The authenticated session did not present a host key.')
    address = management_ip(device)
    port = int(device['management'].get('port', 22))
    host = address if port == 22 else f'[{address}]:{port}'
    try:
        if trust_lock is None:
            record_authenticated_key(host, key, known_hosts)
        else:
            with trust_lock:record_authenticated_key(host, key, known_hosts)
    except Exception as exc:
        return _failed(name, exc)
    commands, expected = management_commands(name, device, user, password, secret)
    try:
        with connect(device, ssh_strict=True, system_host_keys=True) as cli:
            cli.enable()
            problem = _confirm_session(cli, device, commands, expected)
    except Exception as exc:
        return _failed(name, exc)
    if problem:
        return _failed(name, problem)
    return {'host': host, 'authenticated': True, 'confirmed': True}


def establish(requirements, progress=lambda line: None, known_hosts=None, connect=None, reach=None, console=None):
    from nssa.outcome import Complete
    devices = network_devices(requirements)
    if not devices:
        return Failed('ssh', 'The design has no IOS devices that require management SSH.')
    trust_lock = threading.Lock()
    def one(item):
        name, device = item
        return name, prove(requirements, name, device, progress, known_hosts, connect, reach, console, trust_lock)
    with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(devices))) as pool:
        results = list(pool.map(one, devices.items()))
    evidence = {}
    for name, result in results:
        if isinstance(result, Failed):
            return result
        evidence[name] = result
    return Complete('ssh', {'devices': evidence})
