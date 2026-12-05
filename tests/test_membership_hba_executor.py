"""Read-only membership planning and guarded DCS HBA API regression tests.

The HTTP fixture emulates the config API, not a running Patroni/PostgreSQL cluster.
"""
import copy
import importlib.util
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
import unittest
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]


def load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


P = load('planner', 'playbooks/filter_plugins/reconcile.py')
D = load('dynamic', 'library/patroni_dynamic_config.py')
VIP = '192.0.2.100'


def topology(pg=3, etcd=3, lb=2):
    result = {}
    for role, prefix, count, start in [('postgresql', 'pg', pg, 10), ('etcd', 'kv', etcd, 30), ('load_balancer', 'lb', lb, 50)]:
        for i in range(count):
            result[f'{prefix}{i}'] = dict(address=f'192.0.2.{start+i}', postgresql=False, etcd=False, load_balancer=False)
            result[f'{prefix}{i}'][role] = True
    return result


def receipt(nodes):
    return dict(state='complete', scope='test', topology=nodes, vip=VIP, etcd_cluster_id='a123', postgresql_system_id='12345678901234567890')


def rules(nodes, tls=False):
    return P.membership_hba_rules(nodes, 'replicator', 'rewind_user', tls)


def config(hba):
    return {'ttl': 30, 'postgresql': {'parameters': {'ssl': 'on'}, 'pg_hba': copy.deepcopy(hba)}}


class Planner(unittest.TestCase):
    def test_noop(self):
        nodes = topology()
        plan = P.role_transition_plan(receipt(nodes), 'test', nodes, VIP)
        self.assertEqual(plan['steps'], [])
        self.assertTrue(plan['execution_supported'])

    def test_pg_scale_out_independent_of_dcs(self):
        old = topology()
        plan = P.role_transition_plan(receipt(old), 'test', topology(pg=4), VIP)
        self.assertEqual(plan['roles']['postgresql']['add'], ['pg3'])
        self.assertEqual(plan['roles']['etcd']['add'], [])
        self.assertFalse(plan['execution_supported'])

    def test_scale_out_quorum(self):
        plan = P.role_transition_plan(receipt(topology()), 'test', topology(etcd=5), VIP)
        additions = [s for s in plan['steps'] if s['action'] == 'etcd_add_learner']
        promotions = [s for s in plan['steps'] if s['action'] == 'etcd_promote_verified_learner']
        self.assertEqual([(s['voters'], s['quorum']) for s in additions], [(3, 2), (4, 3)])
        self.assertEqual([(s['voters'], s['quorum']) for s in promotions], [(4, 3), (5, 3)])

    def test_scale_in_quorum_and_retired_address(self):
        plan = P.role_transition_plan(receipt(topology(pg=5, etcd=5)), 'test', topology(), VIP)
        self.assertEqual(plan['retirement_addresses']['pg4'], '192.0.2.14')
        removals = [s for s in plan['steps'] if s['action'] == 'etcd_remove_fenced_voter']
        self.assertEqual([(s['voters'], s['quorum']) for s in removals], [(4, 3), (3, 2)])
        actions = [s['action'] for s in plan['steps']]
        self.assertLess(actions.index('postgresql_drain_switchover_if_primary_and_fence'), actions.index('revoke_retired_membership_hba'))
        self.assertLess(actions.index('converge_and_verify_dcs_client_endpoints'), actions.index('etcd_remove_fenced_voter'))

    def test_stable_plan_id(self):
        old, new = topology(), topology(pg=4)
        p1 = P.role_transition_plan(receipt(old), 'test', new, VIP)
        p2 = P.role_transition_plan(receipt(dict(reversed(list(old.items())))), 'test', dict(reversed(list(new.items()))), VIP)
        self.assertEqual(p1, p2)

    def test_reject_address_reuse(self):
        old = topology()
        new = copy.deepcopy(old)
        new['newpg'] = new.pop('pg2')
        with self.assertRaises(ValueError):
            P.role_transition_plan(receipt(old), 'test', new, VIP)

    def test_reject_invalid_receipts(self):
        for bad in [{'state':'pending'}, {'scope':'other'}, {'etcd_cluster_id':'0'}, {'postgresql_system_id':str(2**64)}, {'vip':'192.0.2.99'}]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                P.role_transition_plan(dict(receipt(topology()), **bad), 'test', topology(pg=4), VIP)

    def test_reject_ambiguous_inventory(self):
        for bad_ip in ['127.0.0.1', VIP, '192.0.2.11', '255.255.255.255']:
            nodes = topology()
            nodes['pg0']['address'] = bad_ip
            with self.subTest(bad_ip=bad_ip), self.assertRaises(ValueError):
                P.validate_role_map(nodes, VIP)

    def test_disjoint_lb_plan_remains_disabled(self):
        old = topology()
        new = {k:v for k,v in copy.deepcopy(old).items() if not v['load_balancer']}
        new['lb-new'] = dict(address='192.0.2.90', postgresql=False, etcd=False, load_balancer=True)
        plan = P.role_transition_plan(receipt(old), 'test', new, VIP)
        self.assertIn('controlled_lb_cutover_verify_exclusive_vip', [s['action'] for s in plan['steps']])
        self.assertFalse(plan['execution_supported'])

    def test_membership_hba_preserves_other_rules(self):
        old, new = topology(pg=4), topology(lb=3)
        before = ['local all all peer'] + rules(old) + ['host app app_user 198.51.100.0/24 scram-sha-256']
        original = list(before)
        p = P.membership_hba_transition(before, old, new, 'replicator', 'rewind_user')
        self.assertEqual(before, original)
        self.assertEqual(p['add'], ['host all all 192.0.2.52/32 scram-sha-256'])
        self.assertEqual(len(p['remove']), 3)
        self.assertEqual(p['prepare'][0], original[0])
        self.assertEqual(p['final'][-1], original[-1])
        self.assertTrue(set(rules(new)).issubset(p['final']))
        self.assertTrue(set(rules(old)).issubset(p['prepare']))
        self.assertTrue(all(r not in p['final'] for r in p['remove']))

    def test_tls_grants_stay_hostssl(self):
        old, new = topology(), topology(pg=4)
        p = P.membership_hba_transition(rules(old, True), old, new, 'replicator', 'rewind_user', True)
        self.assertTrue(all(r.startswith('hostssl ') for r in p['prepare']))

    def test_refuse_duplicate_missing_or_interleaved_owned_rules(self):
        old, new = topology(), topology(pg=4)
        r = rules(old)
        variants = [r+r[:1], r[1:], r[:1]+['local all all peer']+r[1:], r+['host replication replicator 192.0.2.13/32 scram-sha-256']]
        for v in variants:
            with self.subTest(v=v), self.assertRaises(ValueError):
                P.membership_hba_transition(v, old, new, 'replicator', 'rewind_user')

    def test_refuse_unsafe_service_role_names(self):
        for name in ('all', 'ALL', 'sameuser', 'foo,bar', 'foo\nbar', 'rewind_user'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                P.membership_hba_rules(topology(), name, 'rewind_user')


class FakePatroni:
    def __init__(self, before):
        self.state = config(before)
        self.methods = []
        self.gets = 0
        self.change_on_get = None
        self.fail_after_patch = False
        self.ignore_patch = False

    def __enter__(self):
        fixture = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def response(self, status=200):
                body = json.dumps(fixture.state).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def do_GET(self):
                fixture.methods.append('GET')
                if self.path != '/config' or self.headers.get('Authorization') != 'Basic YXBpOnRlc3Q=':
                    self.response(401)
                    return
                fixture.gets += 1
                if fixture.gets == fixture.change_on_get:
                    fixture.state['postgresql']['pg_hba'].append('local another another peer')
                self.response()
            def do_PATCH(self):
                fixture.methods.append('PATCH')
                if self.path != '/config' or self.headers.get('Authorization') != 'Basic YXBpOnRlc3Q=':
                    self.response(401)
                    return
                payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                if not fixture.ignore_patch:
                    fixture.state['postgresql']['pg_hba'] = payload['postgresql']['pg_hba']
                self.response(503 if fixture.fail_after_patch else 200)
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = Thread(target=self.server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(1)

    def call(self, method='GET', desired=None):
        return D.request_config(f'http://127.0.0.1:{self.server.server_port}', 'api', 'test', method, desired, timeout=2)


class HTTPExecutor(unittest.TestCase):
    def setUp(self):
        self.before = ['local all all peer'] + rules(topology())
        self.after = self.before + ['host all all 192.0.2.52/32 scram-sha-256']
        self.desired = {'postgresql': {'pg_hba': self.after}}

    def apply(self, api, **kwargs):
        return D.converge_config(api.call, self.desired, self.before, True, **kwargs)

    def test_http_prepare_readback_and_noop_retry(self):
        with FakePatroni(self.before) as api:
            self.assertTrue(self.apply(api))
            self.assertEqual(api.methods, ['GET','GET','PATCH','GET'])
            self.assertEqual(api.state['postgresql']['pg_hba'], self.after)
            self.assertEqual(api.state['postgresql']['parameters'], {'ssl':'on'})
            self.assertEqual(api.state['ttl'], 30)
            self.assertFalse(self.apply(api))
            self.assertEqual(api.methods.count('PATCH'), 1)

    def test_additive_then_final_stage_retains_unrelated_rules(self):
        old, new = topology(pg=4), topology(lb=3)
        before = ['local all all peer'] + rules(old) + ['host app app_user 198.51.100.0/24 scram-sha-256']
        plan = P.membership_hba_transition(before, old, new, 'replicator', 'rewind_user')
        with FakePatroni(before) as api:
            self.assertTrue(D.converge_config(api.call, {'postgresql':{'pg_hba':plan['prepare']}}, plan['before'], True))
            self.assertTrue(set(rules(old)).issubset(api.state['postgresql']['pg_hba']))
            self.assertTrue(D.converge_config(api.call, {'postgresql':{'pg_hba':plan['final']}}, plan['prepare'], True))
            self.assertEqual(api.state['postgresql']['pg_hba'], plan['final'])
            self.assertEqual(api.state['postgresql']['pg_hba'][-1], before[-1])
            self.assertFalse(D.converge_config(api.call, {'postgresql':{'pg_hba':plan['final']}}, plan['prepare'], True))
            self.assertEqual(api.methods.count('PATCH'), 2)

    def test_final_stage_refuses_unprepared_preimage(self):
        old, new = topology(pg=4), topology(lb=3)
        before = rules(old)
        plan = P.membership_hba_transition(before, old, new, 'replicator', 'rewind_user')
        with FakePatroni(before) as api:
            with self.assertRaisesRegex(ValueError, 'preimage'):
                D.converge_config(api.call, {'postgresql':{'pg_hba':plan['final']}}, plan['prepare'], True)
            self.assertEqual(api.methods, ['GET'])

    def test_check_mode_no_patch(self):
        with FakePatroni(self.before) as api:
            self.assertTrue(self.apply(api, check_mode=True))
            self.assertEqual(api.methods, ['GET'])

    def test_drift_before_write_no_patch(self):
        with FakePatroni(self.before + ['local other other peer']) as api:
            with self.assertRaisesRegex(ValueError, 'preimage'):
                self.apply(api)
            self.assertEqual(api.methods, ['GET'])

    def test_drift_between_observations_no_patch(self):
        with FakePatroni(self.before) as api:
            api.change_on_get = 2
            with self.assertRaisesRegex(ValueError, 'pre-write'):
                self.apply(api)
            self.assertEqual(api.methods, ['GET','GET'])

    def test_response_failure_after_write_does_not_repeat_patch(self):
        with FakePatroni(self.before) as api:
            api.fail_after_patch = True
            with self.assertRaises(HTTPError):
                self.apply(api)
            self.assertEqual(api.methods.count('PATCH'), 1)
            self.assertFalse(self.apply(api))
            self.assertEqual(api.methods.count('PATCH'), 1)

    def test_readback_mismatch_fails_no_blind_retry(self):
        with FakePatroni(self.before) as api:
            api.ignore_patch = True
            with self.assertRaisesRegex(ValueError, 'readback mismatch'):
                self.apply(api)
            self.assertEqual(api.methods.count('PATCH'), 1)

    def test_missing_dynamic_hba_does_not_bootstrap(self):
        with FakePatroni(self.before) as api:
            del api.state['postgresql']['pg_hba']
            with self.assertRaisesRegex(ValueError, 'explicit dynamic HBA'):
                self.apply(api)
            self.assertEqual(api.methods, ['GET'])

    def test_guard_requires_exclusive_writer(self):
        with FakePatroni(self.before) as api:
            with self.assertRaisesRegex(ValueError, 'exclusive writer'):
                D.converge_config(api.call, self.desired, self.before)
            self.assertEqual(api.methods, [])

    def test_guard_does_not_allow_other_config_mutations(self):
        with FakePatroni(self.before) as api:
            with self.assertRaisesRegex(ValueError, 'unrelated'):
                D.converge_config(api.call, dict(self.desired, ttl=99), self.before, True)
            self.assertEqual(api.methods, [])

    def test_legacy_subset_convergence_unchanged(self):
        with FakePatroni(self.before) as api:
            self.assertTrue(D.converge_config(api.call, self.desired))
            self.assertEqual(api.methods, ['GET','PATCH','GET'])


if __name__ == '__main__':
    unittest.main()
