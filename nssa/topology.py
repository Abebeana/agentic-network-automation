"""Deterministic physical-topology normalization before intent validation."""
from copy import deepcopy
import ipaddress as ip


def _interfaces(network):
    result = {}
    for name, device in network['devices'].items():
        for interface in device['interfaces']:
            key = (name, interface['name'])
            if key in result:raise ValueError(f'{name}: duplicate interface {interface["name"]}.')
            result[key] = interface
    return result


def _physical(interface):
    return interface['mode'] not in {'subinterface', 'svi'} and not interface['name'].startswith('Loopback')


def _address(interface):
    if not interface.get('address'):return None
    try:return ip.IPv4Interface(interface['address'])
    except ValueError:return None


def _parent_vlans(network, name, interface):
    parent = interface if isinstance(interface, str) else interface['name']
    return {int(i['vlan']) for i in network['devices'][name]['interfaces']
            if i['mode'] == 'subinterface' and i['name'].rsplit('.', 1)[0] == parent}


def _gateway_vlan(network, interface):
    gateway = interface.get('gateway')
    if not gateway:return None
    for device in network['devices'].values():
        for candidate in device['interfaces']:
            address = _address(candidate)
            if address and str(address.ip) == gateway and candidate['mode'] in {'subinterface', 'svi'}:
                return int(candidate['vlan'])
    return None


def _compatibility(network, left, right, a, b):
    if left[0] == right[0]:return 0
    first, second = a, b
    first_address, second_address = _address(first), _address(second)
    if first_address and second_address:
        return 100 if first_address.network == second_address.network else 0
    devices = network['devices']
    for host_key, host, access_key, access in [(left, first, right, second), (right, second, left, first)]:
        if devices[host_key[0]]['role'] == 'host' and devices[access_key[0]]['role'] == 'switch' and access['mode'] == 'access':
            vlan = _gateway_vlan(network, host)
            return 90 if vlan is None or int(access['vlan']) == vlan else 0
    if first['mode'] == second['mode'] == 'trunk':
        allowed_a, allowed_b = set(first['allowed_vlans']), set(second['allowed_vlans'])
        return 90 if allowed_a and allowed_a == allowed_b else 0
    for router_key, router, switch_key, trunk in [(left, first, right, second), (right, second, left, first)]:
        if devices[router_key[0]]['role'] == 'router' and router['mode'] == 'routed' and devices[switch_key[0]]['role'] == 'switch' and trunk['mode'] == 'trunk':
            vlans = _parent_vlans(network, *router_key)
            return 90 if vlans and vlans == set(trunk['allowed_vlans']) else 0
    return 0


def _link(network, left, right):
    return {'endpoints': [{'device': left[0], 'interface': left[1]},
                          {'device': right[0], 'interface': right[1]}]}


def _components(network, removed=None):
    names = set(network['devices']);peers = {name: set() for name in names}
    for link in network['links']:
        if link is removed:continue
        left, right = [(e['device'], e['interface']) for e in link['endpoints']]
        peers[left[0]].add(right[0]);peers[right[0]].add(left[0])
    result = []
    while names:
        root = next(iter(names));seen = set();todo = [root]
        while todo:
            name = todo.pop()
            if name in seen:continue
            seen.add(name);todo.extend(peers[name] - seen)
        result.append(seen);names -= seen
    return result


def _connected(network, removed=None):
    return len(_components(network)) == len(_components(network, removed=removed))


def _canonical_cables(network, interfaces, repairs):
    scored = []
    for index, link in enumerate(network['links']):
        left, right = [(e['device'], e['interface']) for e in link['endpoints']]
        score = _compatibility(network, left, right, interfaces[left], interfaces[right])
        scored.append((-score, index, link, left, right))
    used = set();links = [];dropped = 0
    for _, _, link, left, right in sorted(scored, key=lambda item: (item[0], item[1])):
        if left in used or right in used:
            dropped += 1;continue
        used.update((left, right));links.append(link)
    network['links'] = links
    if dropped:repairs.append(f'Removed {dropped} duplicate or incompatible conflicting cable definition(s).')
    while True:
        available = [key for key in interfaces if key not in used and _physical(interfaces[key])]
        choices = {}
        for index, left in enumerate(available):
            for right in available[index + 1:]:
                score = _compatibility(network, left, right, interfaces[left], interfaces[right])
                if score:
                    choices.setdefault(left, []).append((score, right));choices.setdefault(right, []).append((score, left))
        best = {}
        for key, options in choices.items():
            score = max(value for value, _ in options)
            peers = [peer for value, peer in options if value == score]
            if len(peers) == 1:best[key] = (score, peers[0])
        pair = next(((left, right) for left, (score, right) in best.items()
                     if best.get(right) == (score, left) and left < right), None)
        if pair is None:break
        left, right = pair
        network['links'].append(_link(network, left, right));used.update(pair)
        repairs.append(f'Added the unambiguous cable {left[0]} {left[1]} to {right[0]} {right[1]}.')
    pruned = []
    for name, device in network['devices'].items():
        keep = []
        for interface in device['interfaces']:
            key = (name, interface['name'])
            if key not in used and key in interfaces and _physical(interface):
                unused_switch_port = device['role'] == 'switch' and interface['mode'] in {'access', 'trunk'}
                unused_router_spare = (device['role'] == 'router' and interface['mode'] == 'routed'
                    and not interface.get('address') and not _parent_vlans(network, name, interface))
                if unused_switch_port or unused_router_spare:
                    pruned.append(key);continue
            keep.append(interface)
        device['interfaces'] = keep
    if pruned:repairs.append('Removed unused unlinked physical port declarations: ' + ', '.join(f'{n} {i}' for n, i in pruned) + '.')


def _subinterfaces(network, name, parent):
    return any(i['mode'] == 'subinterface' and i['name'].rsplit('.', 1)[0] == parent
               for i in network['devices'][name]['interfaces'])


def _removable(network, link, interfaces):
    left, right = [(e['device'], e['interface']) for e in link['endpoints']]
    if any(network['devices'][name]['role'] != 'router' for name, _ in (left, right)):return False
    if any(interfaces[key]['mode'] != 'routed' or _subinterfaces(network, *key) for key in (left, right)):return False
    if any(acl['device'] == name and acl['interface'] == interface
           for acl in network['access_lists'] for name, interface in (left, right)):return False
    addresses = [_address(interfaces[key]) for key in (left, right)]
    removed_ips = {str(address.ip) for address in addresses if address}
    removed_networks = {address.network for address in addresses if address}
    for check in network['verification']:
        if check.get('destination') in removed_ips:return False
        if check['kind'] == 'route' and ip.IPv4Network(check['network']) in removed_networks:return False
    for key, address in zip((left, right), addresses):
        if not address:continue
        for routing in network['routing']:
            config = routing['devices'].get(key[0])
            if not config:continue
            remaining = []
            for network_value in config['networks']:
                prefix = network_value if routing['protocol'] == 'eigrp' else network_value['prefix']
                if ip.IPv4Network(prefix) != address.network:remaining.append(network_value)
            if config['networks'] and not remaining:return False
    return _connected(network, removed=link)


def _remove_link(network, link, interfaces, repairs):
    left, right = [(e['device'], e['interface']) for e in link['endpoints']]
    addresses = {key: _address(interfaces[key]) for key in (left, right)}
    network['links'].remove(link)
    for key in (left, right):
        device = network['devices'][key[0]]
        device['interfaces'] = [i for i in device['interfaces'] if i['name'] != key[1]]
    removed_ips = {str(address.ip) for address in addresses.values() if address}
    removed_checks = set()
    for check in network['verification']:
        if check['kind'] == 'adjacency':
            check['expected_neighbors'] = [n for n in check['expected_neighbors'] if n not in removed_ips]
            if not check['expected_neighbors']:removed_checks.add(check['id'])
    network['verification'] = [c for c in network['verification'] if c['id'] not in removed_checks]
    network['performance']['adjacency_checks'] = [c for c in network['performance'].get('adjacency_checks', [])
                                                   if c not in removed_checks]
    for key, address in addresses.items():
        if not address:continue
        remaining_interfaces = network['devices'][key[0]]['interfaces']
        still_connected = any(_address(i) and _address(i).network == address.network for i in remaining_interfaces)
        if still_connected:continue
        for routing in network['routing']:
            config = routing['devices'].get(key[0])
            if not config:continue
            config['networks'] = [value for value in config['networks']
                if ip.IPv4Network(value if routing['protocol'] == 'eigrp' else value['prefix']) != address.network]
    repairs.append(f'Removed redundant {left[0]} {left[1]} to {right[0]} {right[1]} so every router retains a management port; connected routing and neighbor checks were updated.')


def _merge_duplicate_layer3(network, repairs):
    for name, device in network['devices'].items():
        if device['role'] == 'host':continue
        primary = {};duplicates = {}
        for interface in device['interfaces']:
            address = _address(interface)
            if not address:continue
            if address.network not in primary:
                primary[address.network] = interface;continue
            first = primary[address.network]
            if first['mode'] != 'subinterface' or interface['mode'] != 'subinterface':continue
            if first['name'].startswith(interface['name'].rsplit('.', 1)[0] + '.'):continue
            key = (first['name'].rsplit('.', 1)[0], interface['name'].rsplit('.', 1)[0])
            duplicates.setdefault(key, []).append(interface)
        for (primary_parent, duplicate_parent), removed in duplicates.items():
            duplicate_ips = {str(_address(i).ip) for i in removed}
            if any(c.get('destination') in duplicate_ips for c in network['verification']):continue
            primary_link = next((l for l in network['links'] if any(e['device'] == name and e['interface'] == primary_parent for e in l['endpoints'])), None)
            duplicate_link = next((l for l in network['links'] if any(e['device'] == name and e['interface'] == duplicate_parent for e in l['endpoints'])), None)
            if not primary_link or not duplicate_link:continue
            primary_peer = next(e for e in primary_link['endpoints'] if not (e['device'] == name and e['interface'] == primary_parent))
            orphan_peer = next(e for e in duplicate_link['endpoints'] if not (e['device'] == name and e['interface'] == duplicate_parent))
            if primary_peer['device'] == orphan_peer['device']:continue
            if any(network['devices'][peer['device']]['role'] != 'switch' for peer in (primary_peer, orphan_peer)):continue
            orphan = network['devices'][orphan_peer['device']]
            occupied = {i['name'] for i in orphan['interfaces']}
            new_port = next((f'GigabitEthernet{bank}/{port}' for bank in range(4) for port in range(4)
                             if f'GigabitEthernet{bank}/{port}' not in occupied), None)
            if new_port is None:continue
            vlans = sorted({int(i['vlan']) for i in device['interfaces']
                            if i['mode'] == 'subinterface' and i['name'].startswith(primary_parent + '.')})
            if not vlans:continue
            primary_link_peer = next(e for e in primary_link['endpoints'] if e is not primary_peer)
            primary_link_peer['device'] = orphan_peer['device'];primary_link_peer['interface'] = orphan_peer['interface']
            network['links'].remove(duplicate_link)
            removed_names = {duplicate_parent, *(i['name'] for i in removed)}
            device['interfaces'] = [i for i in device['interfaces'] if i['name'] not in removed_names]
            orphan['interfaces'].append({'name': new_port, 'mode': 'trunk', 'allowed_vlans': vlans})
            network['links'].append(_link(network, (orphan_peer['device'], new_port),
                                          (primary_peer['device'], primary_peer['interface'])))
            repairs.append(f'Merged duplicate-subnet redundant interfaces on {name}; {orphan_peer["device"]} now carries VLANs {vlans} between {name} and {primary_peer["device"]}, preserving one gateway per subnet.')


def _reserve_router_ports(network, interfaces, repairs):
    for name, device in network['devices'].items():
        if device['role'] != 'router':continue
        while True:
            linked = {e['interface'] for link in network['links'] for e in link['endpoints'] if e['device'] == name}
            if not all(f'GigabitEthernet0/{port}' in linked for port in range(4)):break
            candidates = [link for link in reversed(network['links'])
                          if any(e['device'] == name for e in link['endpoints']) and _removable(network, link, interfaces)]
            if not candidates:break
            _remove_link(network, candidates[0], interfaces, repairs)


def _router_link_count(network, name):
    return sum(link['endpoints'][0]['device'] == name and network['devices'][link['endpoints'][1]['device']]['role'] == 'router' or
               link['endpoints'][1]['device'] == name and network['devices'][link['endpoints'][0]['device']]['role'] == 'router'
               for link in network['links'])


def _free_router_ports(network, name):
    occupied = {i['name'].split('.')[0] for i in network['devices'][name]['interfaces']}
    return [f'GigabitEthernet0/{port}' for port in range(4) if f'GigabitEthernet0/{port}' not in occupied]


def _fresh_transit(network):
    configured = [_address(i).network for device in network['devices'].values() for i in device['interfaces'] if _address(i)]
    base = int(ip.IPv4Address('10.255.0.0'))
    for index in range(256):
        candidate = ip.IPv4Network((base + index * 4, 30))
        if not any(candidate.overlaps(other) for other in configured):return candidate
    raise ValueError('No free transit subnet is available for deterministic topology repair.')


def _advertise(network, name, transit):
    if not network['routing']:return
    owner = next((r for r in network['routing'] if name in r['devices']), network['routing'][0])
    config = owner['devices'].setdefault(name, {'networks': [], 'passive_interfaces': []})
    exists = any(ip.IPv4Network(value if owner['protocol'] == 'eigrp' else value['prefix']) == transit
                 for value in config['networks'])
    if exists:return
    if owner['protocol'] == 'eigrp':config['networks'].append(str(transit))
    else:
        area = next((value['area'] for value in config['networks']), 0)
        config['networks'].append({'prefix': str(transit), 'area': area})


def _attach_isolated_routers(network, repairs):
    routers = [name for name, device in network['devices'].items() if device['role'] == 'router']
    if len(routers) < 2:return
    for name in routers:
        components = _components(network)
        main = max(components, key=lambda component: (sum(network['devices'][n]['role'] == 'router' for n in component), len(component)))
        if name in main:continue
        device = network['devices'][name]
        linked = {e['interface'] for link in network['links'] for e in link['endpoints'] if e['device'] == name}
        candidates = [i for i in device['interfaces'] if i['mode'] == 'routed' and not i['name'].startswith('Loopback')
                      and i['name'] not in linked and not _subinterfaces(network, name, i['name'])]
        if candidates:
            local = candidates[0]
        else:
            free = _free_router_ports(network, name)
            if len(free) < 2:continue
            local = {'name': free[0], 'mode': 'routed'};device['interfaces'].append(local)
        peers = [peer for peer in routers if peer != name and peer in main and len(_free_router_ports(network, peer)) >= 2]
        if not peers:continue
        peer = sorted(peers, key=lambda value: (-_router_link_count(network, value), value))[0]
        remote_name = _free_router_ports(network, peer)[0]
        remote = {'name': remote_name, 'mode': 'routed'};network['devices'][peer]['interfaces'].append(remote)
        local_address = _address(local)
        transit = local_address.network if local_address else _fresh_transit(network)
        if not local_address:
            local['address'] = f'{next(transit.hosts())}/{transit.prefixlen}';local_address = _address(local)
        occupied = {str(_address(i).ip) for dev in network['devices'].values() for i in dev['interfaces'] if _address(i)}
        remote_address = next((address for address in transit.hosts() if address != local_address.ip and str(address) not in occupied), None)
        if remote_address is None:continue
        remote['address'] = f'{remote_address}/{transit.prefixlen}'
        network['links'].append(_link(network, (name, local['name']), (peer, remote_name)))
        _advertise(network, name, transit);_advertise(network, peer, transit)
        repairs.append(f'Attached isolated router {name} {local["name"]} to {peer} {remote_name} using {transit}; routing advertisements were updated.')


def _prune_stale_routing(network):
    for routing in network['routing']:
        for name, config in list(routing['devices'].items()):
            device = network['devices'].get(name)
            if not device:continue
            connected = []
            for interface in device['interfaces']:
                address = _address(interface)
                if address and address.network not in connected:connected.append(address.network)
            valid = []
            for value in config['networks']:
                prefix = value if routing['protocol'] == 'eigrp' else value['prefix']
                if ip.IPv4Network(prefix) in connected:valid.append(value)
            if not valid and connected:
                valid = [str(net) for net in connected] if routing['protocol'] == 'eigrp' else [{'prefix': str(net), 'area': 0} for net in connected]
            config['networks'] = valid
            names = {i['name'] for i in device['interfaces']}
            config['passive_interfaces'] = [name for name in config.get('passive_interfaces', []) if name in names]


def _reconcile_adjacency_checks(network, repairs):
    if not any(c['kind'] == 'adjacency' for c in network['verification']):return
    checks = {(c['device'], c['protocol']): c for c in network['verification'] if c['kind'] == 'adjacency'}
    expected = {}
    for routing in network['routing']:
        protocol = routing['protocol']
        for name in routing['devices']:
            neighbors = []
            for link in network['links']:
                left, right = link['endpoints']
                if left['device'] != name and right['device'] != name:continue
                other = right if left['device'] == name else left
                if network['devices'][other['device']]['role'] != 'router' or other['device'] not in routing['devices']:continue
                local = next((e for e in (left, right) if e['device'] == name), None)
                local_device = network['devices'][name]
                interface = next((i for i in local_device['interfaces'] if i['name'] == local['interface']), None)
                peer_interface = next((i for i in network['devices'][other['device']]['interfaces'] if i['name'] == other['interface']), None)
                if not interface or not peer_interface or interface['mode'] != 'routed':continue
                if protocol == 'eigrp':
                    address = _address(peer_interface)
                    if address:neighbors.append(str(address.ip))
                else:
                    router_id = routing['devices'][other['device']].get('router_id')
                    if router_id:neighbors.append(router_id)
            expected[name, protocol] = sorted(set(neighbors))
    for key, neighbors in expected.items():
        if key in checks:
            if neighbors:checks[key]['expected_neighbors'] = neighbors
            else:checks[key]['expected_neighbors'] = []
        elif neighbors:
            name, protocol = key;check_id = 'neighbors_' + name
            if any(c['id'] == check_id for c in network['verification']):check_id += '_' + protocol
            check = {'id': check_id, 'kind': 'adjacency', 'device': name, 'protocol': protocol,
                     'expected_neighbors': neighbors}
            network['verification'].append(check);checks[key] = check
    remove = {c['id'] for key, c in checks.items() if key in expected and not c['expected_neighbors']}
    network['verification'] = [c for c in network['verification'] if c['id'] not in remove]
    network['performance']['adjacency_checks'] = [c['id'] for c in network['verification'] if c['kind'] == 'adjacency']
    repairs.append('Reconciled routing adjacency checks with the repaired physical topology.')


def _derive_vlan_membership(network):
    for vlan in network['vlans']:
        vlan_id = int(vlan['id']);members = []
        for name, device in network['devices'].items():
            if device['role'] != 'switch':continue
            if any((i['mode'] in {'access', 'svi'} and int(i['vlan']) == vlan_id) or
                   (i['mode'] == 'trunk' and vlan_id in i['allowed_vlans']) for i in device['interfaces']):
                members.append(name)
        vlan['devices'] = members


def _sort_links(network):
    interfaces = _interfaces(network)
    indexed = list(enumerate(network['links']))
    def score(item):
        index, link = item;left, right = [(e['device'], e['interface']) for e in link['endpoints']]
        return -_compatibility(network, left, right, interfaces[left], interfaces[right]), index
    network['links'] = [link for _, link in sorted(indexed, key=score)]


def canonicalize(network):
    network = deepcopy(network);repairs = []
    interfaces = _interfaces(network)
    physical = {key: value for key, value in interfaces.items() if _physical(value)}
    _canonical_cables(network, physical, repairs)
    _merge_duplicate_layer3(network, repairs)
    _reserve_router_ports(network, interfaces, repairs)
    _attach_isolated_routers(network, repairs)
    if repairs:
        _prune_stale_routing(network)
        _reconcile_adjacency_checks(network, repairs)
    _derive_vlan_membership(network)
    _sort_links(network)
    return network, repairs
