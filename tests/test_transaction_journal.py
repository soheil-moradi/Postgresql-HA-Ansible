"""Durable, controller-local transaction journal state-machine tests.

These tests validate local state transitions only; they do not perform live
etcd, Patroni, PostgreSQL, HAProxy or Keepalived operations.
"""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from test_membership_hba_executor import P, VIP, topology

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    'lifecycle_state_transaction', ROOT / 'playbooks/action_plugins/lifecycle_state.py'
)
STATE = importlib.util.module_from_spec(spec)
spec.loader.exec_module(STATE)

IDENTITY = {'etcd_cluster_id': 'fedcba9876543210', 'postgresql_system_id': '18446744073709551615'}


def context(nodes=None):
    return {
        'scope': 'test', 'namespace': '/service/', 'vip': VIP,
        'topology': nodes or topology(), 'read_vip': None, 'read_lag_bytes': None,
    }


def owner(pid):
    return {'pid': pid, 'start': str(pid + 100), 'boot': 'test-boot'}


def make_plan(old, new):
    receipt = {
        'state': 'complete', 'scope': 'test', 'topology': old, 'vip': VIP,
        'etcd_cluster_id': IDENTITY['etcd_cluster_id'],
        'postgresql_system_id': IDENTITY['postgresql_system_id'],
    }
    return P.role_transition_plan(receipt, 'test', new, VIP)


def step_evidence(step_id, applied=True):
    precondition = {'step': step_id, 'state': 'before'}
    expected = {'step': step_id, 'state': 'after'}
    observed = expected if applied else precondition
    return {
        'observer': 'offline-state-machine-test',
        'identity': IDENTITY,
        'precondition': precondition,
        'expected': expected,
        'observed': observed,
    }


def commit_evidence(nodes):
    return {
        'observer': 'offline-final-verification-fixture',
        'identity': IDENTITY,
        'expected_topology': nodes,
        'observed_topology': copy.deepcopy(nodes),
        'checks': {'etcd-membership': True, 'postgresql-membership': True, 'endpoint-ownership': True},
    }


class TransactionJournalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'state'
        self.old = topology()
        self.new = topology(pg=4)
        self.old_context = context(self.old)
        self.new_context = context(self.new)
        self.first = STATE.Store(self.path, self.old_context, owner(100), live=lambda _: False)
        self.first.run('acquire')
        self.first.run('pin', IDENTITY)
        self.first.run('complete', IDENTITY)
        self.first.run('release')
        self.store = STATE.Store(self.path, self.new_context, owner(200), live=lambda _: False)
        self.store.run('acquire')
        self.plan = make_plan(self.old, self.new)

    def begin(self):
        changed, _ = self.store.run('transaction_begin', plan=self.plan)
        self.assertTrue(changed)
        return self.store.active_transaction()

    def test_begin_persists_immutable_plan_and_is_idempotent(self):
        journal = self.begin()
        self.assertEqual(journal['state'], 'prepared')
        self.assertEqual(journal['plan_id'], self.plan['plan_id'])
        self.assertEqual(journal['previous_context'], self.old_context)
        self.assertEqual(journal['desired_context'], self.new_context)
        self.assertEqual(len(journal['steps']), len(self.plan['steps']))
        changed, _ = self.store.run('transaction_begin', plan=self.plan)
        self.assertFalse(changed)
        self.assertEqual(self.store.active_transaction()['plan_hash'], journal['plan_hash'])

    def test_plan_must_match_pinned_identity_and_exact_inventory(self):
        self.begin()
        bad = copy.deepcopy(self.plan)
        bad['steps'][0]['action'] = 'different_action'
        with self.assertRaises(STATE.StateError):
            self.store.run('transaction_begin', plan=bad)
        bad = copy.deepcopy(self.plan)
        bad['roles']['postgresql']['add'] = []
        content = {key: value for key, value in bad.items() if key != 'plan_hash'}
        bad['plan_hash'] = hashlib.sha256(json.dumps(content, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        with self.assertRaises(STATE.StateError):
            self.store.run('transaction_begin', plan=bad)

    def test_plan_and_evidence_reject_credential_fields(self):
        bad = copy.deepcopy(self.plan)
        bad['steps'][0]['password'] = 'must-not-be-persisted'
        content = {key: value for key, value in bad.items() if key != 'plan_hash'}
        bad['plan_hash'] = hashlib.sha256(json.dumps(content, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        with self.assertRaises(STATE.StateError):
            self.store.run('transaction_begin', plan=bad)
        self.begin()
        self.store.run('transaction_start_step', step_id=1)
        evidence = step_evidence(1)
        evidence['api_token'] = 'must-not-be-persisted'
        with self.assertRaises(STATE.StateError):
            self.store.run('transaction_verify_step', step_id=1, evidence=evidence)

    def test_step_order_and_exact_observation_are_required(self):
        self.begin()
        with self.assertRaises(STATE.StateError):
            self.store.run('transaction_start_step', step_id=2)
        self.store.run('transaction_start_step', step_id=1)
        bad = step_evidence(1)
        bad['observed'] = {'step': 1, 'state': 'different'}
        with self.assertRaises(STATE.StateError):
            self.store.run('transaction_verify_step', step_id=1, evidence=bad)
        self.store.run('transaction_verify_step', step_id=1, evidence=step_evidence(1))
        self.store.run('transaction_start_step', step_id=2)
        self.assertEqual(self.store.active_transaction()['steps'][1]['status'], 'running')

    def test_new_controller_marks_interrupted_step_uncertain(self):
        self.begin()
        self.store.run('transaction_start_step', step_id=1)
        resumed = STATE.Store(self.path, self.new_context, owner(300), live=lambda _: False)
        resumed.run('acquire')
        journal = resumed.active_transaction()
        self.assertEqual(journal['state'], 'needs_reconciliation')
        self.assertEqual(journal['steps'][0]['status'], 'uncertain')
        with self.assertRaises(STATE.StateError):
            resumed.run('transaction_start_step', step_id=1)

    def test_interrupted_step_can_be_retried_only_after_exact_precondition_observed(self):
        self.begin()
        self.store.run('transaction_start_step', step_id=1)
        resumed = STATE.Store(self.path, self.new_context, owner(301), live=lambda _: False)
        resumed.run('acquire')
        with self.assertRaises(STATE.StateError):
            resumed.run('transaction_resolve_step', step_id=1, resolution='not_applied', evidence=step_evidence(1))
        resumed.run('transaction_resolve_step', step_id=1, resolution='not_applied', evidence=step_evidence(1, applied=False))
        self.assertEqual(resumed.active_transaction()['steps'][0]['status'], 'pending')
        resumed.run('transaction_start_step', step_id=1)
        resumed.run('transaction_verify_step', step_id=1, evidence=step_evidence(1))
        self.assertEqual(resumed.active_transaction()['steps'][0]['status'], 'verified')

    def test_interrupted_step_can_be_resolved_as_applied(self):
        self.begin()
        self.store.run('transaction_start_step', step_id=1)
        resumed = STATE.Store(self.path, self.new_context, owner(302), live=lambda _: False)
        resumed.run('acquire')
        resumed.run('transaction_resolve_step', step_id=1, resolution='applied', evidence=step_evidence(1))
        self.assertEqual(resumed.active_transaction()['steps'][0]['status'], 'verified')

    def test_unknown_partial_state_remains_blocked(self):
        self.begin()
        self.store.run('transaction_start_step', step_id=1)
        resumed = STATE.Store(self.path, self.new_context, owner(303), live=lambda _: False)
        resumed.run('acquire')
        evidence = step_evidence(1)
        evidence['observed'] = {'step': 1, 'state': 'partial'}
        resumed.run('transaction_resolve_step', step_id=1, resolution='unknown', evidence=evidence)
        with self.assertRaises(STATE.StateError):
            resumed.run('transaction_start_step', step_id=1)
        self.assertEqual(resumed.active_transaction()['state'], 'needs_reconciliation')

    def test_active_transaction_rejects_inventory_reversion(self):
        self.begin()
        reverted = STATE.Store(self.path, self.old_context, owner(304), live=lambda _: False)
        with self.assertRaises(STATE.StateError):
            reverted.run('acquire')

    def test_lease_cannot_be_released_while_step_is_running(self):
        self.begin()
        self.store.run('transaction_start_step', step_id=1)
        with self.assertRaises(STATE.StateError):
            self.store.run('release')

    def test_commit_requires_every_step_verified_and_exact_final_topology(self):
        self.begin()
        with self.assertRaises(STATE.StateError):
            self.store.run('transaction_commit', evidence=commit_evidence(self.new))
        for step in self.plan['steps']:
            self.store.run('transaction_start_step', step_id=step['id'])
            self.store.run('transaction_verify_step', step_id=step['id'], evidence=step_evidence(step['id']))
        bad = commit_evidence(self.new)
        bad['observed_topology'] = self.old
        with self.assertRaises(STATE.StateError):
            self.store.run('transaction_commit', evidence=bad)
        changed, receipt = self.store.run('transaction_commit', evidence=commit_evidence(self.new))
        self.assertTrue(changed)
        self.assertEqual(receipt['context'], self.new_context)
        self.assertEqual(self.store.active_transaction()['state'], 'committed')

    def test_committed_transaction_and_receipt_are_idempotent(self):
        self.begin()
        for step in self.plan['steps']:
            self.store.run('transaction_start_step', step_id=step['id'])
            self.store.run('transaction_verify_step', step_id=step['id'], evidence=step_evidence(step['id']))
        self.store.run('transaction_commit', evidence=commit_evidence(self.new))
        changed, receipt = self.store.run('transaction_commit', evidence=commit_evidence(self.new))
        self.assertFalse(changed)
        self.assertEqual(receipt['context'], self.new_context)
        self.assertEqual(self.store.active_transaction()['state'], 'committed')

    def test_receipt_is_not_updated_before_commit(self):
        self.begin()
        receipt = json.loads(self.first.receipt.read_text())
        self.assertEqual(receipt['context'], self.old_context)

    def test_journal_tampering_is_detected(self):
        self.begin()
        journal = self.store.active_transaction()
        path = self.store._journal_path(journal['plan_id'], journal['transaction_id'])
        journal['plan']['steps'][0]['action'] = 'tampered_action'
        path.write_text(json.dumps(journal))
        path.chmod(0o600)
        with self.assertRaises(STATE.StateError):
            self.store.active_transaction()

    def test_symlink_journal_is_refused(self):
        journal = self.begin()
        path = self.store._journal_path(journal['plan_id'], journal['transaction_id'])
        path.unlink()
        outside = Path(self.tmp.name) / 'outside'
        outside.write_text('{}')
        path.symlink_to(outside)
        with self.assertRaises(OSError):
            self.store.active_transaction()
        self.assertEqual(outside.read_text(), '{}')

    def test_mutable_step_evidence_tampering_is_detected(self):
        journal = self.begin()
        path = self.store._journal_path(journal['plan_id'], journal['transaction_id'])
        journal['steps'][0]['attempts'] = 99
        path.write_text(json.dumps(journal))
        path.chmod(0o600)
        with self.assertRaises(STATE.StateError):
            self.store.active_transaction()

    def test_orphan_journal_is_reattached_after_pointer_write_interruption(self):
        journal = self.begin()
        self.store.active_transaction_file.unlink()
        resumed = STATE.Store(self.path, self.new_context, owner(350), live=lambda _: False)
        resumed.run('acquire')
        self.assertEqual(resumed.active_transaction()['plan_id'], journal['plan_id'])
        self.assertTrue(resumed.active_transaction_file.exists())

    def test_ready_to_commit_recovers_crash_before_receipt_write(self):
        self.begin()
        for step in self.plan['steps']:
            self.store.run('transaction_start_step', step_id=step['id'])
            self.store.run('transaction_verify_step', step_id=step['id'], evidence=step_evidence(step['id']))
        journal = self.store.active_transaction()
        journal['state'] = 'ready_to_commit'
        journal['commit_evidence'] = commit_evidence(self.new)
        self.store._write_journal(journal)
        resumed = STATE.Store(self.path, self.new_context, owner(501), live=lambda _: False)
        _, receipt = resumed.run('acquire')
        self.assertEqual(receipt['context'], self.new_context)
        self.assertEqual(resumed.active_transaction()['state'], 'committed')

    def test_ready_to_commit_recovers_crash_after_receipt_write(self):
        self.begin()
        for step in self.plan['steps']:
            self.store.run('transaction_start_step', step_id=step['id'])
            self.store.run('transaction_verify_step', step_id=step['id'], evidence=step_evidence(step['id']))
        journal = self.store.active_transaction()
        journal['state'] = 'ready_to_commit'
        journal['commit_evidence'] = commit_evidence(self.new)
        self.store._write_journal(journal)
        target = {'schema': 1, 'context': self.new_context, 'state': 'complete',
                  'identity': IDENTITY, 'intent': 'existing'}
        STATE._write(self.first.receipt, target)
        resumed = STATE.Store(self.path, self.new_context, owner(502), live=lambda _: False)
        _, receipt = resumed.run('acquire')
        self.assertEqual(receipt, target)
        self.assertEqual(resumed.active_transaction()['state'], 'committed')

    def test_committed_receipt_allows_a_second_distinct_transaction(self):
        self.begin()
        for step in self.plan['steps']:
            self.store.run('transaction_start_step', step_id=step['id'])
            self.store.run('transaction_verify_step', step_id=step['id'], evidence=step_evidence(step['id']))
        self.store.run('transaction_commit', evidence=commit_evidence(self.new))
        next_topology = topology(pg=5)
        next_store = STATE.Store(self.path, context(next_topology), owner(400), live=lambda _: False)
        next_store.run('acquire')
        next_plan = make_plan(self.new, next_topology)
        changed, _ = next_store.run('transaction_begin', plan=next_plan)
        self.assertTrue(changed)
        self.assertEqual(next_store.active_transaction()['previous_context']['topology'], self.new)

    def test_repeating_same_topology_transition_preserves_prior_journal(self):
        original = self.begin()
        for step in self.plan['steps']:
            self.store.run('transaction_start_step', step_id=step['id'])
            self.store.run('transaction_verify_step', step_id=step['id'], evidence=step_evidence(step['id']))
        self.store.run('transaction_commit', evidence=commit_evidence(self.new))
        original_path = self.store._journal_path(original['plan_id'], original['transaction_id'])

        reverse_store = STATE.Store(self.path, self.old_context, owner(601), live=lambda _: False)
        reverse_store.run('acquire')
        reverse_plan = make_plan(self.new, self.old)
        reverse_store.run('transaction_begin', plan=reverse_plan)
        reverse_journal = reverse_store.active_transaction()
        for step in reverse_plan['steps']:
            reverse_store.run('transaction_start_step', step_id=step['id'])
            reverse_store.run('transaction_verify_step', step_id=step['id'], evidence=step_evidence(step['id']))
        reverse_store.run('transaction_commit', evidence=commit_evidence(self.old))

        repeated = STATE.Store(self.path, self.new_context, owner(602), live=lambda _: False)
        repeated.run('acquire')
        changed, _ = repeated.run('transaction_begin', plan=self.plan)
        self.assertTrue(changed)
        repeated_journal = repeated.active_transaction()
        self.assertEqual(repeated_journal['plan_id'], original['plan_id'])
        self.assertNotEqual(repeated_journal['transaction_id'], original['transaction_id'])
        self.assertTrue(original_path.exists())
        self.assertTrue(repeated._journal_path(repeated_journal['plan_id'], repeated_journal['transaction_id']).exists())
        self.assertNotEqual(reverse_journal['transaction_id'], original['transaction_id'])


if __name__ == '__main__':
    unittest.main()
