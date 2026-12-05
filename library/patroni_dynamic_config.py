#!/usr/bin/python
"""Converge only the owned subset of Patroni DCS via its REST API.

Pure comparison/HTTP helpers are importable without Ansible for offline tests.
"""
import base64
import json
import ssl
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def subset_matches(actual, desired):
    if isinstance(desired, dict):
        return isinstance(actual, dict) and all(
            key in actual and subset_matches(actual[key], value)
            for key, value in desired.items()
        )
    return actual == desired and (isinstance(actual, bool) == isinstance(desired, bool))


def request_config(url, user, password, method='GET', desired=None, timeout=15, ca_file=None):
    if not url.startswith(('http://', 'https://')):
        raise ValueError('Patroni URL must use HTTP or HTTPS')
    auth = base64.b64encode((user + ':' + password).encode()).decode()
    data = None if desired is None else json.dumps(desired).encode()
    req = Request(url.rstrip('/') + '/config', data=data, method=method,
                  headers={'Authorization': 'Basic ' + auth, 'Content-Type': 'application/json'})
    context = ssl.create_default_context(cafile=ca_file)
    with urlopen(req, timeout=timeout, context=context) as response:
        result = json.load(response)
    if not isinstance(result, dict):
        raise ValueError('Patroni returned a non-object configuration')
    return result



class ConfigGuardError(ValueError):
    """Safe diagnostic for a locally detected convergence precondition."""


def _hba(config):
    """Require the exact ordered dynamic list, never infer it from bootstrap."""
    pg = config.get('postgresql') if isinstance(config, dict) else None
    rules = pg.get('pg_hba') if isinstance(pg, dict) else None
    if not isinstance(rules, list) or not rules or any(not isinstance(r, str) or not r.strip() or any(c in r for c in ('\n', '\r', '\0')) for r in rules):
        raise ConfigGuardError('Missing or invalid explicit dynamic HBA rule list')
    return rules


def converge_config(call, desired, expected_pg_hba=None, exclusive_writer_verified=False,
                    check_mode=False):
    """Converge a subset or one guarded HBA stage.

    Patroni's config API does not expose a documented compare-and-swap token.
    Guarded use requires enforced external single-writer ownership and an
    independently verified transition preimage. GETs narrow but cannot close
    the race with an unrelated writer. No automatic rollback or retry of PATCH.
    """
    guarded = expected_pg_hba is not None
    if guarded:
        if exclusive_writer_verified is not True:
            raise ConfigGuardError('Guarded HBA write requires verified exclusive writer ownership')
        if not isinstance(desired, dict) or set(desired) != {'postgresql'} or not isinstance(desired['postgresql'], dict) or set(desired['postgresql']) != {'pg_hba'}:
            raise ConfigGuardError('Guarded HBA stage must not change unrelated configuration')
        before = _hba({'postgresql': {'pg_hba': expected_pg_hba}})
        after = _hba(desired)
        current = _hba(call())
        if current == after:
            return False
        if current != before:
            raise ConfigGuardError('Dynamic HBA differs from both recorded preimage and target; no write attempted')
        if check_mode:
            return True
        if _hba(call()) != before:
            raise ConfigGuardError('Dynamic HBA changed during pre-write checks; no write attempted')
        call('PATCH', desired)
        if _hba(call()) != after:
            raise ConfigGuardError('Dynamic HBA readback mismatch; outcome uncertain, re-observe before proceeding')
        return True
    current = call()
    changed = not subset_matches(current, desired)
    if changed and not check_mode:
        call('PATCH', desired)
        if not subset_matches(call(), desired):
            raise ConfigGuardError('DCS readback differs from desired subset; investigate concurrent configuration changes')
    return changed

def main():
    from ansible.module_utils.basic import AnsibleModule
    module = AnsibleModule(argument_spec=dict(
        url=dict(type='str', required=True), username=dict(type='str', required=True),
        password=dict(type='str', required=True, no_log=True),
        desired=dict(type='dict', required=True), timeout=dict(type='int', default=15),
        ca_file=dict(type='path', default=None),
        expected_pg_hba=dict(type='list', elements='raw', default=None),
        exclusive_writer_verified=dict(type='bool', default=False),
    ), supports_check_mode=True)
    p = module.params
    def call(method='GET', data=None):
        return request_config(p['url'], p['username'], p['password'], method, data,
                              p['timeout'], p['ca_file'])
    try:
        changed = converge_config(call, p['desired'], p['expected_pg_hba'],
                                  p['exclusive_writer_verified'], module.check_mode)
        module.exit_json(changed=changed, managed_keys=sorted(p['desired']),
                         msg='Desired subset converged; PostgreSQL restart, if needed, remains a separate rolling operation.')
    except HTTPError as exc:
        module.fail_json(msg='Patroni config API returned HTTP %s; no successful convergence was verified.' % exc.code)
    except ConfigGuardError as exc:
        module.fail_json(msg=str(exc))
    except (URLError, ValueError, OSError):
        module.fail_json(msg='Patroni config API request or readback failed; outcome may be uncertain. Re-observe before retrying.')


if __name__ == '__main__':
    main()
