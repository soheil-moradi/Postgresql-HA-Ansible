"""Offline contract checks for the first inventory-driven LB deployment slice.

No sockets, SSH, package changes, or target-host processes are exercised.
"""
import copy
from pathlib import Path
import re
import unittest

import yaml

from test_templates_and_access import environment, variables

ROOT = Path(__file__).resolve().parents[1]


class LBPlacementTemplates(unittest.TestCase):
    def setUp(self):
        self.env = environment()
        # Ansible's extract filter is absent from the pure-Jinja offline runner.
        self.env.filters['extract'] = lambda item, vars, key: vars[item][key]
        self.config = variables(self.env)
        self.haproxy = (ROOT / 'roles/haproxy/templates/haproxy.cfg.j2').read_text()
        self.keepalived = (ROOT / 'roles/keepalived/templates/keepalived.conf.j2').read_text()

    def topology(self, count):
        file = 'topology-3-vm.yml' if count == 3 else 'topology-5-vm.yml'
        data = yaml.safe_load((ROOT / 'inventory/examples' / file).read_text())
        groups = data['all']['children']
        pg = copy.deepcopy(groups['postgresql_nodes']['hosts'])
        lb = copy.deepcopy(groups['load_balancer_nodes']['hosts'])
        hosts = copy.deepcopy(pg)
        for name, props in lb.items():
            hosts.setdefault(name, {}).update(props)
        self.config.update(data['all']['vars'])
        self.config.update(
            groups={k: list(v['hosts']) for k, v in groups.items()},
            hostvars=hosts,
            vault_keepalived_auth_password='testpass',
        )
        return pg, lb

    def test_primary_backend_uses_only_pg_hosts_on_three_and_five_machine_topologies(self):
        for n in (3, 5):
            with self.subTest(n=n):
                pg, lb = self.topology(n)
                for host in lb:
                    self.config['inventory_hostname'] = host
                    self.config['ansible_host'] = lb[host].get('ansible_host', pg.get(host, {}).get('ansible_host'))
                    self.config['haproxy_prometheus_enabled'] = False
                    rendered = self.env.from_string(self.haproxy).render(**self.config)
                    backend = rendered.split('backend patroni_primary_nodes', 1)[1].split('listen local_stats', 1)[0]
                    self.assertEqual(len(re.findall(r'^    server ', backend, flags=re.M)), 3)
                    for pg_host in pg:
                        self.assertIn('server ' + pg_host + ' ' + pg[pg_host]['ansible_host'] + ':5432', backend)
                    for lb_host in set(lb).difference(pg):
                        self.assertNotIn('server ' + lb_host + ' ', backend)
                    self.assertIn('bind 192.0.2.100:5432', rendered)

    def test_metrics_acl_includes_dedicated_lb_addresses_when_monitoring_enabled(self):
        pg, lb = self.topology(5)
        self.config.update(
            inventory_hostname='lb01',
            ansible_host=lb['lb01']['ansible_host'],
            haproxy_prometheus_enabled=True,
            postgresql_monitoring_cidrs=['192.0.2.200/32'],
        )
        rendered = self.env.from_string(self.haproxy).render(**self.config)
        acl = next(line for line in rendered.splitlines()
                   if line.strip().startswith('acl prometheus_allowed_source'))
        for host in {**pg, **lb}.values():
            self.assertIn(host['ansible_host'], acl)
        self.assertIn('192.0.2.200/32', acl)

    def test_keepalived_peers_are_only_other_lb_hosts_in_both_topologies(self):
        for n in (3, 5):
            with self.subTest(n=n):
                pg, lb = self.topology(n)
                for host, props in lb.items():
                    cfg = dict(self.config)
                    cfg.update(
                        inventory_hostname=host,
                        ansible_host=props.get('ansible_host', pg.get(host, {}).get('ansible_host')),
                        keepalived_priority=props['keepalived_priority'],
                        keepalived_interface='eth0',
                        keepalived_virtual_router_id=51,
                        keepalived_advert_interval=1,
                        keepalived_nopreempt=True,
                        postgres_cluster_vip_prefix=24,
                    )
                    rendered = self.env.from_string(self.keepalived).render(**cfg)
                    peers = rendered.split('unicast_peer {', 1)[1].split('}', 1)[0].splitlines()
                    addresses = {x.strip() for x in peers if x.strip()}
                    self.assertEqual(addresses, {
                        v.get('ansible_host', pg.get(other, {}).get('ansible_host'))
                        for other, v in lb.items() if other != host
                    })
                    self.assertIn('192.0.2.100/24', rendered)

    def test_five_machine_example_separates_roles_and_has_unique_ips(self):
        pg, lb = self.topology(5)
        self.assertEqual(set(pg), {'pg01', 'pg02', 'pg03'})
        self.assertEqual(set(lb), {'lb01', 'lb02'})
        self.assertFalse(set(lb).intersection(pg))
        self.assertEqual(len({v['ansible_host'] for v in {**pg, **lb}.values()}), 5)
        self.assertEqual(set(self.config['groups']['etcd_nodes']), set(pg))


class LBDeploymentSafety(unittest.TestCase):
    def setUp(self):
        self.playbook = yaml.safe_load((ROOT / 'playbooks/lb-bootstrap-lab.yml').read_text())

    def test_inventory_preflight_and_explicit_gate_before_remote_changes(self):
        self.assertEqual(self.playbook[0]['ansible.builtin.import_playbook'], 'inventory-preflight.yml')
        self.assertEqual(self.playbook[1]['hosts'], 'localhost')
        gate = self.playbook[1]['tasks']
        self.assertIn('lb_lab_deploy_approved', str(gate[0]))
        self.assertIn('vault_keepalived_auth_password', str(gate[1]))
        self.assertTrue(gate[1]['no_log'])
        self.assertIn('load_balancer_nodes', str(gate[0]))

    def test_no_postgresql_or_etcd_mutation_in_lb_playbook(self):
        entire = (ROOT / 'playbooks/lb-bootstrap-lab.yml').read_text()
        self.assertNotIn('role: patroni', entire)
        self.assertNotIn('role: etcd', entire)
        self.assertNotIn('role: storage', entire)
        self.assertNotIn('systemctl stop', entire)
        self.assertNotIn('state: absent', entire)
        self.assertNotIn('postgresql-server', entire)
        names = [task['name'] for play in self.playbook if 'tasks' in play
                 for task in play['tasks']]
        self.assertLess(names.index('Prove a real authenticated SQL query from the LB to the current primary'),
                        names.index('Report the successful RW endpoint validation'))

    def test_stale_old_lb_requires_explicit_migration(self):
        discovery = self.playbook[2]
        text = str(discovery['tasks'])
        self.assertIn('lb_existing_marker', text)
        self.assertIn('lb_existing_keepalived', text)
        self.assertIn('lb_existing_haproxy', text)
        self.assertIn('Refuse a previously managed or running LB outside the desired group', text)
        self.assertIn('Refuse to overwrite an unowned existing LB configuration', text)

    def test_vip_ownership_and_authenticated_sql_checked_after_keepalived(self):
        self.assertEqual(self.playbook[5]['hosts'], 'load_balancer_nodes')
        self.assertEqual(self.playbook[5]['serial'], 1)
        self.assertEqual(self.playbook[5]['roles'][0]['role'], 'keepalived')
        self.assertIn('lb_ipv4_addresses', str(self.playbook[6]))
        self.assertIn('lb_observed_vip_owners | length == 1', str(self.playbook[7]))
        self.assertIn('SELECT NOT pg_is_in_recovery();', str(self.playbook[8]))


if __name__ == '__main__':
    unittest.main()
