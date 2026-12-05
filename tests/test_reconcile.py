"""Offline coverage for the deliberately bounded first reconcile entry point."""
import importlib.util
import pathlib
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('reconcile', ROOT / 'playbooks/filter_plugins/reconcile.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

ADDR = {'a': '192.0.2.11', 'b': '192.0.2.12', 'c': '192.0.2.13'}


def row(name, role='Replica', state='streaming', address=None):
    return {'Member': name, 'Host': address or ADDR[name], 'Role': role, 'State': state}


class ReconciliationTests(unittest.TestCase):
    def test_replacement_detected(self):
        self.assertEqual(module.recovery_plan([row('a', 'Leader', 'running'), row('b')], ADDR),
                         {'leader': 'a', 'missing': ['c'], 'healthy': ['a', 'b']})

    def test_noop(self):
        self.assertEqual(module.recovery_plan([row('b', 'Leader', 'running'), row('a'), row('c')], ADDR)['missing'], [])

    def test_leader_independent_of_order(self):
        self.assertEqual(module.recovery_plan([row('c'), row('b', 'Leader', 'running')], ADDR)['missing'], ['a'])

    def test_host_port(self):
        self.assertEqual(module.recovery_plan([row('a', 'Leader', 'running', ADDR['a'] + ':5432'), row('b')], ADDR)['leader'], 'a')

    def test_refuse_unknown_and_moved(self):
        for other in [row('c', address='192.0.2.99'), row('d', address='192.0.2.14')]:
            with self.subTest(other=other), self.assertRaises(ValueError):
                module.recovery_plan([row('a', 'Leader', 'running'), row('b'), other], ADDR)

    def test_refuse_duplicate(self):
        with self.assertRaises(ValueError):
            module.recovery_plan([row('a', 'Leader', 'running'), row('b'), row('b')], ADDR)

    def test_refuse_lost_quorum_of_replicas(self):
        for rows in [[], [row('a', 'Leader', 'running')], [row('a'), row('b')],
                     [row('a', 'Leader', 'running'), row('b', 'Leader', 'running')]]:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                module.recovery_plan(rows, ADDR)

    def test_refuse_unhealthy_replica(self):
        with self.assertRaises(ValueError):
            module.recovery_plan([row('a', 'Leader', 'running'), row('b', state='stopped')], ADDR)

    def test_no_membership_mutation_and_no_restart(self):
        files = ['playbooks/reconcile.yml', 'playbooks/tasks/reconcile-replica.yml', 'playbooks/tasks/reconcile-lb.yml']
        for path in files:
            source = (ROOT / path).read_text()
            self.assertIsInstance(yaml.safe_load(source), list)
            self.assertNotIn('member remove', source)
            self.assertNotIn('member add', source)
            self.assertNotIn('state: restarted', source)
            self.assertNotIn('state: absent', source)

    def test_preflight_before_mutation(self):
        source = (ROOT / 'playbooks/reconcile.yml').read_text()
        self.assertLess(source.index('Validate all surviving database identities'), source.index('Restore only a missing database member'))
        self.assertLess(source.index('Prove every endpoint can commit requests'), source.index('Restore only a missing database member'))
        self.assertIn('reconcile_lab_recovery_enabled | default(false)', source)
        self.assertIn('inventory_hostname in reconcile_plan.missing', source)

    def test_storage_and_pg_roles_order(self):
        source = (ROOT / 'playbooks/tasks/reconcile-replica.yml').read_text()
        self.assertLess(source.index('name: storage'), source.index('name: patroni'))
        self.assertLess(source.index('Prove replication authentication'), source.index('Start Patroni only'))

    def test_initialization_policy_belongs_to_storage_role(self):
        replica = (ROOT / 'playbooks/tasks/reconcile-replica.yml').read_text()
        self.assertNotIn('postgres_data_disk_allow_initialize', replica)
        role = yaml.safe_load((ROOT / 'roles/storage/tasks/main.yml').read_text())
        defaults = yaml.safe_load((ROOT / 'roles/storage/defaults/main.yml').read_text())
        self.assertFalse(defaults['postgres_data_disk_allow_initialize'])
        self.assertEqual(role[0]['ansible.builtin.import_tasks'], 'validate.yml')
        self.assertIn('postgres_data_disk_allow_initialize | bool', role[1]['ansible.builtin.assert']['that'])
        self.assertEqual(role[1]['when'], 'not storage_disk_is_managed | bool')
        for task in role[2:5]:
            self.assertEqual(task['when'], 'not storage_disk_is_managed | bool')
        self.assertFalse(role[4]['community.general.filesystem']['force'])

    def test_mounted_data_guard_before_patroni(self):
        tasks = yaml.safe_load((ROOT / 'playbooks/tasks/reconcile-replica.yml').read_text())
        names = [task['name'] for task in tasks]
        storage = names.index('Reconcile the declared disk using the existing guarded storage role')
        inspect = names.index('Inspect the mounted PostgreSQL paths without following symlinks')
        reject = names.index('Reject existing database data or unexpected mounted paths')
        find = names.index('Inspect any incomplete database directory on the mounted filesystem')
        empty = names.index('Require the mounted database directory to be empty')
        patroni = names.index('Reuse the existing PostgreSQL and Patroni installation role')
        self.assertEqual(sorted([storage, inspect, reject, find, empty, patroni]),
                         [storage, inspect, reject, find, empty, patroni])
        self.assertFalse(tasks[inspect]['ansible.builtin.stat']['follow'])
        checks = tasks[reject]['ansible.builtin.assert']['that']
        self.assertIn('not reconcile_mounted_paths.results[2].stat.exists', checks)
        self.assertIn('not reconcile_mounted_paths.results[3].stat.exists', checks)
        self.assertIn('reconcile_mounted_entries.matched | int == 0', tasks[empty]['ansible.builtin.assert']['that'])
        self.assertIn('reconcile_mounted_entries.skipped_paths | default({}) | length == 0', tasks[empty]['ansible.builtin.assert']['that'])

    def test_sql_client_is_installed_on_every_lb_before_final_sql_checks(self):
        plays = yaml.safe_load((ROOT / 'playbooks/reconcile.yml').read_text())
        install = next(p for p in plays if p.get('name') == 'Ensure the SQL verification client is present on every declared load balancer')
        verify = next(p for p in plays if p.get('name') == 'Verify final endpoint state on every declared load balancer')
        self.assertEqual(install['hosts'], 'load_balancer_nodes')
        self.assertLess(plays.index(install), plays.index(verify))
        task = install['tasks'][0]['ansible.builtin.apt']
        self.assertEqual(task['name'], 'postgresql-client-16')
        self.assertEqual(task['state'], 'present')
        self.assertTrue(task['update_cache'])

    def test_documented_policy_is_group_level(self):
        doc = (ROOT / 'docs/lifecycle-reconciliation.md').read_text()
        fragment = doc.split('### Inventory policy', 1)[1].split('```yaml', 1)[1].split('```', 1)[0]
        values = yaml.safe_load(fragment)['all']['children']['postgresql_nodes']
        self.assertTrue(values['vars']['postgres_data_disk_allow_initialize'])
        self.assertNotIn('hosts', values)


if __name__ == '__main__':
    unittest.main()
