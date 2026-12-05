"""Offline regression tests; no live etcd or hosts are contacted."""
import copy
import importlib.util
import unittest
from pathlib import Path
import yaml
import jinja2

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('etcd_replacement', ROOT / 'playbooks/filter_plugins/etcd_replacement.py')
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


class ReplacementStateTests(unittest.TestCase):
    def setUp(self):
        self.hosts = {f'pg{i}': f'192.0.2.{10+i}' for i in range(1, 4)}
        self.cluster = 0xFEDCBA9876543210
        self.ids = [0xF123456789ABCDEF, 0xB23456789ABCDEF0, 0xC3456789ABCDEF01]
        self.old = format(self.ids[2], 'x')
        self.membership = {'header': {'cluster_id': self.cluster}, 'members': [
            {'ID': n, 'name': h, 'peerURLs': [f'http://{self.hosts[h]}:2380'],
             'clientURLs': [f'http://{self.hosts[h]}:2379']}
            for h, n in zip(self.hosts, self.ids)]}
        self.status = [{'Endpoint': f'http://{self.hosts[h]}:2379', 'Status': {
            'header': {'cluster_id': self.cluster, 'member_id': n}, 'leader': self.ids[1], 'version': '3.4.30'}}
            for h, n in zip(list(self.hosts)[:2], self.ids[:2])]

    def state(self):
        return MOD.replacement_state(self.membership, self.status, self.hosts, 'pg3', self.old)

    def new_member(self, learner=True):
        self.membership['members'][2].update(ID=0xE3456789ABCDEF01, isLearner=learner)
        if learner:
            self.membership['members'][2].update(name='', clientURLs=[])

    def test_exact_uint64_ids_and_initial_replacement(self):
        p = self.state()
        self.assertEqual(p['state'], 'replace')
        self.assertEqual(p['old_id'], self.old)
        self.assertEqual(p['cluster_id'], format(self.cluster, 'x'))

    def test_removed_slot_can_be_classified(self):
        self.membership['members'].pop()
        self.assertEqual(self.state()['state'], 'removed')

    def test_new_unstarted_learner(self):
        self.new_member()
        self.assertEqual(self.state()['state'], 'learner')
        self.assertEqual(self.state()['member_id'], 'e3456789abcdef01')

    def test_completed_replacement_not_removed_again(self):
        self.new_member(False)
        self.assertEqual(self.state()['state'], 'complete')
        for s in self.status:
            s['Status']['leader'] = self.membership['members'][2]['ID']
        self.assertEqual(self.state()['state'], 'complete')

    def test_wrong_cluster_rejected(self):
        self.status[0]['Status']['header']['cluster_id'] += 1
        with self.assertRaises(ValueError): self.state()

    def test_wrong_member_id_rejected(self):
        self.status[0]['Status']['header']['member_id'] += 1
        with self.assertRaises(ValueError): self.state()

    def test_survivor_as_removal_target_rejected(self):
        self.old = format(self.ids[0], 'x')
        with self.assertRaises(ValueError): self.state()

    def test_foreign_peer_rejected(self):
        self.membership['members'][2]['peerURLs'] = ['http://192.0.2.200:2380']
        with self.assertRaises(ValueError): self.state()

    def test_survivor_learner_rejected(self):
        self.membership['members'][0]['isLearner'] = True
        with self.assertRaises(ValueError): self.state()

    def test_no_quorum_observation_rejected(self):
        self.status.pop()
        with self.assertRaises(ValueError): self.state()

    def test_mixed_versions_rejected(self):
        self.status[0]['Status']['version'] = '3.5.0'
        with self.assertRaises(ValueError): self.state()

    def test_local_endpoint_must_match_registered_identity(self):
        self.new_member(False)
        p = self.state()
        row = copy.deepcopy(self.status[0])
        row['Endpoint'] = 'http://192.0.2.13:2379'
        row['Status']['header']['member_id'] = self.membership['members'][2]['ID']
        self.assertTrue(MOD.verify_replacement_endpoint([row], p, row['Endpoint'], True))
        row['Status']['header']['member_id'] = self.ids[2]
        with self.assertRaises(ValueError): MOD.verify_replacement_endpoint([row], p, row['Endpoint'], True)


class ReplacementWorkflowTests(unittest.TestCase):
    def test_playbook_order_and_mutation_scope(self):
        plays = yaml.safe_load((ROOT / 'playbooks/replace-etcd-member.yml').read_text())
        self.assertEqual(plays[-1]['hosts'], "{{ replacement_node | default('localhost') }}")
        tasks = plays[-1]['tasks']
        names = [t['name'] for t in tasks]
        ordered = ['End the read-only plan without changes', 'Require explicit operation and backup approvals',
                   'Record recovery identity before any membership change',
                   'Prepare only the replacement server without starting etcd',
                   'Remove only the approved original lost member',
                   'Register the replacement as a non-voting learner',
                   'Start only the registered replacement learner',
                   'Verify the local member is the newly registered member of this cluster',
                   'Promote learner only after etcd confirms it has caught up',
                   'Verify all three endpoints can commit requests']
        self.assertEqual([names.index(n) for n in ordered], sorted(names.index(n) for n in ordered))
        for name, state in [(ordered[4], 'replace'), (ordered[5], 'removed'), (ordered[8], 'learner')]:
            t = tasks[names.index(name)]
            self.assertEqual(t['when'], f"recovery_plan.state == '{state}'")
            self.assertEqual(t['delegate_to'], '{{ recovery_observer }}')
        for t in tasks:
            self.assertNotIn(t.get('ansible.builtin.systemd_service', {}).get('state'), ['restarted', 'stopped'])

    def test_bootstrap_and_replacement_render_distinct_states(self):
        env = jinja2.Environment()
        env.filters['bool'] = bool
        tmpl = env.from_string((ROOT / 'roles/etcd/templates/etcd.j2').read_text())
        args = dict(etcd_tls_enabled=False, inventory_hostname='pg3', ansible_host='192.0.2.13',
                    etcd_data_dir='/var/lib/etcd', etcd_peer_port=2380, etcd_client_port=2379,
                    etcd_cluster_hosts=['pg3'], hostvars={'pg3': {'ansible_host': '192.0.2.13'}}, etcd_cluster_token='test')
        self.assertIn('ETCD_INITIAL_CLUSTER_STATE="new"', tmpl.render(**args))
        self.assertIn('ETCD_INITIAL_CLUSTER_STATE="existing"', tmpl.render(**args, etcd_initial_cluster_state='existing'))
