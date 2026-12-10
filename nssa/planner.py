"""Natural-language network design, with local validation and connection ownership."""
from copy import deepcopy
import ipaddress as ip
import json
import os
import re
import uuid

import httpx

from nssa import intent, topology
from nssa.ai_json import response_object
from nssa.settings import ROOT, RUNTIME, api_key, base_url, model, provider, redact, _SECRETS


NETWORK_FIELDS = ['devices', 'links', 'vlans', 'routing', 'access_lists', 'verification', 'performance']
MAX_ATTEMPTS = 3


class DraftValidationError(ValueError):
    def __init__(self, issues, reference=None):
        super().__init__('The AI draft did not validate. Try again.')
        self.issues = list(dict.fromkeys(issues))
        self.reference = reference


def record_rejection(current, issues, selected, body, drafts=None):
    """Keep private model-output diagnostics; never record prompts or connection settings."""
    reference = uuid.uuid4().hex[:12]
    try:
        directory = RUNTIME / 'planner-errors'
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = directory / (reference + '.json')
        data = {'requirements_sha256': intent.fingerprint(current), 'issues': issues,
                'provider': selected, 'model': body.get('model'), 'completion_id': body.get('id')}
        if drafts:data['rejected_drafts'] = drafts
        # Set permissions at creation, before writing diagnostics.
        with open(path, 'x', opener=lambda name, flags: os.open(name, flags, 0o600)) as handle:
            handle.write(redact(json.dumps(data, indent=2)))
        return reference
    except OSError:return None
SYSTEM = """You design small, deployable educational Cisco IOS / Linux networks from conversation.
Return exactly one complete JSON object, with no commentary, Markdown fences or additional objects:
{"message": "short answer", "assumptions": ["short assumption"],
"requirements": NETWORK_OR_NULL}. NETWORK contains exactly devices, links, vlans, routing,
access_lists, verification, performance. Each device has exactly role, platform, interfaces.
Roles: router, switch (platform ios), host (platform linux). Never output project, gns3,
management, credentials, node/template IDs, commands, playbooks, or environment references.
The application supplies management and retains the active project and existing bindings.
Use the supplied schema reference and example as format guidance, not the user's desired design.

Ask at most two concise questions when the user's request is too vague, conflicts with
supported capabilities, or lacks an essential policy decision; set requirements to null.
Otherwise return a complete network, including operational checks and timing. You may choose
reasonable private data subnets, names and topology when unspecified, listing assumptions.
Honor explicit counts, roles, routing protocol and policy. Do not claim a deployed/tested result.
Use the current network for follow-up edits; preserve names and unrelated design choices.
Only IPv4 Cisco IOS/IOSv/IOSvL2 and Linux endpoints are supported. OSPF and EIGRP are supported;
static routing, IPv6, arbitrary vendors and route redistribution are not. Never quietly substitute.

Reserve every supplied management interface and its subinterfaces. For NEW devices, management
is assigned locally to an unused port after your data topology is built. Standard IOSv routers
have GigabitEthernet0/0 through 0/3: use at most three of these for data, leaving a spare.
Standard IOSvL2 switches have GigabitEthernet0/0 through 0/3, 1/0 through 1/3, 2/0 through 2/3,
and 3/0 through 3/3. Leave one spare; prefer GigabitEthernet3/3 for management. VLAN 999 is reserved.
All physical data interfaces must be cabled exactly once to another device. Every declared device
must have at least one physical data link; a loopback-only or otherwise isolated device is invalid.
Do not declare spare ports or hostless access ports as data interfaces. A hostless VLAN can exist on
a router subinterface and matching switch trunk without an access port. Do not cable logical interfaces.
Router-on-a-stick requires a routed physical parent, tagged subinterfaces, a switch trunk with matching
VLANs, and access ports only for attached hosts. VLAN devices lists contain switches only.
Choose a simple connected chain/tree when redundancy was not requested; avoid a mesh that consumes
all router ports. Adapt the supplied multi-router example to the user's exact counts and VLANs.
Host default gateways must be actual addressed layer-3 interfaces with continuous VLAN paths.
Every directly cabled pair of addressed ports must share a subnet. Use distinct management/data
subnets; the local validator checks management conflicts without disclosing connection details.
Prefer simple topologies. Do not invent extra devices when explicit device counts were given.
One routing process per network device. OSPF networks use {prefix,area}; EIGRP uses CIDR strings.
Only advertise configured connected data networks. Set explicit router IDs for OSPF.
Adjacency checks use peer router IDs for OSPF and peer interface IPs for EIGRP.
ACL rules are ordered structured data, never CLI. Rule fields are only seq, action, protocol,
source, destination, and optional source_port, destination_port, tcp_flags, icmp_type. Protocol is only ip,
icmp, tcp, or udp; action is only permit or deny. icmp_type is only echo-reply and requires protocol icmp.
For an allowed ping in the opposite direction of an ICMP deny, add a lower-sequence permit with the same
source/destination and icmp_type=echo-reply before the deny; a bare deny icmp also blocks replies. Do not use eigrp, log, or any
other ACL field. Do not add EIGRP permits to endpoint VLAN ACLs; routing peers exchange EIGRP on transit
links. Denied probes need an earlier passing allowed positive_control, a declared destination and
an explicit deny_counter. Include a final permit when the requested policy otherwise allows traffic. Include an allowed ping check; performance
must reference it and include every adjacency check, stable_samples=2, timeout=180.
Keep message to one or two sentences. Put design defaults in assumptions, not long explanations.
"""


def network_view(d):
    return {
        **{k: deepcopy(d[k]) for k in NETWORK_FIELDS if k != 'devices'},
        'devices': {n: {k: deepcopy(v[k]) for k in ['role', 'platform', 'interfaces']}
                    for n, v in d['devices'].items()},
    }


def allow_return_echo_replies(network):
    allowed = [c for c in network['verification'] if c['kind'] == 'ping' and c.get('expect', 'allow') == 'allow']
    denies = [(acl, rule) for acl in network['access_lists'] if acl['direction'] == 'in' for rule in acl['rules']
              if rule['action'] == 'deny' and rule['protocol'] == 'icmp' and not rule.get('icmp_type')]
    symmetric = False
    for acl, deny in denies:
        source = ip.IPv4Network('0.0.0.0/0' if deny['source'] == 'any' else deny['source'])
        destination = ip.IPv4Network('0.0.0.0/0' if deny['destination'] == 'any' else deny['destination'])
        for check in allowed:
            target = ip.IPv4Address(check['destination'])
            if target not in source:
                continue
            for interface in network['devices'][check['source']]['interfaces']:
                if interface.get('address') and ip.IPv4Interface(interface['address']).ip in destination:
                    symmetric = True
                    break
    if not symmetric:
        return 0
    added = 0
    for acl, deny in denies:
        covered = any(rule['seq'] < deny['seq'] and rule['action'] == 'permit' and rule['protocol'] == 'icmp'
                      and rule.get('icmp_type') == 'echo-reply' and rule['source'] == deny['source']
                      and rule['destination'] == deny['destination'] for rule in acl['rules'])
        if covered:
            continue
        used = {rule['seq'] for rule in acl['rules']}
        sequence = deny['seq'] - 1
        while sequence in used and sequence > 0:
            sequence -= 1
        if sequence < 1:
            raise ValueError('An ICMP deny needs a free lower sequence for its required echo-reply permit.')
        permit = {'seq': sequence, 'action': 'permit', 'protocol': 'icmp', 'source': deny['source'],
                  'destination': deny['destination'], 'icmp_type': 'echo-reply'}
        acl['rules'].insert(acl['rules'].index(deny), permit)
        added += 1
    return added


NUMBERS = {name: value for value, name in enumerate([
    'zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten',
    'eleven', 'twelve', 'thirteen', 'fourteen', 'fifteen', 'sixteen', 'seventeen', 'eighteen',
    'nineteen', 'twenty'])}
COUNT_PATTERN = re.compile(
    r'\b(?:exactly\s+)?(\d+|' + '|'.join(NUMBERS) + r')\s+'
    r'(?:(?:cisco|linux|ios|layer[- ]?[23])\s+)*(routers?|switches?|hosts?)\b', re.IGNORECASE)


def request_counts(messages):
    counts = {}
    for message in messages:
        if message.get('role') != 'user':continue
        for match in COUNT_PATTERN.finditer(message.get('content', '')):
            number, role = match.groups()
            role = {'router': 'router', 'routers': 'router', 'switch': 'switch', 'switches': 'switch',
                    'host': 'host', 'hosts': 'host'}[role.lower()]
            counts[role] = int(number) if number.isdigit() else NUMBERS[number.lower()]
    return counts


def validate_request(d, messages):
    expected = request_counts(messages)
    actual = {role: sum(v['role'] == role for v in d['devices'].values()) for role in expected}
    mismatches = [f'{role}s: requested {count}, draft has {actual[role]}'
                  for role, count in expected.items() if actual[role] != count]
    if mismatches:raise ValueError('Honor the requested device counts exactly; ' + '; '.join(mismatches) + '.')
    linked = {e['device'] for link in d['links'] for e in link['endpoints']}
    isolated = [name for name in d['devices'] if name not in linked]
    if isolated:raise ValueError('Every declared device needs a physical data link; isolated devices: ' + ', '.join(isolated) + '.')


def management_port(name, device, network):
    """Reserve an actual spare IOSv/IOSvL2 port for a newly planned device."""
    occupied = {i['name'].split('.')[0] for i in device['interfaces']}
    occupied.update(e['interface'].split('.')[0] for link in network['links'] for e in link['endpoints'] if e['device'] == name)
    if device['role'] == 'switch':
        candidates = [f'GigabitEthernet{bank}/{port}' for bank in reversed(range(4)) for port in reversed(range(4))]
    else:candidates = [f'GigabitEthernet0/{port}' for port in reversed(range(4))]
    for port in candidates:
        if port not in occupied:return port
    raise ValueError(f'{name}: all supported ports are used for data. Leave one unused port for management; simplify the topology and update its cables.')


def materialize(network, current):
    """Accept data-plane intent only; allocate management locally for new devices."""
    intent.keys(network, NETWORK_FIELDS, 'AI requirements')
    if set(network) != set(NETWORK_FIELDS):raise ValueError('AI requirements are missing network sections.')
    for name, device in network['devices'].items():
        intent.keys(device, ['role', 'platform', 'interfaces'], 'AI device '+name)
    network, assumptions = topology.canonicalize(network)
    if allow_return_echo_replies(network):
        assumptions.append('Added echo-reply permits so allowed reverse-direction pings survive stateless ICMP denies.')
    d = deepcopy(current)
    d.update(deepcopy(network))
    old = current['devices']
    existing_management = [v['management'] for v in old.values() if v.get('management')]
    fabric = current.get('management_network')
    subnet = ip.IPv4Network(fabric['cidr']) if fabric else ip.IPv4Interface(existing_management[0]['address']).network if existing_management else ip.IPv4Network('192.168.122.0/24')
    used = {ip.IPv4Interface(m['address']).ip for m in existing_management}
    used.add(subnet.network_address + 1)  # NAT gateway
    new_network_devices = [n for n, v in d['devices'].items() if v['role'] != 'host' and n not in old]
    if new_network_devices and not fabric and not existing_management:
        d['management_network'] = {'cidr': str(subnet), 'switch_name': 'Automation-Fabric', 'nat_name': 'Controller-NAT'}
        assumptions.append('Management uses 192.168.122.0/24; confirm it matches the host network.')
    address = int(subnet.network_address) + min(201, max(2, subnet.num_addresses - 2))
    first, last = int(subnet.network_address) + 2, int(subnet.broadcast_address)
    for name, device in d['devices'].items():
        previous = old.get(name)
        if previous and (previous['role'], previous['platform']) != (device['role'], device['platform']):
            raise ValueError(f'{name}: keep the existing device role or use a new device name.')
        if previous:
            for field in ['management', 'gns3']:
                if field in previous:device[field] = deepcopy(previous[field])
        elif device['role'] != 'host':
            while address < last and ip.IPv4Address(address) in used:address += 1
            if address >= last:
                address = first
                while address < last and ip.IPv4Address(address) in used:address += 1
            if address >= last:raise ValueError('The management subnet has no free device addresses.')
            device['management'] = {'address': f'{ip.IPv4Address(address)}/{subnet.prefixlen}', 'interface': management_port(name, device, network)}
            if device['role'] == 'switch':device['management']['vlan'] = 999
            used.add(ip.IPv4Address(address));address += 1
            device['gns3'] = {'name': name}
    if new_network_devices:assumptions.append('Management uses spare ports on new devices; assign matching IOSv / IOSvL2 appliance templates in Deploy.')
    intent.validate(d)
    return d, assumptions


def propose(current, messages, key=None, model_id=None, provider_id=None):
    selected = provider_id or provider()
    if selected not in ['deepseek', 'openrouter']:raise ValueError('Choose an AI provider in Settings.')
    key = key or api_key(selected)
    if not key or '...' in key or '…' in key:raise ValueError('Add a complete API key in Settings.')
    _SECRETS.add(key)
    if not messages or messages[-1].get('role') != 'user':raise ValueError('Describe your network first.')
    if any(m.get('role') not in ['user', 'assistant'] or not isinstance(m.get('content'), str) or len(m['content']) > 12000 for m in messages):
        raise ValueError('Chat messages must be text under 12,000 characters.')
    reference = (ROOT / 'docs/REQUIREMENTS.md').read_text()
    example = network_view(intent.load(ROOT / 'examples/mvp.yaml'))
    context = {'current_network': network_view(current), 'example_format': example,
               'multi_router_example': network_view(intent.load(ROOT / 'examples/final-eigrp.yaml')),
               'reserved_interfaces': {n: v['management']['interface'] for n, v in current['devices'].items() if v.get('management')},
               'required_device_counts': request_counts(messages),
               'schema_reference': reference}
    turns = [{'role': 'system', 'content': SYSTEM}, {'role': 'user', 'content': json.dumps(context)}, *messages[-12:]]
    label = 'DeepSeek' if selected == 'deepseek' else 'OpenRouter'
    issues = []
    rejected_drafts = []
    try:
        with httpx.Client(timeout=180, trust_env=False) as client:
            for attempt in range(MAX_ATTEMPTS):
                response = client.post(base_url(selected) + '/chat/completions', headers={'Authorization': f'Bearer {key}', 'X-Title': 'NSSA443 Network Lab'},
                                       json={'model': model_id or model(selected), 'temperature': 0, 'max_tokens': 16000, 'response_format': {'type': 'json_object'}, 'messages': turns})
                if response.status_code != 200:
                    errors = {401: 'API key rejected.', 402: 'This model needs credits.', 429: 'Rate limit reached. Try again shortly.'}
                    raise ValueError(errors.get(response.status_code, f'{label} returned HTTP {response.status_code}.'))
                body = response.json()
                choice = body['choices'][0]
                if choice.get('finish_reason') == 'length':raise ValueError('The design exceeded the model output limit. Try a smaller network.')
                raw = choice['message']['content']
                try:
                    result = response_object(raw)
                    intent.keys(result, ['message', 'assumptions', 'requirements'], 'AI response')
                    if not isinstance(result['message'], str) or not result['message'].strip() or len(result['message']) > 8000:raise ValueError('AI response needs a short message.')
                    assumptions = result.get('assumptions', [])
                    if not isinstance(assumptions, list) or len(assumptions) > 20 or any(not isinstance(a, str) or len(a) > 1000 for a in assumptions):raise ValueError('Invalid design assumptions.')
                    candidate = None
                    if result['requirements'] is not None:
                        candidate, local_assumptions = materialize(result['requirements'], current)
                        validate_request(candidate, messages)
                        assumptions += local_assumptions
                    return {'message': result['message'], 'requirements': candidate, 'assumptions': assumptions,
                            'provenance': {'provider': selected, 'model': body.get('model', model_id or model(selected)), 'completion_id': body.get('id')}}
                except (ValueError, KeyError, TypeError, AttributeError) as exc:
                    issues.append(str(exc))
                    rejected_drafts.append({'issue': str(exc), 'response': raw})
                    if attempt == MAX_ATTEMPTS-1:
                        reference = record_rejection(current, issues, selected, body, rejected_drafts)
                        raise DraftValidationError(issues, reference) from exc
                    turns.extend([{'role': 'assistant', 'content': raw}, {'role': 'user', 'content': 'Repair the complete draft without changing the requested device counts or VLANs. Check every link, gateway path, routing network and success check. Correct these validation errors, or ask a concise clarification question with requirements=null: '+json.dumps(list(dict.fromkeys(issues)))}])
    except httpx.HTTPError as exc:raise ValueError(f'Cannot reach {label}. Try again.') from exc
    except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:raise ValueError('Incomplete AI response. Try again.') from exc


DECIDE_SYSTEM = """You choose what the Network Lab agent builds. Return exactly one JSON object and no other text.
{"action":"use_saved","message":"short answer","assumptions":[]}
or {"action":"replace","message":"short answer","assumptions":["short assumption"],"requirements":NETWORK}
or {"action":"clarify","message":"one question","assumptions":[]}
use_saved means the user wants the current saved network finished unchanged.
replace means the user asked to change the network. requirements is the complete replacement.
clarify means an essential design choice is missing. Do not invent a network and do not use another action.
Never claim the lab was deployed, configured, or verified.
NETWORK contains exactly devices, links, vlans, routing, access_lists, verification, performance.
Each device has exactly role, platform, interfaces. Roles: router, switch (platform ios), host (platform linux).
Never output project, gns3, management, credentials, commands, or playbooks.
Honor explicit device counts exactly and never invent extra devices. Reserve supplied management interfaces;
new routers may use at most three Gi0/0-Gi0/3 data ports and every network device needs a spare management port.
Every declared device needs a physical data link; isolated loopback-only devices are invalid. Every declared
physical data interface needs exactly one cable. Do not declare hostless access ports or spare ports. A hostless
VLAN may use a router subinterface and matching trunk without an access port.
Only IPv4 Cisco IOS and Linux endpoints, one EIGRP or OSPF process, and explicit operational checks.
ACL protocol is only ip, icmp, tcp, or udp; action is only permit or deny. ACL fields are only seq, action,
protocol, source, destination, and optional source_port, destination_port, tcp_flags, icmp_type. icmp_type
is only echo-reply and requires protocol icmp. Before each ICMP deny that must still allow the reverse-direction
ping, add a lower-sequence echo-reply permit with the same source/destination; a bare deny icmp blocks replies too.
Never use eigrp or log in an ACL rule. Do not add EIGRP permits to endpoint VLAN ACLs.
A replacement must include an allowed ping, adjacency checks when routers peer, stable_samples=2, and timeout=180.
"""


def _decision(result, current, messages):
    if not isinstance(result, dict):raise ValueError('AI response must be an object.')
    action = result.get('action')
    if action not in ('use_saved', 'replace', 'clarify'):raise ValueError('AI action must be use_saved, replace, or clarify.')
    message = result.get('message')
    if not isinstance(message, str) or not message.strip() or len(message) > 8000:raise ValueError('AI response needs a short message.')
    assumptions = result.get('assumptions')
    if not isinstance(assumptions, list) or len(assumptions) > 20 or any(not isinstance(item, str) or len(item) > 1000 for item in assumptions):
        raise ValueError('Invalid design assumptions.')
    allowed = {'action', 'message', 'assumptions', 'requirements'} if action == 'replace' else {'action', 'message', 'assumptions'}
    extra = set(result) - allowed
    if extra:raise ValueError('AI response has unsupported fields: ' + ', '.join(sorted(extra)))
    if action == 'replace':
        if not isinstance(result.get('requirements'), dict):raise ValueError('A replacement design needs requirements.')
        requirements, added = materialize(result['requirements'], current)
        validate_request(requirements, messages)
        return {'action': 'replace', 'message': message, 'assumptions': assumptions + added, 'requirements': requirements}
    if result.get('requirements') is not None:raise ValueError(action + ' cannot include requirements.')
    return {'action': action, 'message': message, 'assumptions': assumptions}


def decide(current, messages, key=None, model_id=None, provider_id=None):
    """Return use_saved, replace, or clarify. Any other model result is a design failure."""
    selected = provider_id or provider()
    if selected not in ['deepseek', 'openrouter']:raise ValueError('Choose an AI provider in Settings.')
    key = key or api_key(selected)
    if not key or '...' in key or '…' in key:raise ValueError('Add a complete API key in Settings.')
    _SECRETS.add(key)
    if not messages or messages[-1].get('role') != 'user':raise ValueError('Describe what the lab should do.')
    if any(m.get('role') not in ['user', 'assistant'] or not isinstance(m.get('content'), str) or len(m['content']) > 12000 for m in messages):
        raise ValueError('Chat messages must be text under 12,000 characters.')
    context = {'current_network': network_view(current),
               'example_format': network_view(intent.load(ROOT / 'examples/mvp.yaml')),
               'multi_router_example': network_view(intent.load(ROOT / 'examples/final-eigrp.yaml')),
               'reserved_interfaces': {n: v['management']['interface'] for n, v in current['devices'].items() if v.get('management')},
               'required_device_counts': request_counts(messages),
               'schema_reference': (ROOT / 'docs/REQUIREMENTS.md').read_text()}
    turns = [{'role': 'system', 'content': DECIDE_SYSTEM}, {'role': 'user', 'content': json.dumps(context)}, *messages[-12:]]
    label = 'DeepSeek' if selected == 'deepseek' else 'OpenRouter'
    issues = []
    try:
        with httpx.Client(timeout=180, trust_env=False) as client:
            for attempt in range(MAX_ATTEMPTS):
                response = client.post(base_url(selected) + '/chat/completions', headers={'Authorization': f'Bearer {key}', 'X-Title': 'NSSA443 Network Lab'},
                                       json={'model': model_id or model(selected), 'temperature': 0, 'max_tokens': 16000, 'response_format': {'type': 'json_object'}, 'messages': turns})
                if response.status_code != 200:
                    errors = {401: 'API key rejected.', 402: 'This model needs credits.', 429: 'Rate limit reached. Try again shortly.'}
                    raise ValueError(errors.get(response.status_code, f'{label} returned HTTP {response.status_code}.'))
                body = response.json()
                choice = body['choices'][0]
                if choice.get('finish_reason') == 'length':raise ValueError('The design exceeded the model output limit. Try a smaller network.')
                raw = choice['message']['content']
                try:
                    return _decision(response_object(raw), current, messages)
                except (ValueError, KeyError, TypeError, AttributeError) as exc:
                    issues.append(str(exc))
                    if attempt == MAX_ATTEMPTS - 1:
                        reference = record_rejection(current, issues, selected, body, [{'issue': str(exc), 'response': raw}])
                        raise DraftValidationError(issues, reference) from exc
                    turns.extend([{'role': 'assistant', 'content': raw}, {'role': 'user', 'content': 'Return one JSON object with action use_saved, replace, or clarify. Fix these errors: ' + json.dumps(list(dict.fromkeys(issues)))}])
    except httpx.HTTPError as exc:raise ValueError(f'Cannot reach {label}. Try again.') from exc
    except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:raise ValueError('Incomplete AI response. Try again.') from exc
