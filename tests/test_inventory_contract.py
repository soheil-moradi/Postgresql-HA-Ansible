"""Inventory Contract v1 tests, including optional ansible-controller execution.

Pure Python checks run offline without Ansible; integration checks run when
ansible-playbook is installed (e.g. GitHub Actions).
"""
import copy
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / 'inventory/examples/topology-3-vm.yml'
PLAYBOOK = ROOT / 'playbooks/inventory-preflight.yml'


class InventoryContract(unittest.TestCase):
    def setUp(self):
        self.inventory = yaml.safe_load(EXAMPLE.read_text(encoding='utf-8'))

    def test_three_host_colocated_topology(self):
        groups = self.inventory['all']['children']
        expected = {'pg01', 'pg02', 'pg03'}
        self.assertEqual(set(groups['postgresql_nodes']['hosts']), expected)
        self.assertEqual(set(groups['etcd_nodes']['hosts']), expected)
        self.assertEqual(set(groups['load_balancer_nodes']['hosts']), expected)
        self.assertEqual(len(groups['etcd_nodes']['hosts']) % 2, 1)

    def test_documented_topology_matrix_has_inventory_driven_role_groups(self):
        expected = {
            'topology-3-vm.yml': 3,
            'topology-5-vm.yml': 5,
            'topology-7-vm.yml': 7,
            'topology-8-vm.yml': 8,
            'topology-9-vm.yml': 9,
        }
        for filename, vm_count in expected.items():
            with self.subTest(topology=filename):
                data = yaml.safe_load((ROOT / 'inventory/examples' / filename).read_text())
                groups = data['all']['children']
                pg = groups['postgresql_nodes']['hosts']
                dcs = groups['etcd_nodes']['hosts']
                lbs = groups['load_balancer_nodes']['hosts']
                all_hosts = set()
                for group in groups.values():
                    all_hosts.update(group.get('hosts', {}))
                self.assertEqual(len(all_hosts), vm_count)
                self.assertGreaterEqual(len(pg), 3)
                self.assertIn(len(dcs), (3, 5))
                self.assertGreaterEqual(len(lbs), 1)
                addresses = [host['ansible_host'] for group in groups.values()
                             for host in group.get('hosts', {}).values() if 'ansible_host' in host]
                self.assertEqual(len(addresses), len(set(addresses)))
                self.assertTrue(all(address.startswith(('192.0.2.', '198.51.100.', '203.0.113.')) for address in addresses))
                self.assertTrue(all(host.get('postgres_data_device', '').startswith('/dev/disk/by-id/') for host in pg.values()))

    def test_public_production_template_uses_role_groups_and_documentation_addresses(self):
        data = yaml.safe_load((ROOT / 'inventory/production/hosts.yml').read_text())
        groups = data['all']['children']
        pg = groups['postgresql_cluster']['children']['postgresql_nodes']['hosts']
        etcd = groups['etcd_nodes']['hosts']
        lbs = groups['load_balancer_nodes']['hosts']
        self.assertEqual(set(pg), set(etcd))
        self.assertEqual(set(pg), set(lbs))
        for name, host in pg.items():
            self.assertTrue(host['ansible_host'].startswith('192.0.2.'))
            self.assertTrue(host['node_fqdn'].endswith('.example.invalid'))
            self.assertTrue(host['postgres_data_device'].startswith('/dev/disk/by-id/'))
        variables = yaml.safe_load((ROOT / 'inventory/production/group_vars/all/main.yml').read_text())
        self.assertEqual(variables['postgres_cluster_vip'], '192.0.2.100')
        self.assertEqual(variables['postgres_read_vip'], '192.0.2.101')
        self.assertFalse(variables['postgresql_read_endpoint_enabled'])
        self.assertIn("groups.get('etcd_nodes', groups.get('postgresql_cluster', []))", (ROOT / 'inventory/production/group_vars/all/main.yml').read_text())
        for path in [ROOT / 'inventory/production/hosts.yml', ROOT / 'inventory/production/group_vars/all/main.yml']:
            text = path.read_text()
            self.assertNotRegex(text, r'(?<![0-9])(?:10\.|172\.(?:1[6-9]|2[0-9]|3[01])\.|192\.168\.)')

    def test_preflight_and_lifecycle_share_the_same_etcd_voter_policy(self):
        source = (ROOT / 'playbooks/inventory-preflight.yml').read_text()
        planner = (ROOT / 'playbooks/filter_plugins/reconcile.py').read_text()
        self.assertIn('etcd_nodes | length in [3, 5]', source)
        self.assertIn("counts['etcd'] not in (3, 5)", planner)

    def test_final_readiness_syntax_check_uses_documentation_inventories(self):
        source = (ROOT / 'scripts/final-readiness-check.sh').read_text()
        syntax = source.split('ansible-playbook', 1)[1].split('ansible-playbook -i "$INV"', 1)[0]
        self.assertIn('inventory/examples/topology-3-vm.yml', syntax)
        self.assertIn('inventory/examples/syntax-legacy-alias.ini', syntax)

    def test_two_independent_documentation_only_vips(self):
        config = self.inventory['all']['vars']
        self.assertEqual(config['postgres_cluster_vip'], '192.0.2.100')
        self.assertEqual(config['postgres_read_vip'], '192.0.2.101')
        self.assertNotEqual(config['postgres_cluster_dns_name'], config['postgres_read_dns_name'])
        self.assertFalse(config['postgresql_dr_enabled'])
        self.assertFalse(config['patroni_synchronous_mode'])

    def test_no_real_host_addresses_or_unstable_data_devices(self):
        groups = self.inventory['all']['children']
        hostvars = groups['postgresql_nodes']['hosts']
        self.assertEqual(len({v['ansible_host'] for v in hostvars.values()}), 3)
        for value in hostvars.values():
            self.assertTrue(value['ansible_host'].startswith('192.0.2.'))
            self.assertTrue(value['postgres_data_device'].startswith('/dev/disk/by-id/'))

    @unittest.skipUnless(shutil.which('ansible-playbook'), 'ansible-playbook not installed')
    def test_controller_preflight_valid_example(self):
        self._run_preflight(self.inventory, expected_success=True)

    @unittest.skipUnless(shutil.which('ansible-playbook'), 'ansible-playbook not installed')
    def test_controller_preflight_rejects_unsafe_variants(self):
        cases = {}
        cases['two_pg_hosts'] = lambda data: data['all']['children']['postgresql_nodes']['hosts'].pop('pg03')
        cases['even_etcd'] = lambda data: data['all']['children']['etcd_nodes']['hosts'].pop('pg03')
        cases['duplicate_ip'] = lambda data: data['all']['children']['postgresql_nodes']['hosts']['pg03'].update(
            ansible_host='192.0.2.11')
        cases['shared_vip'] = lambda data: data['all']['vars'].update(postgres_read_vip='192.0.2.100')
        cases['missing_disk'] = lambda data: data['all']['children']['postgresql_nodes']['hosts']['pg03'].pop(
            'postgres_data_device')
        cases['dr_enabled'] = lambda data: data['all']['vars'].update(postgresql_dr_enabled=True)
        cases['duplicate_priority'] = lambda data: data['all']['children']['load_balancer_nodes']['hosts']['pg03'].update(
            keepalived_priority=150)
        for name, mutate in cases.items():
            with self.subTest(case=name):
                variant = copy.deepcopy(self.inventory)
                mutate(variant)
                self._run_preflight(variant, expected_success=False)

    @unittest.skipUnless(shutil.which('ansible-playbook'), 'ansible-playbook not installed')
    def test_controller_preflight_accepts_opted_in_discovery_without_disk_paths(self):
        variant = copy.deepcopy(self.inventory)
        variant['all']['vars']['postgres_storage_discovery_mode'] = 'auto'
        for host in variant['all']['children']['postgresql_nodes']['hosts'].values():
            host.pop('postgres_data_device')
        self._run_preflight(variant, expected_success=True)
        variant['all']['vars']['postgres_storage_discovery_mode'] = 'unknown'
        self._run_preflight(variant, expected_success=False)

    def _run_preflight(self, inventory, expected_success):
        with tempfile.TemporaryDirectory(prefix='pg-inventory-test-') as tmp:
            fixture = Path(tmp) / 'hosts.yml'
            fixture.write_text(yaml.safe_dump(inventory, sort_keys=False), encoding='utf-8')
            result = subprocess.run(
                ['ansible-playbook', '-i', str(fixture), str(PLAYBOOK)],
                cwd=ROOT,
                text=True,
                capture_output=True,
                timeout=60,
                check=False,
            )
            if expected_success:
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            else:
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
