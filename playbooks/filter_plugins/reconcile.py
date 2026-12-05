"""Read-only recovery and membership planning. No mutation authorization."""

import hashlib
import ipaddress
import json
import re


def recovery_plan(topology, addresses):
    if not isinstance(topology, list) or not isinstance(addresses, dict):
        raise ValueError('Invalid topology or inventory')
    seen = set()
    leaders = []
    for row in topology:
        name = row.get('Member')
        if name not in addresses or name in seen or row.get('Host') not in (addresses[name], addresses[name] + ':5432'):
            raise ValueError('Unexpected, duplicate or moved Patroni member')
        seen.add(name)
        if row.get('Role') == 'Leader' and row.get('State') == 'running':
            leaders.append(name)
        elif not (row.get('Role') == 'Replica' and row.get('State') == 'streaming'):
            raise ValueError('Unexpected Patroni member state; refusing automatic repair')
    missing = sorted(set(addresses) - seen)
    if len(leaders) != 1 or len(seen) < 2 or len(missing) > 1:
        raise ValueError('Recovery requires one leader and at least one streaming replica')
    return {'leader': leaders[0], 'missing': missing, 'healthy': sorted(seen)}


ROLE_NAMES = ('postgresql', 'etcd', 'load_balancer')


def _topology(topology):
    if not isinstance(topology, dict) or not topology:
        raise ValueError('Missing role topology')
    addresses = set()
    counts = dict.fromkeys(ROLE_NAMES, 0)
    for name, host in topology.items():
        if not isinstance(name, str) or name in ('localhost', 'all', 'ungrouped') or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*', name):
            raise ValueError('Invalid host name')
        if not isinstance(host, dict) or set(host) != {'address', *ROLE_NAMES}:
            raise ValueError('Invalid role declaration')
        address = host['address']
        if not isinstance(address, str):
            raise ValueError('Management IP must be a string')
        addr = ipaddress.IPv4Address(address)
        if addr in addresses or addr.is_unspecified or addr.is_loopback or addr.is_multicast or addr.is_link_local or addr == ipaddress.IPv4Address('255.255.255.255'):
            raise ValueError('Duplicate or unsuitable management IP')
        addresses.add(addr)
        if any(type(host[role]) is not bool for role in ROLE_NAMES) or not any(host[role] for role in ROLE_NAMES):
            raise ValueError('Invalid role flags')
        for role in ROLE_NAMES:
            counts[role] += host[role]
    if counts['postgresql'] < 3 or counts['etcd'] not in (3, 5) or counts['load_balancer'] < 1:
        raise ValueError('Unsupported qualification role counts')
    return addresses


def validate_role_map(topology, vip):
    addresses = _topology(topology)
    if not isinstance(vip, str):
        raise ValueError('VIP must be a string')
    addr = ipaddress.IPv4Address(vip)
    if addr in addresses or addr.is_unspecified or addr.is_loopback or addr.is_multicast or addr.is_link_local or addr == ipaddress.IPv4Address('255.255.255.255'):
        raise ValueError('VIP must be a separate suitable address')
    return True


def validate_receipt(receipt, scope, topology):
    if not isinstance(receipt, dict) or receipt.get('state') not in ('pending', 'complete'):
        raise ValueError('Invalid cluster receipt')
    if not isinstance(scope, str) or not scope or receipt.get('scope') != scope or receipt.get('topology') != topology:
        raise ValueError('Receipt scope or topology mismatch')
    for key, pattern, base in (('etcd_cluster_id', r'[0-9a-f]{1,16}', 16), ('postgresql_system_id', r'[0-9]{1,20}', 10)):
        value = receipt.get(key)
        if not isinstance(value, str) or not re.fullmatch(pattern, value) or not 0 < int(value, base) < 2**64:
            raise ValueError('Receipt missing a valid original cluster identity')
    return True


def membership_hba_rules(topology, replication_user, rewind_user, require_tls=False):
    """Calculate existing contract's exact source grants, never app privileges."""
    _topology(topology)
    for user in (replication_user, rewind_user):
        if not isinstance(user, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', user) or user.lower() in ('all', 'sameuser', 'samerole', 'samegroup', 'replication'):
            raise ValueError('Unsupported membership username')
    if replication_user == rewind_user or type(require_tls) is not bool:
        raise ValueError('Independent service identities and explicit transport policy required')
    kind = 'hostssl' if require_tls else 'host'
    rules = []
    for host in sorted(topology):
        node = topology[host]
        address = node['address'] + '/32'
        if node['postgresql']:
            rules.extend([f'{kind} replication {replication_user} {address} scram-sha-256',
                          f'{kind} all {rewind_user} {address} scram-sha-256'])
        if node['postgresql'] or node['load_balancer']:
            rules.append(f'{kind} all all {address} scram-sha-256')
    return list(dict.fromkeys(rules))


def membership_hba_transition(current, previous, desired, replication_user, rewind_user, require_tls=False):
    """Return additive/final lists; caller must prove old block ownership and policy.

    The generated all/all source grants follow the approved existing proxy contract.
    An authorized operator must review overlap/shadowing of unrelated access rules.
    """
    if not isinstance(current, list) or any(not isinstance(r, str) or not r.strip() or any(c in r for c in ('\n', '\r', '\0')) for r in current):
        raise ValueError('Expected one HBA rule per ordered list item')
    old = membership_hba_rules(previous, replication_user, rewind_user, require_tls)
    new = membership_hba_rules(desired, replication_user, rewind_user, require_tls)
    normalized = [' '.join(r.split()) for r in current]
    if any(normalized.count(r) != 1 for r in old):
        raise ValueError('Missing or ambiguous original membership grant')
    indices = [i for i, r in enumerate(normalized) if r in old]
    if indices != list(range(indices[0], indices[-1] + 1)):
        raise ValueError('Original membership grants are not one contiguous block')
    additions = [r for r in new if r not in old]
    removals = [r for r in old if r not in new]
    if any(r in normalized for r in additions):
        raise ValueError('New membership grant already exists outside the owned block')
    prepare = current[:indices[-1] + 1] + additions + current[indices[-1] + 1:]
    final = [r for r in prepare if ' '.join(r.split()) not in removals]
    return {'before': list(current), 'add': additions, 'remove': removals, 'prepare': prepare, 'final': final}


def role_transition_plan(receipt, scope, desired, vip):
    """Calculate deterministic topology difference, not live execution permission."""
    if not isinstance(receipt, dict) or receipt.get('state') != 'complete':
        raise ValueError('Complete receipt required for a new membership transaction')
    previous = receipt.get('topology')
    validate_receipt(receipt, scope, previous)
    validate_role_map(previous, vip)
    validate_role_map(desired, vip)
    if receipt.get('vip') != vip:
        raise ValueError('Recorded VIP missing or changed')
    prior_by_address = {node['address']: name for name, node in previous.items()}
    for name, node in desired.items():
        if name in previous and previous[name]['address'] != node['address']:
            raise ValueError('Existing host address changed')
        if node['address'] in prior_by_address and prior_by_address[node['address']] != name:
            raise ValueError('Address reassignment requires a distinct identity transaction')
    delta = {}
    for role in ROLE_NAMES:
        old = {name for name, node in previous.items() if node[role]}
        new = {name for name, node in desired.items() if node[role]}
        delta[role] = {'add': sorted(new-old), 'remove': sorted(old-new), 'retain': sorted(old & new)}
        if role != 'load_balancer' and not old & new:
            raise ValueError('Full data or DCS role migration requires a separate qualified transaction')
    material = {'scope': scope, 'vip': vip, 'previous': previous, 'desired': desired,
                'etcd_cluster_id': receipt['etcd_cluster_id'], 'postgresql_system_id': receipt['postgresql_system_id']}
    plan_id = hashlib.sha256(json.dumps(material, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    steps = []
    def step(action, **kwargs):
        steps.append({'id': len(steps)+1, 'action': action, **kwargs})
    if any(d['add'] or d['remove'] for d in delta.values()):
        step('observe_and_verify_original_cluster')
        step('preflight_new_roles_and_retirement_targets')
        step('prepare_additive_membership_hba')
        voters = {name for name, node in previous.items() if node['etcd']}
        for name in delta['etcd']['add']:
            step('etcd_add_learner', host=name, voters=len(voters), quorum=len(voters)//2+1)
            voters.add(name)
            step('etcd_promote_verified_learner', host=name, voters=len(voters), quorum=len(voters)//2+1)
        for name in delta['postgresql']['add']:
            step('postgresql_join_and_verify_replica', host=name)
        step('stage_and_verify_lb_backends')
        if delta['load_balancer']['add'] or delta['load_balancer']['remove']:
            step('controlled_lb_cutover_verify_exclusive_vip')
        for name in delta['postgresql']['remove']:
            step('postgresql_drain_switchover_if_primary_and_fence', host=name)
        if delta['etcd']['add'] or delta['etcd']['remove']:
            step('converge_and_verify_dcs_client_endpoints')
        for name in delta['etcd']['remove']:
            voters.remove(name)
            step('etcd_remove_fenced_voter', host=name, voters=len(voters), quorum=len(voters)//2+1)
        for name in delta['load_balancer']['remove']:
            step('retire_old_lb_after_exclusive_vip_verification', host=name)
        step('revoke_retired_membership_hba')
        step('verify_all_roles_and_commit_receipt')
    plan = {'plan_id': plan_id, 'roles': delta, 'steps': steps,
            'retirement_addresses': {name: previous[name]['address'] for name in sorted(previous)
                                     if any(name in d['remove'] for d in delta.values())},
            'execution_supported': not bool(steps)}
    plan['plan_hash'] = hashlib.sha256(
        json.dumps(plan, sort_keys=True, separators=(',', ':')).encode()
    ).hexdigest()
    return plan


def cluster_hex_id(value):
    if type(value) is not int or not 0 < value < 2**64:
        raise ValueError('Invalid uint64 cluster identity')
    return format(value, 'x')


class FilterModule:
    def filters(self):
        return {'reconcile_recovery_plan': recovery_plan,
                'reconcile_cluster_hex_id': cluster_hex_id,
                'reconcile_validate_role_map': validate_role_map,
                'reconcile_validate_receipt': validate_receipt,
                'reconcile_role_transition_plan': role_transition_plan,
                'reconcile_membership_hba_rules': membership_hba_rules,
                'reconcile_membership_hba_transition': membership_hba_transition}
