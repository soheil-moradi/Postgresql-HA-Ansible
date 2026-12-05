"""Offline safety-contract tests for planned 3-to-5 VM LB migration.

These tests do not execute Ansible on target hosts, simulate VRRP, or verify
actual recovery. E2E acceptance still requires real VMs and a maintenance window.
"""
from pathlib import Path
import unittest

import yaml
from jinja2.nativetypes import NativeEnvironment


ROOT = Path(__file__).resolve().parents[1]


def playbook(name):
    return yaml.safe_load((ROOT / 'playbooks' / name).read_text())


def play_tasks(play):
    return play.get('tasks', [])


def index(tasks, needle):
    return next(i for i, task in enumerate(tasks) if needle in task.get('name', ''))


class LBMigrationContracts(unittest.TestCase):
    def setUp(self):
        self.migrate = playbook('lb-migrate-placement-lab.yml')
        self.rollback = playbook('lb-migrate-rollback-lab.yml')
        self.cleanup = playbook('lb-migrate-cleanup-lab.yml')

    def test_all_entrypoints_start_with_controller_only_inventory_preflight(self):
        for p in (self.migrate, self.rollback, self.cleanup):
            with self.subTest(name=p[1]['name']):
                self.assertEqual(p[0]['ansible.builtin.import_playbook'], 'inventory-preflight.yml')
                self.assertEqual(p[1]['hosts'], 'localhost')
                self.assertFalse(p[1]['gather_facts'])

    def test_migration_requires_explicit_approval_disjoint_roles_and_secrets(self):
        gate = str(self.migrate[1]['tasks'])
        for required in ('lb_migration_approved', 'previous_load_balancer_nodes',
                         'load_balancer_nodes', 'postgresql_nodes', 'etcd_nodes',
                         'patroni_rest_tls_enabled', 'postgresql_dr_enabled'):
            with self.subTest(required=required):
                self.assertIn(required, gate)
        self.assertIn('vault_keepalived_auth_password', gate)
        self.assertIn('vault_postgres_superuser_password', gate)
        self.assertTrue(self.migrate[1]['tasks'][1]['no_log'])

    def test_two_exclusive_states_and_retry_after_cutover(self):
        discovery = self.migrate[2]
        facts = next(t['ansible.builtin.set_fact'] for t in discovery['tasks']
                     if t['name'].startswith('Classify an initial'))
        env = NativeEnvironment()
        defaults = dict(old_lbs=['pg01', 'pg02', 'pg03'], new_lbs=['lb01', 'lb02'])
        cases = [
            (['pg01', 'pg02', 'pg03'], [], ['pg02'], True, False),
            ([], ['lb01', 'lb02'], ['lb01'], False, True),
            (['pg01', 'pg02', 'pg03'], ['lb01'], ['pg01', 'lb01'], False, False),
            (['pg01'], [], [], False, False),
        ]
        for old, new, owners, is_initial, is_complete in cases:
            with self.subTest(old=old, new=new, owners=owners):
                params = dict(defaults, migrate_old_running=old, migrate_new_running=new,
                              migrate_initial_owners=owners)
                self.assertEqual(env.from_string(facts['migrate_is_initial']).render(**params), is_initial)
                self.assertEqual(env.from_string(facts['migrate_already_complete']).render(**params), is_complete)
        self.assertIn('migrate_is_initial | bool or migrate_already_complete | bool',
                      str(discovery['tasks']))
        self.assertIn('migrate_already_complete', str(self.migrate[-1]['tasks']))

    def test_new_vrrp_is_staged_not_started_during_preparation(self):
        prepare = self.migrate[-2]
        self.assertEqual(prepare['hosts'], 'load_balancer_nodes')
        self.assertEqual(prepare['serial'], 1)
        includes = [t['ansible.builtin.include_role'] for t in prepare['tasks']
                    if 'ansible.builtin.include_role' in t]
        self.assertIn({'name': 'keepalived', 'tasks_from': 'prepare-migration'}, includes)
        stage = yaml.safe_load((ROOT / 'roles/keepalived/tasks/prepare-migration.yml').read_text())
        text = str(stage)
        self.assertIn('policy_rc_d', text)
        self.assertIn("'state': 'stopped'", text)
        self.assertIn("'enabled': False", text)
        self.assertNotIn("'state': 'started'", text)
        self.assertIn('keepalived -t -f %s', text)
        self.assertNotIn('role: patroni', text)
        self.assertNotIn('role: etcd', text)

    def test_cutover_never_activates_new_group_before_old_is_proven_absent(self):
        cutover = self.migrate[-1]['tasks']
        precheck_idx = index(cutover, 'Reconfirm old VIP ownership')
        block_idx = index(cutover, 'Migrate VIP with automatic')
        self.assertLess(precheck_idx, block_idx)
        block = cutover[block_idx]
        tasks = block['block']
        self.assertLess(index(tasks, 'Stop and disable ALL old Keepalived'),
                        index(tasks, 'Require zero VIP owners'))
        self.assertLess(index(tasks, 'Require zero VIP owners'),
                        index(tasks, 'Activate dedicated Keepalived'))
        self.assertLess(index(tasks, 'Activate dedicated Keepalived'),
                        index(tasks, 'Require exactly one new owner'))
        self.assertLess(index(tasks, 'Require exactly one new owner'),
                        index(tasks, 'Prove authenticated SQL'))
        self.assertIn('lb-managed-v1', str(self.migrate[2]))
        self.assertTrue(next(t for t in self.migrate[2]['tasks']
                             if t['name'].startswith('Read old Keepalived'))['no_log'])

    def test_failure_rollback_stops_new_and_checks_before_restoring_old(self):
        cutover = self.migrate[-1]['tasks']
        rescue = next(t['rescue'] for t in cutover if 'rescue' in t)
        self.assertLess(index(rescue, 'STOP NEW VRRP'), index(rescue, 'Never restart old'))
        self.assertLess(index(rescue, 'Never restart old'), index(rescue, 'Restore all old'))
        self.assertLess(index(rescue, 'Restore all old'), index(rescue, 'Verify authenticated SQL'))
        self.assertIn('ansible.builtin.fail', rescue[-1])

    def test_explicit_rollback_requires_old_configs_and_stops_new_first(self):
        self.assertIn('lb_migration_rollback_approved', str(self.rollback[1]))
        self.assertIn('/etc/keepalived/keepalived.conf', str(self.rollback[1]))
        tasks = self.rollback[-1]['tasks']
        self.assertLess(index(tasks, 'Stop all NEW Keepalived'),
                        index(tasks, 'Refuse to start OLD'))
        self.assertLess(index(tasks, 'Refuse to start OLD'),
                        index(tasks, 'Restore all three OLD'))
        self.assertIn('SELECT NOT pg_is_in_recovery();', str(tasks[-1]))

    def test_cleanup_is_separate_approved_and_only_removes_owned_lb_files(self):
        self.assertIn('lb_migration_cleanup_approved', str(self.cleanup[1]))
        self.assertIn('SELECT NOT pg_is_in_recovery();', str(self.cleanup[1]))
        verify = self.cleanup[2]
        self.assertEqual(verify['hosts'], 'previous_load_balancer_nodes')
        self.assertIn('lb-managed-v1', str(verify['tasks']))
        mutate = self.cleanup[3]
        self.assertEqual(mutate['hosts'], 'previous_load_balancer_nodes')
        self.assertEqual(mutate['serial'], 1)
        serialized = str(mutate['tasks'])
        self.assertIn('haproxy', serialized)
        self.assertIn('keepalived', serialized)
        self.assertNotIn('patroni', serialized)
        self.assertNotIn('postgresql.service', serialized)
        self.assertNotIn('/var/lib/postgresql', serialized)
        self.assertNotIn('postgres_data_device', serialized)
        self.assertNotIn('name: etcd', serialized)
        self.assertIn("'state': 'absent'", serialized)
        self.assertIn('lb-managed-v1', serialized)

    def test_migration_inventory_keeps_all_legacy_hosts_in_scope(self):
        data = yaml.safe_load((ROOT / 'inventory/examples/topology-5-vm-migration.yml').read_text())
        groups = data['all']['children']
        old = set(groups['previous_load_balancer_nodes']['hosts'])
        new = set(groups['load_balancer_nodes']['hosts'])
        postgres = set(groups['postgresql_nodes']['hosts'])
        etcd = set(groups['etcd_nodes']['hosts'])
        self.assertEqual(old, postgres)
        self.assertEqual(postgres, etcd)
        self.assertEqual(new, {'lb01', 'lb02'})
        self.assertFalse(old & new)
        self.assertIn('postgres_cluster_vip', data['all']['vars'])
        self.assertIn('postgres_read_vip', data['all']['vars'])


if __name__ == '__main__':
    unittest.main()
