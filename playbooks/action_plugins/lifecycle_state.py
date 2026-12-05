"""Controller-local durable lifecycle receipt and membership transaction journal.

The lease and journal protect cooperating invocations on ONE Linux controller.
They are not distributed locks and cannot fence a foreign controller, DCS
writer, PostgreSQL node, or external infrastructure operator. Every external
side effect must be observed and reconciled before an interrupted step is retried.
"""
import contextlib
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import uuid


class StateError(ValueError):
    pass


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _proc(pid):
    try:
        raw = Path(f'/proc/{pid}/stat').read_text()
        fields = raw[raw.rfind(')')+2:].split()
        return int(fields[1]), fields[19]
    except FileNotFoundError:
        return None


def controller_identity():
    """Find the top ansible-playbook process, rather than a short-lived worker."""
    pid = os.getpid()
    owner = None
    while pid > 1:
        info = _proc(pid)
        if info is None:
            raise StateError('Cannot establish controller invocation identity')
        try:
            args = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')[:2]
        except FileNotFoundError:
            raise StateError('Controller process disappeared') from None
        if any(Path(os.fsdecode(arg)).name == 'ansible-playbook' for arg in args):
            owner = {'pid': pid, 'start': info[1]}
        pid = info[0]
    if owner is None:
        raise StateError('Cannot locate an ansible-playbook controller process')
    owner['boot'] = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    return owner


def lease_live(owner):
    if not isinstance(owner, dict) or set(owner) != {'pid', 'start', 'boot'} or type(owner['pid']) is not int or owner['pid'] <= 1 or not isinstance(owner['start'], str) or not owner['start'].isdigit() or not isinstance(owner['boot'], str):
        raise StateError('Invalid controller lease; investigate before continuing')
    if owner['boot'] != Path('/proc/sys/kernel/random/boot_id').read_text().strip():
        return False
    info = _proc(owner['pid'])
    return info is not None and info[1] == owner['start']


def _validate_owner(value):
    if (not isinstance(value, dict) or set(value) != {'pid', 'start', 'boot'}
            or type(value['pid']) is not int or value['pid'] <= 1
            or not isinstance(value['start'], str) or not value['start'].isdigit()
            or not isinstance(value['boot'], str) or not value['boot']):
        raise StateError('Invalid controller owner identity in lifecycle state')
    return value


def _private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
        raise StateError('Lifecycle state directory must be owned by the controller user and mode 0700')


def _read(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'r') as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600 or st.st_nlink != 1 or st.st_size > 1024*1024:
            raise StateError('Unsafe lifecycle state file ownership, mode or size')
        value = json.load(stream)
    if not isinstance(value, dict):
        raise StateError('Lifecycle state is not an object')
    return value


def _syncdir(directory):
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path, value):
    # Validate any existing path before atomic replacement, even when unchanged.
    _read(path)
    fd, tmp = tempfile.mkstemp(prefix='.state-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(_json(value) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        _syncdir(path.parent)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _identity(value):
    if not isinstance(value, dict) or set(value) != {'etcd_cluster_id', 'postgresql_system_id'}:
        raise StateError('Both exact cluster identities are required')
    for key, base, pattern in [('etcd_cluster_id', 16, r'[0-9a-f]{1,16}'), ('postgresql_system_id', 10, r'[0-9]{1,20}')]:
        v = value[key]
        if not isinstance(v, str) or not re.fullmatch(pattern, v) or not 0 < int(v, base) < 2**64 or v != (format(int(v, base), 'x') if base == 16 else str(int(v, base))):
            raise StateError('Invalid or noncanonical cluster identity')
    return value


def _validate_context(context):
    if not isinstance(context, dict) or set(context) != {'scope', 'namespace', 'vip', 'topology', 'read_vip', 'read_lag_bytes'} or not all(isinstance(context[k], str) and context[k] for k in ('scope', 'namespace', 'vip')) or not isinstance(context['topology'], dict) or not context['topology']:
        raise StateError('Invalid lifecycle context')
    if (context['read_vip'] is None) != (context['read_lag_bytes'] is None):
        raise StateError('Read endpoint requires both VIP and lag policy')
    if context['read_vip'] is not None and (not isinstance(context['read_vip'], str) or type(context['read_lag_bytes']) is not int or context['read_lag_bytes'] < 0):
        raise StateError('Invalid read endpoint policy')
    try:
        encoded = _json(context)
    except (TypeError, ValueError) as exc:
        raise StateError('Lifecycle context must be finite JSON data') from exc
    if len(encoded) > 512*1024:
        raise StateError('Lifecycle context is too large')
    return context


_CONTEXT_POLICY_KEYS = ('scope', 'namespace', 'vip', 'read_vip', 'read_lag_bytes')


def _validate_receipt(receipt, context, allow_topology_change=False):
    if not isinstance(receipt, dict) or set(receipt) != {'schema', 'context', 'state', 'identity', 'intent'} or receipt['schema'] != 1 or receipt['state'] not in ('bootstrapping', 'pending', 'complete'):
        raise StateError('Invalid lifecycle receipt')
    _validate_context(receipt['context'])
    if allow_topology_change:
        if any(receipt['context'][key] != context[key] for key in _CONTEXT_POLICY_KEYS):
            raise StateError('Cluster identity scope or endpoint policy differs from the committed receipt')
    elif receipt['context'] != context:
        raise StateError('Desired topology or endpoint differs from recorded state; a guarded membership transaction is required')
    if receipt['state'] == 'bootstrapping':
        if receipt['identity'] is not None or receipt['intent'] != 'fresh':
            raise StateError('Invalid initial bootstrap receipt')
    else:
        _identity(receipt['identity'])
        if receipt['intent'] not in ('existing', 'fresh'):
            raise StateError('Invalid lifecycle receipt intent')
    return receipt


def _reject_sensitive_fields(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str) and re.search(r'(password|secret|token|credential|private[_-]?key|authorization)', key, re.I):
                raise StateError('Transaction plans and evidence must never contain credentials or private keys')
            _reject_sensitive_fields(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _reject_sensitive_fields(item)


def _plan_material(scope, vip, previous, desired, identity):
    return {
        'scope': scope,
        'vip': vip,
        'previous': previous,
        'desired': desired,
        'etcd_cluster_id': identity['etcd_cluster_id'],
        'postgresql_system_id': identity['postgresql_system_id'],
    }


def _validate_plan(plan, previous_context, desired_context, identity):
    if not isinstance(plan, dict) or set(plan) != {'plan_id', 'plan_hash', 'roles', 'steps', 'retirement_addresses', 'execution_supported'}:
        raise StateError('Invalid role transition plan schema')
    if not isinstance(plan['plan_id'], str) or not re.fullmatch(r'[0-9a-f]{64}', plan['plan_id']):
        raise StateError('Invalid role transition plan identity')
    material = _plan_material(previous_context['scope'], previous_context['vip'],
                              previous_context['topology'], desired_context['topology'], identity)
    expected_id = hashlib.sha256(_json(material).encode()).hexdigest()
    if plan['plan_id'] != expected_id:
        raise StateError('Role transition plan does not match the pinned cluster and inventory')
    if not isinstance(plan['plan_hash'], str) or not re.fullmatch(r'[0-9a-f]{64}', plan['plan_hash']):
        raise StateError('Invalid role transition plan content hash')
    plan_content = {key: value for key, value in plan.items() if key != 'plan_hash'}
    if hashlib.sha256(_json(plan_content).encode()).hexdigest() != plan['plan_hash']:
        raise StateError('Role transition plan content hash mismatch')
    _reject_sensitive_fields(plan)
    if not isinstance(plan['roles'], dict) or set(plan['roles']) != {'postgresql', 'etcd', 'load_balancer'}:
        raise StateError('Invalid role transition delta')
    for role, delta in plan['roles'].items():
        if not isinstance(delta, dict) or set(delta) != {'add', 'remove', 'retain'}:
            raise StateError('Invalid role transition delta')
        for key, names in delta.items():
            if not isinstance(names, list) or any(not isinstance(name, str) for name in names) or names != sorted(set(names)):
                raise StateError('Role transition members must be sorted unique host names')
        old_members = {name for name, node in previous_context['topology'].items() if node[role]}
        new_members = {name for name, node in desired_context['topology'].items() if node[role]}
        expected_delta = {
            'add': sorted(new_members - old_members),
            'remove': sorted(old_members - new_members),
            'retain': sorted(old_members & new_members),
        }
        if delta != expected_delta:
            raise StateError('Role transition delta does not match the previous and desired topology')
    expected_retirements = {
        name: previous_context['topology'][name]['address']
        for name in sorted(previous_context['topology'])
        if any(name in plan['roles'][role]['remove'] for role in ('postgresql', 'etcd', 'load_balancer'))
    }
    if plan['retirement_addresses'] != expected_retirements:
        raise StateError('Retirement address map does not match removed inventory members')
    steps = plan['steps']
    if not isinstance(steps, list) or not steps or len(steps) > 256:
        raise StateError('A membership transaction requires 1 to 256 ordered steps')
    for index, step in enumerate(steps, 1):
        if not isinstance(step, dict) or step.get('id') != index or not isinstance(step.get('action'), str) or not re.fullmatch(r'[a-z][a-z0-9_]{1,95}', step['action']):
            raise StateError('Invalid or unordered membership transaction step')
        try:
            if len(_json(step)) > 8192:
                raise StateError('Membership transaction step is too large')
        except (TypeError, ValueError) as exc:
            raise StateError('Membership transaction steps must be finite JSON data') from exc
    if plan['execution_supported'] is not False:
        raise StateError('A topology-changing planner result must remain explicitly unsupported until its executor is qualified')
    return plan


def _journal_immutable(journal):
    keys = ('schema', 'plan_id', 'transaction_id', 'scope', 'namespace', 'identity', 'previous_context', 'desired_context', 'plan')
    return {key: journal[key] for key in keys}


def _journal_hash(journal):
    return hashlib.sha256(_json(_journal_immutable(journal)).encode()).hexdigest()


def _journal_state_hash(journal):
    keys = ('state', 'owner', 'created_at', 'updated_at', 'steps', 'commit_evidence')
    return hashlib.sha256(_json({key: journal[key] for key in keys}).encode()).hexdigest()


def _validate_evidence(evidence, identity):
    required = {'observer', 'identity', 'precondition', 'expected', 'observed'}
    if not isinstance(evidence, dict) or set(evidence) != required:
        raise StateError('Step evidence must include observer, identity, precondition, expected and observed')
    _reject_sensitive_fields(evidence)
    if not isinstance(evidence['observer'], str) or not evidence['observer'].strip() or evidence['identity'] != identity:
        raise StateError('Step evidence is missing its observer or pinned cluster identity')
    if any(evidence[key] is None for key in ('precondition', 'expected', 'observed')):
        raise StateError('Step evidence must include non-null precondition, expected and observed states')
    try:
        if len(_json(evidence)) > 128*1024:
            raise StateError('Step evidence is too large')
    except (TypeError, ValueError) as exc:
        raise StateError('Step evidence must be finite JSON data') from exc
    return evidence


def _validate_commit_evidence(evidence, identity, desired_context):
    required = {'observer', 'identity', 'expected_topology', 'observed_topology', 'checks'}
    if not isinstance(evidence, dict) or set(evidence) != required:
        raise StateError('Commit evidence must include observer, identity, expected/observed topology and checks')
    _reject_sensitive_fields(evidence)
    if not isinstance(evidence['observer'], str) or not evidence['observer'].strip() or evidence['identity'] != identity:
        raise StateError('Commit evidence does not match the pinned cluster identity')
    if evidence['expected_topology'] != desired_context['topology'] or evidence['observed_topology'] != evidence['expected_topology']:
        raise StateError('Observed live topology does not exactly match the desired inventory')
    if (not isinstance(evidence['checks'], dict) or not evidence['checks']
            or any(not isinstance(name, str) or not name or value is not True
                   for name, value in evidence['checks'].items())):
        raise StateError('Commit requires named final verification checks, all explicitly true')
    try:
        if len(_json(evidence)) > 256*1024:
            raise StateError('Commit evidence is too large')
    except (TypeError, ValueError) as exc:
        raise StateError('Commit evidence must be finite JSON data') from exc
    return evidence


class Store:
    def __init__(self, directory, context, owner, live=lease_live):
        self.directory = Path(directory)
        self.context = _validate_context(context)
        self.owner = owner
        self.live = live
        _private_dir(self.directory)
        key = hashlib.sha256(_json([context['namespace'], context['scope']]).encode()).hexdigest()
        self.key = key
        self.lease = self.directory / 'controller.lease'
        self.receipt = self.directory / (key + '.json')
        self.lock = self.directory / 'controller.lock'
        self.transactions_dir = self.directory / 'transactions'
        _private_dir(self.transactions_dir)
        self.active_transaction_file = self.directory / (key + '.active.json')

    @contextlib.contextmanager
    def _locked(self):
        fd = os.open(self.lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600 or st.st_nlink != 1:
                raise StateError('Unsafe lifecycle lock')
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _journal_path(self, plan_id, transaction_id):
        if not isinstance(plan_id, str) or not re.fullmatch(r'[0-9a-f]{64}', plan_id):
            raise StateError('Invalid transaction plan identifier')
        if not isinstance(transaction_id, str) or not re.fullmatch(r'[0-9a-f]{32}', transaction_id):
            raise StateError('Invalid transaction instance identifier')
        return self.transactions_dir / (self.key + '.' + plan_id + '.' + transaction_id + '.json')

    def _load_active_transaction(self):
        pointer = _read(self.active_transaction_file)
        pointed = None
        if pointer is not None:
            if set(pointer) != {'schema', 'plan_id', 'transaction_id'} or pointer['schema'] != 1:
                raise StateError('Invalid active transaction pointer')
            pointed = _read(self._journal_path(pointer['plan_id'], pointer['transaction_id']))
            if pointed is None:
                raise StateError('Active transaction journal is missing')
            self._validate_journal(pointed)
            if pointed['plan_id'] != pointer['plan_id']:
                raise StateError('Active transaction pointer does not match its journal')

        # Scan for an uncommitted journal that may have been fsynced immediately
        # before a controller crash prevented publication of the active pointer.
        pending = []
        for path in sorted(self.transactions_dir.glob(self.key + '.*.json')):
            journal = _read(path)
            if journal is None:
                continue
            if path != self._journal_path(journal.get('plan_id'), journal.get('transaction_id')):
                raise StateError('Transaction journal filename does not match its immutable identity')
            if journal['state'] == 'committed':
                continue
            self._validate_journal(journal)
            if pointed is None or journal['plan_id'] != pointed['plan_id']:
                pending.append(journal)
        if len(pending) > 1:
            raise StateError('Multiple uncommitted transaction journals exist; manual state investigation is required')
        if pending:
            if pointed is not None and pointed['state'] != 'committed':
                raise StateError('Active pointer and orphan transaction journals disagree; manual state investigation is required')
            journal = pending[0]
            _write(self.active_transaction_file, {'schema': 1, 'plan_id': journal['plan_id'], 'transaction_id': journal['transaction_id']})
            return journal
        return pointed

    def _validate_journal(self, journal):
        required = {
            'schema', 'plan_id', 'transaction_id', 'plan_hash', 'scope', 'namespace', 'identity',
            'previous_context', 'desired_context', 'plan', 'state', 'owner',
            'created_at', 'updated_at', 'steps', 'commit_evidence', 'state_hash',
        }
        if not isinstance(journal, dict) or set(journal) != required or journal['schema'] != 1:
            raise StateError('Invalid membership transaction journal schema')
        if not isinstance(journal['transaction_id'], str) or not re.fullmatch(r'[0-9a-f]{32}', journal['transaction_id']):
            raise StateError('Invalid transaction instance identifier')
        if journal['scope'] != self.context['scope'] or journal['namespace'] != self.context['namespace']:
            raise StateError('Transaction journal belongs to another cluster scope')
        _identity(journal['identity'])
        _validate_context(journal['previous_context'])
        _validate_context(journal['desired_context'])
        for key in _CONTEXT_POLICY_KEYS:
            if journal['previous_context'][key] != journal['desired_context'][key]:
                raise StateError('Transaction cannot change cluster identity scope or endpoint policy')
        if any(journal['desired_context'][key] != self.context[key] for key in _CONTEXT_POLICY_KEYS):
            raise StateError('Transaction endpoint policy differs from the current inventory')
        _validate_plan(journal['plan'], journal['previous_context'], journal['desired_context'], journal['identity'])
        if (journal['plan_id'] != journal['plan']['plan_id']
                or journal['plan_hash'] != _journal_hash(journal)
                or journal['state_hash'] != _journal_state_hash(journal)):
            raise StateError('Membership transaction journal integrity check failed')
        if journal['state'] not in ('prepared', 'in_progress', 'needs_reconciliation', 'ready_to_commit', 'committed'):
            raise StateError('Invalid membership transaction state')
        _validate_owner(journal['owner'])
        if not isinstance(journal['created_at'], str) or not isinstance(journal['updated_at'], str):
            raise StateError('Invalid membership transaction metadata')
        if not isinstance(journal['steps'], list) or len(journal['steps']) != len(journal['plan']['steps']):
            raise StateError('Membership transaction journal step count mismatch')
        allowed = {'pending', 'running', 'verified', 'uncertain'}
        for index, (step, definition) in enumerate(zip(journal['steps'], journal['plan']['steps']), 1):
            if not isinstance(step, dict) or set(step) != {'id', 'definition', 'status', 'attempts', 'owner', 'evidence', 'recovery_note'}:
                raise StateError('Invalid transaction step journal schema')
            if step['id'] != index or step['definition'] != definition or step['status'] not in allowed or type(step['attempts']) is not int or step['attempts'] < 0:
                raise StateError('Invalid transaction step journal state')
            if step['status'] == 'verified':
                _validate_evidence(step['evidence'], journal['identity'])
                if step['evidence']['expected'] != step['evidence']['observed']:
                    raise StateError('Verified step evidence does not match its expected state')
            elif step['evidence'] is not None:
                _validate_evidence(step['evidence'], journal['identity'])
            if step['owner'] is not None:
                _validate_owner(step['owner'])
            if step['recovery_note'] is not None and not isinstance(step['recovery_note'], str):
                raise StateError('Invalid transaction recovery note')
        if journal['state'] in ('ready_to_commit', 'committed'):
            if any(s['status'] != 'verified' for s in journal['steps']):
                raise StateError('Finalizing transaction contains unverified steps')
            _validate_commit_evidence(journal['commit_evidence'], journal['identity'], journal['desired_context'])
        elif journal['commit_evidence'] is not None:
            raise StateError('Unfinalized transaction contains commit evidence')
        return journal

    def _write_journal(self, journal):
        journal['updated_at'] = _now()
        journal['state_hash'] = _journal_state_hash(journal)
        self._validate_journal(journal)
        _write(self._journal_path(journal['plan_id'], journal['transaction_id']), journal)
        _write(self.active_transaction_file, {'schema': 1, 'plan_id': journal['plan_id'], 'transaction_id': journal['transaction_id']})

    def _refresh_journal_state(self, journal):
        statuses = [step['status'] for step in journal['steps']]
        if 'uncertain' in statuses:
            journal['state'] = 'needs_reconciliation'
        elif 'running' in statuses or 'verified' in statuses:
            journal['state'] = 'in_progress'
        else:
            journal['state'] = 'prepared'

    def active_transaction(self):
        with self._locked():
            return self._load_active_transaction()

    def _transaction_begin(self, receipt, plan):
        if receipt is None or receipt['state'] != 'complete':
            raise StateError('A completed, identity-pinned cluster receipt is required before membership changes')
        identity = receipt['identity']
        previous_context = receipt['context']
        active = self._load_active_transaction()
        if active is not None and active['state'] != 'committed':
            if active['plan_id'] != plan['plan_id']:
                raise StateError('Another membership transaction is active; do not replace or edit its inventory target')
            _validate_plan(plan, active['previous_context'], active['desired_context'], active['identity'])
            if plan != active['plan']:
                raise StateError('Supplied role transition plan differs from the immutable active journal')
            if receipt['state'] != 'complete' or receipt['identity'] != active['identity'] or receipt['context'] not in (active['previous_context'], active['desired_context']):
                raise StateError('Cluster receipt differs from the active membership transaction')
            if active['state'] not in ('ready_to_commit',) and receipt['context'] != active['previous_context']:
                raise StateError('Receipt advanced before all transaction steps were verified')
            return False, active
        if previous_context == self.context:
            raise StateError('No topology change exists; a membership transaction is unnecessary')
        _validate_plan(plan, previous_context, self.context, identity)
        transaction_id = uuid.uuid4().hex
        path = self._journal_path(plan['plan_id'], transaction_id)
        existing = _read(path)
        if existing is not None:
            self._validate_journal(existing)
            if existing['state'] != 'committed':
                if existing['plan_id'] != plan['plan_id'] or existing['transaction_id'] != transaction_id:
                    raise StateError('Existing transaction journal filename does not match its immutable identity')
                # Recover the narrow crash window after the journal file was fsynced
                # but before the active pointer was atomically replaced.
                _write(self.active_transaction_file, {'schema': 1, 'plan_id': plan['plan_id'], 'transaction_id': transaction_id})
                return False, existing
        journal = {
            'schema': 1,
            'plan_id': plan['plan_id'],
            'transaction_id': transaction_id,
            'plan_hash': '',
            'state_hash': '',
            'scope': self.context['scope'],
            'namespace': self.context['namespace'],
            'identity': identity,
            'previous_context': previous_context,
            'desired_context': self.context,
            'plan': plan,
            'state': 'prepared',
            'owner': self.owner,
            'created_at': _now(),
            'updated_at': _now(),
            'commit_evidence': None,
            'steps': [
                {'id': step['id'], 'definition': step, 'status': 'pending',
                 'attempts': 0, 'owner': None, 'evidence': None, 'recovery_note': None}
                for step in plan['steps']
            ],
        }
        journal['plan_hash'] = _journal_hash(journal)
        self._write_journal(journal)
        return True, journal

    def _transaction_step(self, journal, action, step_id=None, evidence=None, resolution=None):
        if journal is None or journal['state'] == 'committed':
            raise StateError('No active membership transaction is available')
        if type(step_id) is not int or step_id < 1 or step_id > len(journal['steps']):
            raise StateError('Invalid membership transaction step ID')
        step = journal['steps'][step_id - 1]
        if action == 'transaction_start_step':
            if step['status'] == 'verified':
                return False, journal
            if step['status'] != 'pending':
                raise StateError('Step is running or uncertain; re-observe it before any retry')
            if any(previous['status'] != 'verified' for previous in journal['steps'][:step_id - 1]):
                raise StateError('Membership transaction steps must execute and verify in order')
            step['status'] = 'running'
            step['attempts'] += 1
            step['owner'] = self.owner
            step['evidence'] = None
            step['recovery_note'] = None
        elif action == 'transaction_verify_step':
            if step['status'] != 'running' or step['owner'] != self.owner:
                raise StateError('Only the current invocation may verify its running transaction step')
            evidence = _validate_evidence(evidence, journal['identity'])
            if evidence['expected'] != evidence['observed']:
                raise StateError('Step verification failed: observed state differs from the expected state')
            step['status'] = 'verified'
            step['evidence'] = evidence
        elif action == 'transaction_resolve_step':
            if step['status'] not in ('running', 'uncertain'):
                raise StateError('Only a running or interrupted step can be reconciled')
            evidence = _validate_evidence(evidence, journal['identity'])
            if resolution == 'applied':
                if evidence['expected'] != evidence['observed']:
                    raise StateError('Cannot resolve as applied: observed state differs from the expected state')
                step['status'] = 'verified'
                step['evidence'] = evidence
                step['recovery_note'] = None
            elif resolution == 'not_applied':
                if evidence['precondition'] != evidence['observed'] or evidence['expected'] == evidence['observed']:
                    raise StateError('Cannot retry: the original precondition is not exactly observed')
                step['status'] = 'pending'
                step['evidence'] = evidence
                step['owner'] = None
                step['recovery_note'] = 'Independent observation proved the step was not applied; a later invocation may retry it.'
            elif resolution == 'unknown':
                step['status'] = 'uncertain'
                step['evidence'] = evidence
                step['recovery_note'] = 'Observed state is neither the exact precondition nor the exact target; manual investigation is required.'
            else:
                raise StateError('Resolution must be applied, not_applied or unknown')
        else:
            raise StateError('Unknown transaction step action')
        self._refresh_journal_state(journal)
        journal['owner'] = self.owner
        self._write_journal(journal)
        return True, journal

    def _transaction_commit(self, receipt, journal, evidence):
        if receipt is None or receipt['state'] != 'complete' or journal is None:
            raise StateError('A completed pinned receipt and active transaction are required')
        if journal['state'] == 'committed':
            return False, journal
        if journal['state'] != 'ready_to_commit':
            if any(step['status'] != 'verified' for step in journal['steps']):
                raise StateError('Cannot commit while any transaction step is pending, running or uncertain')
            evidence = _validate_commit_evidence(evidence, journal['identity'], journal['desired_context'])
            journal['state'] = 'ready_to_commit'
            journal['owner'] = self.owner
            journal['commit_evidence'] = evidence
            # Persist final evidence before updating the receipt. This makes both
            # sides of the two-file commit window safely recoverable.
            self._write_journal(journal)
        elif evidence is not None:
            _validate_commit_evidence(evidence, journal['identity'], journal['desired_context'])
        target = dict(schema=1, context=journal['desired_context'], state='complete',
                      identity=journal['identity'], intent=receipt['intent'])
        if receipt != target:
            if receipt['context'] not in (journal['previous_context'], journal['desired_context']) or receipt['identity'] != journal['identity']:
                raise StateError('Receipt changed outside the active membership transaction')
            _write(self.receipt, target)
        journal['state'] = 'committed'
        journal['owner'] = self.owner
        self._write_journal(journal)
        return True, journal

    def run(self, action, identity=None, intent='existing', bootstrap_proven=False,
            plan=None, step_id=None, evidence=None, resolution=None):
        transaction_actions = {
            'transaction_begin', 'transaction_status', 'transaction_start_step',
            'transaction_verify_step', 'transaction_resolve_step', 'transaction_commit',
        }
        allow_topology_change = action in transaction_actions or action in ('acquire', 'release')
        with self._locked():
            lease = _read(self.lease)
            receipt = _read(self.receipt)
            if receipt is not None:
                _validate_receipt(receipt, self.context, allow_topology_change=allow_topology_change)
            journal = self._load_active_transaction()
            if action == 'acquire':
                if journal is not None and journal['state'] != 'committed':
                    if journal['desired_context'] != self.context:
                        raise StateError('An unfinished transaction exists; restore its exact desired inventory before resuming')
                if lease is not None and lease != self.owner and self.live(lease):
                    raise StateError('Another reconcile invocation owns this cluster on this controller')
                if lease != self.owner:
                    _write(self.lease, self.owner)
                if journal is not None and journal['state'] == 'ready_to_commit':
                    if receipt is None or receipt['state'] != 'complete' or receipt['identity'] != journal['identity'] or receipt['context'] not in (journal['previous_context'], journal['desired_context']):
                        raise StateError('Finalizing transaction does not match the pinned receipt; investigate before continuing')
                    target = dict(schema=1, context=journal['desired_context'], state='complete',
                                  identity=journal['identity'], intent=receipt['intent'])
                    if receipt != target:
                        _write(self.receipt, target)
                    journal['state'] = 'committed'
                    journal['owner'] = self.owner
                    self._write_journal(journal)
                    receipt = target
                elif journal is not None and journal['state'] == 'committed':
                    if receipt is None or receipt['context'] != journal['desired_context'] or receipt['identity'] != journal['identity']:
                        raise StateError('Committed transaction and cluster receipt disagree')
                elif journal is not None:
                    if (receipt is None or receipt['state'] != 'complete'
                            or receipt['identity'] != journal['identity']
                            or receipt['context'] != journal['previous_context']):
                        raise StateError('Active membership transaction no longer matches its last committed receipt')
                    changed = False
                    for step in journal['steps']:
                        if step['status'] == 'running' and step['owner'] != self.owner:
                            step['status'] = 'uncertain'
                            step['recovery_note'] = 'The previous controller stopped while this step was running. Observe the external system before retrying.'
                            changed = True
                    if changed:
                        self._refresh_journal_state(journal)
                        journal['owner'] = self.owner
                        self._write_journal(journal)
                return False, receipt
            if lease != self.owner:
                raise StateError('This invocation does not own the controller lease')
            if action == 'release':
                if journal is not None and any(step['status'] == 'running' for step in journal['steps']):
                    raise StateError('Cannot release the controller lease while a transaction step is running')
                self.lease.unlink()
                _syncdir(self.directory)
                return False, receipt
            if action == 'fresh_intent':
                if receipt is not None:
                    raise StateError('A prior receipt exists; refusing new cluster bootstrap')
                target = dict(schema=1, context=self.context, state='bootstrapping', identity=None, intent='fresh')
            elif action in ('pin', 'begin_repair', 'complete'):
                if action == 'complete' and journal is not None and journal['state'] != 'committed':
                    raise StateError('A membership transaction must be committed before lifecycle finalization')
                identity = _identity(identity)
                if receipt is not None and receipt['state'] == 'bootstrapping':
                    if action != 'pin' or bootstrap_proven is not True:
                        raise StateError('Interrupted fresh bootstrap is not automatically adoptable')
                    intent = 'fresh'
                elif receipt is not None and receipt['identity'] != identity:
                    raise StateError('Live cluster IDs differ from the recorded identities')
                elif receipt is not None:
                    intent = receipt['intent']
                elif action in ('complete', 'begin_repair'):
                    raise StateError('Cannot finalize an operation before pinning identities')
                target = dict(schema=1, context=self.context,
                              state='complete' if action == 'complete' or (action == 'pin' and receipt and receipt['state'] == 'complete') else 'pending',
                              identity=identity, intent=intent)
            elif action in transaction_actions:
                if action == 'transaction_begin':
                    changed, journal = self._transaction_begin(receipt, plan)
                elif action == 'transaction_status':
                    if journal is None:
                        raise StateError('No membership transaction journal exists')
                    changed = False
                elif action in ('transaction_start_step', 'transaction_verify_step', 'transaction_resolve_step'):
                    changed, journal = self._transaction_step(journal, action, step_id, evidence, resolution)
                elif action == 'transaction_commit':
                    changed, journal = self._transaction_commit(receipt, journal, evidence)
                    receipt = _read(self.receipt)
                else:
                    raise StateError('Unknown transaction action')
                self.last_transaction = journal
                return changed, receipt
            else:
                raise StateError('Unknown lifecycle state action')
            changed = receipt != target
            if changed:
                _write(self.receipt, target)
            return changed, target


try:
    from ansible.plugins.action import ActionBase
except ImportError:
    ActionBase = object  # Offline tests use the same Store implementation.


class ActionModule(ActionBase):
    TRANSFERS_FILES = False
    _supports_check_mode = False

    def run(self, tmp=None, task_vars=None):
        result = super().run(tmp, task_vars or {})
        args = self._task.args
        try:
            if self._task.check_mode:
                raise StateError('Lifecycle state cannot run in check mode')
            allowed = {'action', 'context', 'identity', 'intent', 'bootstrap_proven',
                       'plan', 'step_id', 'evidence', 'resolution'}
            if set(args) - allowed:
                raise StateError('Unknown lifecycle state argument')
            store = Store(Path.home() / '.local/state/postgresql-platform', args['context'], controller_identity())
            changed, receipt = store.run(
                args['action'], args.get('identity'), args.get('intent', 'existing'),
                args.get('bootstrap_proven', False), args.get('plan'), args.get('step_id'),
                args.get('evidence'), args.get('resolution'),
            )
            result.update(changed=changed, receipt=receipt)
            if args['action'] == 'acquire' or args['action'].startswith('transaction_'):
                result['transaction'] = store.active_transaction()
        except (StateError, OSError, ValueError, KeyError, TypeError) as exc:
            result.update(failed=True, msg=str(exc))
        return result
