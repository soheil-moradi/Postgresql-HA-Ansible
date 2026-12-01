"""Fail-closed planning for the existing three-node lab recovery slice."""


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


class FilterModule:
    def filters(self):
        return {'reconcile_recovery_plan': recovery_plan}
