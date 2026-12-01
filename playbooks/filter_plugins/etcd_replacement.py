"""Fail-closed classification of a three-voter etcd lab replacement.

Only observed peer URLs and exact uint64 member IDs authorize a transition.
This module never talks to etcd or modifies host state.
"""
import re
from ipaddress import IPv4Address


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _hex_id(value):
    _require(type(value) is int and 0 < value < 2**64, 'Invalid uint64 etcd ID')
    return format(value, 'x')


def replacement_state(membership, statuses, hosts, target, old_id):
    """Validate the two surviving endpoints and classify the target slot.

    hosts maps inventory names to management IPv4 addresses. statuses is
    endpoint status JSON for exactly the two survivors, NOT the learner.
    """
    _require(len(hosts) == 3 and target in hosts, 'Expected exactly three inventory members')
    _require(all(re.fullmatch(r'[A-Za-z0-9_.-]+', n) for n in hosts), 'Unsafe member name')
    addresses = {name: str(IPv4Address(ip)) for name, ip in hosts.items()}
    _require(len(set(addresses.values())) == 3, 'Duplicate management addresses')
    _require(isinstance(old_id, str) and re.fullmatch(r'[0-9a-f]{1,16}', old_id) is not None
             and int(old_id, 16) != 0, 'Specify the original member ID in lowercase hexadecimal')
    old_id = format(int(old_id, 16), 'x')
    peers = {name: f'http://{ip}:2380' for name, ip in addresses.items()}
    clients = {name: f'http://{ip}:2379' for name, ip in addresses.items()}
    cluster_id = _hex_id(membership['header']['cluster_id'])
    members = membership['members']
    _require(len(members) in (2, 3), 'Unexpected member count')
    by_peer = {}
    ids = set()
    for member in members:
        urls = member.get('peerURLs', [])
        member_id = _hex_id(member['ID'])
        _require(len(urls) == 1 and urls[0] in peers.values(), 'Foreign or ambiguous peer URL')
        _require(urls[0] not in by_peer and member_id not in ids, 'Duplicate peer or member ID')
        by_peer[urls[0]] = member
        ids.add(member_id)
    survivors = sorted(set(hosts) - {target})
    expected_status = {}
    for name in survivors:
        _require(peers[name] in by_peer, 'Missing surviving member')
        m = by_peer[peers[name]]
        _require(m.get('name') == name and not m.get('isLearner', False)
                 and m.get('clientURLs') == [clients[name]], 'Survivor identity mismatch')
        _require(_hex_id(m['ID']) != old_id, 'Original ID belongs to a survivor')
        expected_status[clients[name]] = _hex_id(m['ID'])
    _require(len(statuses) == 2, 'Expected both surviving endpoints')
    _require({s['Endpoint'] for s in statuses} == set(expected_status), 'Unexpected status endpoint')
    leaders = set()
    versions = set()
    for row in statuses:
        s = row['Status']
        h = s['header']
        _require(_hex_id(h['cluster_id']) == cluster_id, 'Cluster ID mismatch')
        _require(_hex_id(h['member_id']) == expected_status[row['Endpoint']], 'Survivor endpoint ID mismatch')
        _require(not row.get('Error') and not s.get('errors') and not s.get('isLearner', False), 'Unhealthy survivor status')
        leaders.add(_hex_id(s['leader']))
        versions.add(s['version'])
    _require(len(leaders) == 1, 'No agreed elected leader')
    _require(len(versions) == 1 and re.fullmatch(r'3\.4\.\d+', next(iter(versions))), 'Only matching etcd 3.4.x is supported')
    m = by_peer.get(peers[target])
    new_id = ''
    if m is None:
        state = 'removed'
    elif _hex_id(m['ID']) == old_id:
        _require(m.get('name') == target and not m.get('isLearner', False)
                 and m.get('clientURLs') == [clients[target]], 'Original target identity mismatch')
        state = 'replace'
    else:
        new_id = _hex_id(m['ID'])
        if m.get('isLearner', False):
            _require(m.get('name', '') in ('', target) and m.get('clientURLs', []) in ([], [clients[target]]), 'Unexpected learner identity')
            state = 'learner'
        else:
            _require(m.get('name') == target and m.get('clientURLs') == [clients[target]], 'Unexpected replacement voter identity')
            state = 'complete'
    allowed_leaders = set(expected_status.values())
    if state == 'complete':
        allowed_leaders.add(new_id)
    _require(leaders <= allowed_leaders, 'Leader is not an eligible voting member')
    return {'state': state, 'cluster_id': cluster_id, 'member_id': new_id,
            'old_id': old_id, 'version': next(iter(versions)), 'peer_url': peers[target],
            'survivor_ids': expected_status, 'initial_cluster': ','.join(f'{n}={peers[n]}' for n in sorted(peers))}


def verify_replacement_endpoint(statuses, plan, endpoint, voter=False):
    """Require the replacement's local server to match the observed membership."""
    _require(len(statuses) == 1 and statuses[0]['Endpoint'] == endpoint, 'Unexpected replacement endpoint')
    row = statuses[0]
    s = row['Status']
    _require(_hex_id(s['header']['cluster_id']) == plan['cluster_id'], 'Replacement cluster ID mismatch')
    _require(_hex_id(s['header']['member_id']) == plan['member_id'], 'Replacement member ID mismatch')
    _require(not row.get('Error') and not s.get('errors'), 'Replacement status reports errors')
    _require(s['version'] == plan['version'], 'Replacement version mismatch')
    if voter:
        _require(not s.get('isLearner', False), 'Replacement still a learner')
    return True


class FilterModule:
    def filters(self):
        return {'etcd_replacement_state': replacement_state,
                'etcd_verify_replacement_endpoint': verify_replacement_endpoint}
