"""Controller filesystem, exact identity and unified workflow regression coverage.

No live managed hosts are contacted. The opt-in Ansible fixture uses localhost.
"""
import copy
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml
from test_membership_hba_executor import topology, VIP, P
from test_templates_and_access import environment, variables
import test_etcd_replacement as replacement_tests
MOD = replacement_tests.MOD

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


STATE = load('lifecycle_state', 'playbooks/action_plugins/lifecycle_state.py')
STORAGE = load('storage_guard', 'roles/storage/filter_plugins/postgresql_storage_discovery.py')
IDENTITY = {'etcd_cluster_id': 'fedcba9876543210', 'postgresql_system_id': '18446744073709551615'}


def context():
    return dict(scope='test', namespace='/service/', vip=VIP, topology=topology(), read_vip=None, read_lag_bytes=None)


def owner(pid=123):
    return dict(pid=pid, start='7', boot='test-boot')


class DurableStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'state'
        self.ctx = context()
        self.store = STATE.Store(self.path, self.ctx, owner(), live=lambda x: True)

    def test_first_existing_adoption_and_idempotent_complete(self):
        self.assertEqual(self.store.run('acquire'), (False, None))
        self.assertTrue(self.store.run('pin', IDENTITY)[0])
        self.assertTrue(self.store.run('complete', IDENTITY)[0])
        self.assertFalse(self.store.run('pin', IDENTITY)[0])
        self.assertFalse(self.store.run('complete', IDENTITY)[0])
        self.assertEqual(self.store.receipt.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o700)

    def test_repair_pending_and_resumes_original_identity(self):
        self.store.run('acquire'); self.store.run('pin', IDENTITY); self.store.run('complete', IDENTITY)
        self.assertEqual(self.store.run('begin_repair', IDENTITY)[1]['state'], 'pending')
        self.assertFalse(self.store.run('begin_repair', IDENTITY)[0])
        self.assertEqual(self.store.run('complete', IDENTITY)[1]['state'], 'complete')

    def test_fresh_intent_requires_proven_pin(self):
        self.store.run('acquire')
        self.assertEqual(self.store.run('fresh_intent')[1]['state'], 'bootstrapping')
        for action in ('fresh_intent', 'pin', 'complete'):
            with self.subTest(action=action), self.assertRaises(STATE.StateError):
                self.store.run(action, IDENTITY)
        self.assertEqual(self.store.run('pin', IDENTITY, bootstrap_proven=True)[1]['intent'], 'fresh')
        self.assertEqual(self.store.run('complete', IDENTITY)[1]['state'], 'complete')

    def test_no_automatic_rebootstrap_after_stale_controller(self):
        self.store.run('acquire'); self.store.run('fresh_intent')
        resumed = STATE.Store(self.path, self.ctx, owner(321), live=lambda x: False)
        self.assertEqual(resumed.run('acquire')[1]['state'], 'bootstrapping')
        with self.assertRaises(STATE.StateError): resumed.run('fresh_intent')
        with self.assertRaises(STATE.StateError): resumed.run('pin', IDENTITY)

    def test_active_writer_blocks_even_other_cluster_scope(self):
        self.store.run('acquire')
        for c in (self.ctx, dict(self.ctx, scope='different')):
            contender = STATE.Store(self.path, c, owner(321), live=lambda x: True)
            with self.assertRaises(STATE.StateError): contender.run('acquire')
        self.store.run('release')
        self.assertEqual(contender.run('acquire'), (False, None))

    def test_stale_lease_takeover_preserves_pins(self):
        self.store.run('acquire'); self.store.run('pin', IDENTITY)
        resumed = STATE.Store(self.path, self.ctx, owner(321), live=lambda x: False)
        self.assertEqual(resumed.run('acquire')[1]['identity'], IDENTITY)
        with self.assertRaises(STATE.StateError): self.store.run('complete', IDENTITY)
        self.assertTrue(resumed.run('complete', IDENTITY)[0])

    def test_mismatched_cluster_ids_never_overwrite_receipt(self):
        self.store.run('acquire'); self.store.run('pin', IDENTITY)
        original = self.store.receipt.read_bytes()
        for key, value in [('etcd_cluster_id','123'), ('postgresql_system_id','17')]:
            with self.subTest(key=key), self.assertRaises(STATE.StateError):
                self.store.run('pin', dict(IDENTITY, **{key:value}))
        self.assertEqual(self.store.receipt.read_bytes(), original)

    def test_membership_change_can_be_observed_but_endpoint_policy_drift_fails_closed(self):
        self.store.run('acquire'); self.store.run('pin', IDENTITY); self.store.run('complete', IDENTITY); self.store.run('release')
        changed_topology = dict(self.ctx, topology=topology(pg=4))
        observer = STATE.Store(self.path, changed_topology, owner(321), live=lambda _: False)
        _, receipt = observer.run('acquire')
        self.assertEqual(receipt['context']['topology'], self.ctx['topology'])
        observer.run('release')
        changed_endpoint = dict(self.ctx, read_vip='192.0.2.101', read_lag_bytes=64)
        with self.assertRaises(STATE.StateError):
            STATE.Store(self.path, changed_endpoint, owner(322), live=lambda _: False).run('acquire')

    def test_finalization_without_pin_refused(self):
        self.store.run('acquire')
        with self.assertRaises(STATE.StateError): self.store.run('complete', IDENTITY)

    def test_insecure_and_symlink_receipt_refused(self):
        self.store.run('acquire'); self.store.run('pin', IDENTITY)
        self.store.receipt.chmod(0o644)
        with self.assertRaises(STATE.StateError): self.store.run('pin', IDENTITY)
        self.store.receipt.unlink()
        external = Path(self.tmp.name) / 'external'; external.write_text('untouched')
        self.store.receipt.symlink_to(external)
        with self.assertRaises(OSError): self.store.run('pin', IDENTITY)
        self.assertEqual(external.read_text(), 'untouched')

    def test_exact_uint64_no_float_or_zero(self):
        self.assertEqual(P.cluster_hex_id(2**64-1), 'ffffffffffffffff')
        for value in (0, -1, 2**64, float(2**63), True, '1'):
            with self.subTest(value=value), self.assertRaises(ValueError): P.cluster_hex_id(value)

    def test_real_proc_lease_detection(self):
        own = {'pid': os.getpid(), 'start': STATE._proc(os.getpid())[1], 'boot': Path('/proc/sys/kernel/random/boot_id').read_text().strip()}
        self.assertTrue(STATE.lease_live(own))
        self.assertFalse(STATE.lease_live(dict(own, start='0')))
        self.assertFalse(STATE.lease_live(dict(own, boot='another-boot')))


class EarlyDiskTests(unittest.TestCase):
    def setUp(self):
        self.disk = {'type':'disk','path':'/dev/sda','fstype':None,'mountpoints':[None], 'children':[{'type':'part','children':[{'type':'lvm','mountpoints':['/']}]}]}
        self.data = {'type':'disk','path':'/dev/sdb','fstype':None,'mountpoints':[None]}
        self.graph = {'blockdevices':[self.disk,self.data]}

    def test_explicit_root_ancestor_rejected(self):
        with self.assertRaises(ValueError): STORAGE.validate_selected_disk(self.graph, '/dev/sda')

    def test_blank_explicit_disk(self):
        self.assertEqual(STORAGE.validate_selected_disk(self.graph, '/dev/sdb'), 'blank')

    def test_ambiguous_or_foreign_disk_rejected(self):
        for changes in ({'fstype':'ext4'}, {'children':[{'type':'part'}]}, {'mountpoints':['/tmp']}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                STORAGE.validate_selected_disk({'blockdevices':[self.disk,dict(self.data,**changes)]}, '/dev/sdb')

    def test_existing_exact_candidate_not_declared_blank(self):
        self.data.update(fstype='LVM2_member', children=[{'type':'lvm','mountpoints':['/var/lib/postgresql']}])
        self.assertEqual(STORAGE.validate_selected_disk(self.graph, '/dev/sdb'), 'lvm_candidate')

    def test_missing_root_or_device_stops(self):
        for graph,path in [({'blockdevices':[self.data]}, '/dev/sdb'),(self.graph,'/dev/nonexistent')]:
            with self.assertRaises(ValueError): STORAGE.validate_selected_disk(graph,path)


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.fixture = replacement_tests.ReplacementStateTests(); self.fixture.setUp()
        self.cluster = format(self.fixture.cluster, 'x')

    def dispatch(self, marker=None, cluster=None):
        f = self.fixture
        return MOD.dispatch_replacement(f.membership, f.status, f.hosts, 'pg3', marker, cluster or self.cluster)

    def test_derive_lost_uint64_id_from_exact_peer(self):
        self.assertEqual(self.dispatch()['old_id'], self.fixture.old)

    def test_wrong_pinned_cluster_rejected(self):
        with self.assertRaises(ValueError): self.dispatch(cluster='123')

    def test_unowned_learner_and_removed_slot_rejected(self):
        self.fixture.new_member()
        with self.assertRaises(ValueError): self.dispatch()
        self.fixture.membership['members'].pop()
        with self.assertRaises(ValueError): self.dispatch()

    def test_marker_resumes_owned_removed_slot(self):
        self.fixture.membership['members'].pop()
        marker = dict(cluster_id=self.cluster, old_id=self.fixture.old, node='pg3', peer_url='http://192.0.2.13:2380')
        self.assertEqual(self.dispatch(marker)['state'], 'removed')
        with self.assertRaises(ValueError): self.dispatch(dict(marker,node='pg2'))

    def test_local_status_distinguishes_inactive_and_learner(self):
        row = copy.deepcopy(self.fixture.status[0]); row['Endpoint']='http://127.0.0.1:2379'
        self.assertEqual(MOD.classify_local_voter(3, [], '192.0.2.11'),'inactive')
        self.assertEqual(MOD.classify_local_voter(0, [row], '192.0.2.11'),'voter')
        row['Status']['isLearner']=True
        self.assertEqual(MOD.classify_local_voter(0, [row], '192.0.2.11'),'learner')
        with self.assertRaises(ValueError): MOD.classify_local_voter(0, [], '192.0.2.11')


class UnifiedWorkflowTests(unittest.TestCase):
    def test_one_canonical_deployment_alias(self):
        self.assertEqual(yaml.safe_load((ROOT/'site.yml').read_text()), [{'ansible.builtin.import_playbook':'playbooks/reconcile.yml'}])
        self.assertEqual(yaml.safe_load((ROOT/'playbooks/deploy.yml').read_text()), [{'ansible.builtin.import_playbook':'reconcile.yml'}])
        config_text = (ROOT/'ansible.cfg').read_text()
        self.assertNotIn('inventory =', config_text)
        self.assertIn('action_plugins = playbooks/action_plugins', config_text)
        self.assertIn('filter_plugins = playbooks/filter_plugins', config_text)

    def test_fresh_and_dispatch_before_common_identity_pin(self):
        text = (ROOT/'playbooks/reconcile.yml').read_text()
        tokens = ['Acquire controller lease', 'import_playbook: reconcile-fresh-lab.yml', 'import_playbook: reconcile-etcd-dispatch.yml', 'Verify the existing etcd cluster', 'Pin proven live identities', 'Preflight storage before changing', 'Record the verified repair intent', 'Restore only a missing database member', 'Verify exclusive VIP ownership', 'Finalize only the verified applied state', 'Release controller lease']
        self.assertEqual([text.index(t) for t in tokens], sorted(text.index(t) for t in tokens))

    def test_topology_drift_journal_is_written_before_any_managed_host_play(self):
        text = (ROOT/'playbooks/reconcile.yml').read_text()
        tokens = [
            'Acquire controller lease and inspect prior receipt',
            'Build the immutable role transition plan from the pinned receipt',
            'Persist the membership transaction before any managed-host mutation',
            'Stop safely until the membership executor is qualified',
            'import_playbook: reconcile-fresh-lab.yml',
            'Reject observed core roles not declared on managed hosts',
        ]
        self.assertEqual([text.index(t) for t in tokens], sorted(text.index(t) for t in tokens))
        self.assertIn('action: transaction_begin', text)
        self.assertIn('plan: "{{ reconcile_transition_plan }}"', text)
        self.assertIn('No managed-host', text)
        self.assertIn('mutation was started by the topology-transition path.', text)

    def test_fresh_mutation_order_and_separate_roles(self):
        plays=yaml.safe_load((ROOT/'playbooks/reconcile-fresh-lab.yml').read_text()); names=[p['name'] for p in plays]
        self.assertLess(names.index('Persist bootstrap intent before the first package or disk change'),names.index('Initialize only authorized blank database disks'))
        self.assertLess(names.index('Prove DCS quorum and an empty Patroni namespace'),names.index('Start exactly one initial database primary'))
        self.assertLess(names.index('Pin fresh identities before starting any replica'),names.index('Join and validate the other database replicas sequentially'))
        self.assertEqual(plays[-1]['hosts'],'load_balancer_nodes')

    def test_recovery_and_verification_target_independent_lbs(self):
        plays=yaml.safe_load((ROOT/'playbooks/reconcile.yml').read_text())
        lb=[p for p in plays if p.get('name')=='Restore missing endpoint services on their declared hosts'][0]
        self.assertEqual(lb['hosts'],'load_balancer_nodes')
        self.assertEqual(lb['serial'],1)
        tasks=yaml.safe_load((ROOT/'playbooks/tasks/reconcile-lb.yml').read_text())
        self.assertEqual(tasks[0]['when'],"inventory_hostname in groups['postgresql_nodes']")

    def test_read_endpoint_replica_health_check_without_primary_fallback(self):
        env=environment(); cfg=variables(env)
        cfg.update(postgresql_read_endpoint_enabled=True,postgres_read_vip='192.0.2.101',postgresql_read_max_lag_bytes=65536)
        rendered=env.from_string((ROOT/'roles/haproxy/templates/haproxy.cfg.j2').read_text()).render(**cfg)
        ro=rendered.split('backend patroni_readonly_nodes\n',1)[1].split('listen local_stats',1)[0]
        self.assertIn('GET /replica?lag=65536',ro); self.assertNotIn('/primary',ro); self.assertNotIn(' backup',ro)
        self.assertIn('bind 192.0.2.101:',rendered)
        keep=env.from_string((ROOT/'roles/keepalived/templates/keepalived.conf.j2').read_text()).render(**cfg)
        self.assertIn('192.0.2.101/',keep)
        cfg['postgresql_read_endpoint_enabled']=False
        self.assertNotIn('patroni_readonly_nodes',env.from_string((ROOT/'roles/haproxy/templates/haproxy.cfg.j2').read_text()).render(**cfg))

    def test_fresh_hba_is_in_both_bootstrap_and_dynamic_config(self):
        env=environment(); cfg=variables(env)
        grants=['local all all peer']+P.membership_hba_rules(topology(), 'replicator','rewind_user')
        cfg['patroni_initial_hba_rules']=grants
        rendered=yaml.safe_load(env.from_string((ROOT/'roles/patroni/templates/patroni.yml.j2').read_text()).render(**cfg))
        self.assertEqual(rendered['bootstrap']['pg_hba'],grants)
        self.assertEqual(rendered['bootstrap']['dcs']['postgresql']['pg_hba'],grants)


@unittest.skipUnless(shutil.which('ansible-playbook'), 'Ansible runtime unavailable')
class AnsibleActionRuntime(unittest.TestCase):
    def test_real_controller_lease_and_receipt_tasks(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d); play=path/'state.yml'
            ctx=context(); tasks=[]
            for action in ('acquire','pin','complete','release'):
                args={'action':action,'context':ctx}
                if action in ('pin','complete'): args['identity']=IDENTITY
                tasks.append({'name':action,'lifecycle_state':args})
            play.write_text(yaml.safe_dump([{'hosts':'localhost','connection':'local','gather_facts':False,'tasks':tasks}]))
            env=dict(os.environ, HOME=d, ANSIBLE_CONFIG=str(ROOT/'ansible.cfg'), ANSIBLE_LOCAL_TEMP=str(path/'tmp'))
            run=subprocess.run(['ansible-playbook','-i','localhost,',str(play)],env=env,cwd=ROOT,capture_output=True,text=True,timeout=90)
            self.assertEqual(run.returncode,0,run.stdout+run.stderr)
            receipts=list((path/'.local/state/postgresql-platform').glob('*.json'))
            self.assertEqual(len(receipts),1)
            self.assertEqual(json.loads(receipts[0].read_text())['state'],'complete')

    def test_real_controller_transaction_journal_tasks(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)
            play = path / 'transaction.yml'
            old_context = context()
            new_context = dict(old_context, topology=topology(pg=4))
            plan_receipt = {
                'state': 'complete', 'scope': old_context['scope'],
                'topology': old_context['topology'], 'vip': old_context['vip'],
                'etcd_cluster_id': IDENTITY['etcd_cluster_id'],
                'postgresql_system_id': IDENTITY['postgresql_system_id'],
            }
            plan = P.role_transition_plan(plan_receipt, old_context['scope'], new_context['topology'], new_context['vip'])
            tasks = []
            for action in ('acquire', 'pin', 'complete', 'release'):
                args = {'action': action, 'context': old_context}
                if action in ('pin', 'complete'):
                    args['identity'] = IDENTITY
                tasks.append({'name': 'initial-' + action, 'lifecycle_state': args})
            tasks.append({'name': 'acquire-transition', 'lifecycle_state': {'action': 'acquire', 'context': new_context}})
            tasks.append({'name': 'begin-transaction', 'lifecycle_state': {'action': 'transaction_begin', 'context': new_context, 'plan': plan}})
            for step in plan['steps']:
                tasks.append({'name': f"start-{step['id']}", 'lifecycle_state': {'action': 'transaction_start_step', 'context': new_context, 'step_id': step['id']}})
                evidence = {
                    'observer': 'ansible-localhost-runtime-test', 'identity': IDENTITY,
                    'precondition': {'step': step['id'], 'state': 'before'},
                    'expected': {'step': step['id'], 'state': 'after'},
                    'observed': {'step': step['id'], 'state': 'after'},
                }
                tasks.append({'name': f"verify-{step['id']}", 'lifecycle_state': {'action': 'transaction_verify_step', 'context': new_context, 'step_id': step['id'], 'evidence': evidence}})
            final_evidence = {
                'observer': 'ansible-localhost-final-check', 'identity': IDENTITY,
                'expected_topology': new_context['topology'],
                'observed_topology': new_context['topology'],
                'checks': {'etcd-membership': True, 'postgresql-membership': True, 'endpoint-ownership': True},
            }
            tasks.append({'name': 'commit-transaction', 'lifecycle_state': {'action': 'transaction_commit', 'context': new_context, 'evidence': final_evidence}})
            tasks.append({'name': 'release-transition', 'lifecycle_state': {'action': 'release', 'context': new_context}})
            play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False, 'tasks': tasks}]))
            env = dict(os.environ, HOME=d, ANSIBLE_CONFIG=str(ROOT/'ansible.cfg'), ANSIBLE_LOCAL_TEMP=str(path/'tmp'))
            run = subprocess.run(['ansible-playbook', '-i', 'localhost,', str(play)], env=env, cwd=ROOT, capture_output=True, text=True, timeout=120)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            state_dir = path / '.local/state/postgresql-platform'
            receipt_files = [p for p in state_dir.glob('*.json') if not p.name.endswith('.active.json')]
            journals = list((state_dir / 'transactions').glob('*.json'))
            self.assertEqual(len(receipt_files), 1)
            self.assertEqual(len(journals), 1)
            self.assertEqual(json.loads(receipt_files[0].read_text())['context'], new_context)
            self.assertEqual(json.loads(journals[0].read_text())['state'], 'committed')
            self.assertFalse((state_dir / 'controller.lease').exists())
