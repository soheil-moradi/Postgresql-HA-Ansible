# 🧾 Membership Transaction Journal

**Status:** Implemented as a controller-local state machine and integrated into the canonical preflight path. Membership side effects remain disabled and are not release-qualified.

## Purpose

A role change in inventory is a topology transaction, not an ordinary configuration update. A controller must retain the last committed topology, record the exact desired topology, and make progress durable before it changes etcd, PostgreSQL/Patroni, HAProxy or Keepalived.

The journal is designed to prevent an interrupted command from blindly repeating an uncertain external operation.

## Operator contract

Keep using the same canonical command:

```bash
ansible-playbook -i inventory.yml playbooks/reconcile.yml
```

The operator edits only the private inventory and private Vault values. When a completed cluster's role topology differs from its committed receipt, the canonical entry point:

1. acquires the controller-local lease;
2. compares the pinned old topology with the desired inventory;
3. builds a deterministic, content-hashed transition plan;
4. writes an immutable transaction journal before any managed-host task;
5. stops before running a membership side effect while the executor is not qualified.

The stop is intentional. The current implementation does **not** claim to scale or retire PostgreSQL, etcd or load-balancer members. It records the transaction safely so the next implementation stage can execute and resume it without changing the operator interface.

Do not delete the receipt, active transaction pointer, transaction journal, or controller state directory to bypass this guard. Keep the exact desired inventory while a transaction is active.

## State location and protection

State is stored on the authorized Linux controller under:

```text
~/.local/state/postgresql-platform/
├── controller.lease
├── controller.lock
├── <cluster-key>.json
├── <cluster-key>.active.json
└── transactions/
    └── <cluster-key>.<plan-id>.<transaction-id>.json
```

- Directories must be owned by the controller user and mode `0700`.
- State and journal files must be regular files owned by that user and mode `0600`.
- Symlinks, hard-linked state files, oversized files and malformed JSON are rejected.
- State updates use a temporary file, `fsync`, atomic replacement and directory `fsync`.
- A stable SHA-256 plan ID binds the old and desired role maps to the pinned etcd cluster ID and PostgreSQL system identifier. Each execution attempt also receives a unique transaction ID, so repeating the same topology transition later preserves the prior journal. A separate plan-content hash covers the generated role deltas and ordered steps; a journal-state hash covers mutable step status, attempt counts, owner and evidence after each atomic update.
- The journal hashes detect accidental or inconsistent edits, but are not cryptographic authentication. A privileged local user can alter local files and recompute hashes.

## Step state machine

```mermaid
stateDiagram-v2
    [*] --> Pending
    Pending --> Running: persist before external action
    Running --> Verified: exact expected state observed
    Running --> Uncertain: controller exits or loses ownership
    Uncertain --> Verified: observer proves target state
    Uncertain --> Pending: observer proves exact precondition
    Uncertain --> Uncertain: state is partial or ambiguous
    Verified --> [*]: continue to next ordered step
```

Each step stores its immutable definition, status, attempt count, controller owner, and last structured evidence. Steps are sequential: a later step cannot start until all earlier steps are verified.

A step can be verified only when the observed state exactly equals its expected state and the evidence carries the pinned cluster identity. An interrupted step is never retried automatically:

- `applied`: observed state exactly equals the expected target; mark verified.
- `not_applied`: observed state exactly equals the original precondition; return to pending so a later invocation may retry.
- `unknown`: state is partial, contradictory or ambiguous; keep it uncertain and stop for investigation.

The journal can be committed only after every step is verified and final observed role membership exactly equals the desired inventory. Commit evidence is persisted before the receipt update; the next invocation can finish either side of the two-file commit window after a controller crash. Commit updates the cluster receipt only after those checks pass.

## Important boundaries

- The lease is local to one Linux controller and one OS user. It is not a distributed lock and does not fence a second controller or an external API writer.
- Patroni's dynamic configuration API has no compare-and-swap transaction. The guarded HBA primitive still requires an independently enforced single writer and exact preimage/readback checks.
- Structured evidence is supplied by the Ansible workflow. The future executor must derive it from fresh live observations; an assertion or operator-entered value alone is not proof.
- If a controller exits during an external side effect, the next run marks that step uncertain. Do not manually edit the journal or retry the underlying command without observing DCS membership, Patroni membership, endpoint ownership and the relevant service state.
- Changing endpoint policy (RW/RO VIP or lag threshold), changing a host address in place, or replacing a machine identity is a separate guarded transition and remains blocked.
- No live etcd, PostgreSQL, Patroni, HAProxy or Keepalived operation is executed by this journal implementation.

## Validation

Offline tests cover journal creation, plan integrity, step ordering, exact precondition/target resolution, interrupted-step recovery, inventory mismatch, symlink/tamper rejection, lease handling and commit ordering. They do not emulate a real DCS or database cluster.

Before enabling the membership executor, run Ansible Core 2.19 syntax/runtime checks and failure-injection integration tests on disposable VMs. The executor must implement independent live observers for every step and must not treat a local lease as external fencing.
