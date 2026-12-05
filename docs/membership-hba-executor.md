# Membership and guarded HBA checkpoint

**Status:** Development only — not a release candidate or a deployment procedure.

This change restores the read-only role-difference planner from the previously reported design and adds a guarded DCS HBA execution primitive. It applies to the verified file versions at GitHub commit `84fa557feaef61e3a55508d3306d602ce6f37120`. The complete 177-file GitHub baseline has now been recovered and verified by its exact Git tree hash (`b46b66793ebd825fde7be29646e049e789d8e6dd`). This integrated slice is not a recovered copy of the earlier cumulative candidate.

## Contract

- `reconcile_role_transition_plan` compares the last verified topology with desired topology, preserves retirement addresses, calculates intermediate voting majorities and generates a stable plan ID. It continues to report `execution_supported: false` for any membership change. Current and prospective *live* quorum must still be independently verified.
- `reconcile_membership_hba_transition` calculates exact `/32` SCRAM membership grants. It accepts an ordered dynamic rule list and a previous and desired role map, preserves unrelated rule strings/order, and returns `before`, `prepare`, `final`, `add` and `remove`. The caller must prove that the old contiguous block is owned by the platform and that proposed source grants do not override unrelated access restrictions. `require_tls: true` selects `hostssl` grants; this is not a TLS activation mechanism. The model is IPv4 and the current 3/5-voter qualification policy; these are not unconditional product limits.
- Existing `patroni_dynamic_config` callers retain the unguarded managed-subset behavior. For future internal membership execution, supplying `expected_pg_hba` activates the explicit guarded path. It only accepts `desired.postgresql.pg_hba`, requires `exclusive_writer_verified: true`, checks the whole ordered preimage twice before the PATCH and verifies readback. If the exact target already exists it does not PATCH again. If the state differs from both preimage and target it stops. It does not infer a dynamic list from bootstrap or automatically overwrite an ambiguous state. Check mode does not PATCH.

```mermaid
flowchart TD
    A[Verified cluster identity, authorized plan and exclusive writer] --> B[Persist before and prepare rule lists]
    B --> C[Guarded additive PATCH and readback]
    C --> D[Verify effective HBA and authentication on all affected hosts]
    D --> E[Join or move roles, verify service, safely retire old roles]
    E --> F[Guarded final PATCH and readback]
    F --> G[Verify effective access and commit verified state]
```

The diagram shows the future complete transaction. The deterministic planner, guarded API primitive and controller-local durable transaction journal are implemented. The canonical entry point now records topology-change intent and stops before any membership side effect. The end-to-end membership executor is still not implemented. For the additive phase the expected list is `before` and desired is `prepare`; for the final phase the expected list is `prepare` and desired is `final`. If the additive stage is a no-op (e.g. pure retirement), its lists can be identical; finalization still requires independent retirement evidence. The canonical path now persists an immutable, content-hashed plan and ordered step journal before it could act. A future executor must additionally verify live identity, enforce exclusive ownership, and verify effective PostgreSQL HBA and authentication after each stage. A boolean assertion is not a lock, proof of fencing or authorization. Patroni's config API is not treated as a compare-and-swap transaction: repeated GETs narrow but do not eliminate the race with an external writer. A failed PATCH or readback can have an uncertain outcome. Re-observe exact state before proceeding. Never blindly retry or roll back.

## Durable transaction journal

The journal stores the pinned identity, previous and desired role maps, immutable ordered plan, per-step status/attempt count, controller owner and structured evidence. It uses atomic replace plus `fsync`, private `0700`/`0600` state paths, symlink/hard-link rejection and an active-transaction pointer. An interrupted `running` step becomes `uncertain` on the next controller invocation. It can return to `pending` only after an observer proves the exact original precondition, or become `verified` only after the exact target is observed. The journal and receipt are committed only after all steps and final topology checks are verified. This is a local-controller journal, not a distributed lock or fencing mechanism. See [Transaction Journal](transaction-journal.md).

## Evidence for the current development tree

- 25 targeted membership/HBA tests pass, including real loopback HTTP requests to a simulated Patroni config API. The fixture is not a real Patroni or PostgreSQL process.
- 21 transaction-journal tests pass, covering immutable plans, step ordering, interrupted operations, exact-state resolution, crash-window recovery, tamper/symlink rejection and commit behavior.
- The full available suite currently contains 193 tests: 186 pass and 7 are skipped, with no failures or errors. Six skips require Ansible runtime; one requires isolated PostgreSQL integration dependencies.
- No real Ansible, DCS membership change, PostgreSQL authentication change, or managed-node operation was executed. No remote change, commit, push or lab change was made.

## Remaining work

Implement the membership side-effect executor against the durable journal, including independently observed etcd learner promotion/removal, PostgreSQL replica join/retirement, controlled LB cutover, and guarded HBA prepare/finalize. The journal is controller-local and is not a distributed single-writer mechanism; external fencing and writer exclusion must be established separately. Repeat the full available suite for every future change. Validate live DCS/PG identity and exact old HBA ownership, policy shadowing, effective rule application and authentication, then stage membership changes. Complete independent role recovery, fresh deployment, scale-out/in, LB migration, storage/clone resume, RW/RO routing and supporting service acceptance criteria. Do not deploy this development checkpoint to the existing lab.
