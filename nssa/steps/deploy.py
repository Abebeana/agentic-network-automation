"""Push the rendered configuration and accept it only when the device shows those lines."""
from concurrent.futures import ThreadPoolExecutor
import ipaddress as ip

from nssa.intent import network_devices
from nssa.outcome import Complete, Failed
from nssa.settings import LOGS, ROOT
from nssa.steps.ssh import config_problem, read_output


OMITTED = {'no shutdown', 'ip routing', 'no auto-summary'}


def required_lines(rendered):
    lines = [line.strip() for line in rendered.splitlines() if line.strip() and line.strip() not in OMITTED]
    if not lines:
        raise ValueError('Rendered configuration has no confirmable lines.')
    return lines


def classful_network_alias(line):
    parts=line.split()
    if len(parts)<3 or parts[0]!='network':return None
    try:
        address=ip.IPv4Address(parts[1]);wildcard=ip.IPv4Address(parts[2])
    except ip.AddressValueError:return None
    octet=address.packed[0]
    default='0.255.255.255' if octet<128 else '0.0.255.255' if octet<192 else '0.0.0.255' if octet<224 else None
    if default is None or str(wildcard)!=default:return None
    return ' '.join(['network',str(address),*parts[3:]])


def acl_rule(line):
    parts = line.split()
    return len(parts) >= 2 and parts[0].isdigit() and parts[1] in {'permit', 'deny', 'remark'}


def rule_visible(expected, shown):
    for line in shown:
        if line == expected:
            return True
        if line.startswith(expected + ' (') and (line.endswith(' match)') or line.endswith(' matches)')):
            return True
    return False


def vlan_pairs(lines):
    pairs = []
    index = 0
    while index < len(lines):
        parts = lines[index].split()
        if len(parts) == 2 and parts[0] == 'vlan' and parts[1].isdigit():
            name_line = lines[index + 1] if index + 1 < len(lines) else ''
            if not name_line.startswith('name ') or ' ' in name_line[5:]:
                return None
            pairs.append((parts[1], name_line[5:]))
            index += 2
            continue
        index += 1
    return pairs


def vlan_table_problem(output, pairs):
    if not pairs:
        return None
    if not isinstance(output, str) or not output.strip():
        return 'VLAN table was empty.'
    shown = [line.strip() for line in output.splitlines() if line.strip()]
    rejected = next((line for line in shown if line.startswith('%')), None)
    if rejected:
        return 'the device rejected the VLAN read: ' + rejected
    rows = []
    for line in shown:
        parts = line.split()
        if len(parts) >= 2 and parts[0].isdigit():
            rows.append((parts[0], parts[1]))
    missing = [f'vlan {vlan} name {name}' for vlan, name in pairs if (vlan, name) not in rows]
    if missing:
        return 'VLAN table is missing ' + '; '.join(missing)
    return None


def running_lines_problem(output, expected):
    problem = config_problem(output, [])
    if problem:
        return problem
    stripped = [line.strip() for line in output.splitlines() if line.strip()]
    missing = []
    for line in expected:
        if line in stripped:
            continue
        alias=classful_network_alias(line)
        if alias and alias in stripped:
            continue
        if line == 'spanning-tree portfast' and 'spanning-tree portfast edge' in stripped:
            continue
        missing.append(line)
    if missing:
        return 'running-config is missing ' + '; '.join(missing)
    return None


def confirmation_problem(running, access, expected, vlan_table=''):
    pairs = vlan_pairs(expected)
    if pairs is None:
        return 'VLAN configuration could not be proven from the rendered lines.'
    hidden = set()
    for vlan, name in pairs:
        hidden.add('vlan ' + vlan)
        hidden.add('name ' + name)
    rules = [line for line in expected if acl_rule(line)]
    problem = running_lines_problem(running, [line for line in expected if line not in rules and line not in hidden])
    if problem:
        return problem
    problem = vlan_table_problem(vlan_table, pairs)
    if problem or not rules:
        return problem
    shown = [line.strip() for line in access.splitlines() if line.strip()]
    rejected = next((line for line in shown if line.startswith('%')), None)
    if rejected:
        return 'the device rejected the ACL read: ' + rejected
    missing = [line for line in rules if not rule_visible(line, shown)]
    if missing:
        return 'access-lists are missing ' + '; '.join(missing)
    return None


def confirm_device(name, device, connect):
    path = ROOT / 'ansible' / 'rendered' / f'{name}.cfg'
    if not path.is_file():
        return f'{name}.cfg was not in the generated artifacts.'
    try:
        expected = required_lines(path.read_text())
    except ValueError as exc:
        return str(exc)
    try:
        with connect(device, ssh_strict=True, system_host_keys=True) as cli:
            cli.enable()
            running = read_output(cli, 'show running-config')
            access = read_output(cli, 'show ip access-lists') if any(acl_rule(line) for line in expected) else ''
            pairs = vlan_pairs(expected)
            vlan_table = read_output(cli, 'show vlan brief') if pairs else ''
            return confirmation_problem(running, access, expected, vlan_table)
    except Exception as exc:
        from nssa.settings import redact
        return redact(str(exc))


def _fail_summary(summary, name, problem):
    from nssa.runner import save_summary
    folder = LOGS / summary['run_id']
    summary['status'] = 'failed'
    summary['error'] = f'{name}: {problem}'
    save_summary(folder, summary)
    log = folder / 'deployment.log'
    if log.is_file():
        log.write_text(log.read_text() + '\n' + summary['error'])


def complete(requirements, progress, clicked_at, ssh_evidence, connect=None):
    from nssa.lab import connection
    from nssa.runner import deploy
    connect = connect or connection
    proven = ssh_evidence.get('devices') if isinstance(ssh_evidence, dict) else None
    required = list(network_devices(requirements))
    missing = [name for name in required if not (isinstance(proven, dict) and proven.get(name, {}).get('confirmed') is True)]
    if missing:
        return Failed('deploy', 'Management SSH was not confirmed.', device=missing[0])
    summary = deploy(requirements, progress, clicked_at)
    if summary.get('status') != 'configured':
        return Failed('deploy', summary.get('error') or 'Configuration push failed.')
    for name in required:
        progress(f'{name}: confirming the pushed configuration')
    def confirm(name):
        return name, confirm_device(name, requirements['devices'][name], connect)
    if required:
        with ThreadPoolExecutor(max_workers=min(4, len(required))) as pool:
            confirmations = list(pool.map(confirm, required))
    else:
        confirmations = []
    for name, problem in confirmations:
        if problem:
            _fail_summary(summary, name, problem)
            return Failed('deploy', problem, device=name)
    return Complete('deploy', {'run_id': summary['run_id'], 'status': 'configured', 'devices': required})
