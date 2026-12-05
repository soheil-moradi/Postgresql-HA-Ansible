# Release Readiness Audit — Development Candidate

**Audit baseline:** unified candidate derived from `84fa557feaef61e3a55508d3306d602ce6f37120`
**Audit date:** 2026-12-05
**Status:** Not a Release Candidate; managed-node runtime qualification is blocked by missing Ansible in the authoring environment.

## Verified in this workspace

- The prior full-source archive and all four published checksums validate.
- The previous audit candidate contained 186 files. The current development tree contains 188 tracked files, including the transaction-journal implementation, tests and documentation.
- The prior suite ran 165 tests: 159 passed, 6 skipped, no failures.
- The current suite runs 193 tests: 186 passed, 7 skipped, no failures.
- All YAML/YML files in the previous audit candidate parsed with PyYAML. All 98 YAML/YML files parse with PyYAML and all 15 Jinja templates parse. Ansible semantic validation remains pending.
- Python source compilation and Bash syntax checks pass.
- The public inventory examples now cover 3, 5, 7, 8 and 9 VMs using role groups and RFC 5737 documentation addresses.

## Corrected during this audit

1. The final Reconcile SQL verification ran `psql` on every load balancer, but the existing-cluster path installed `postgresql-client-16` only on a recovering LB. A healthy LB without `psql` could therefore fail the final verification. The canonical path now ensures the client package is present on every declared LB before final endpoint checks.
2. Inventory preflight previously accepted any odd etcd count of three or more, while the lifecycle role-map validator only accepted three or five. Preflight now uses the same supported 3/5 voter policy.
3. The Reconcile policy error text incorrectly said fresh deployment was unsupported even though an explicitly authorized pristine-lab bootstrap path exists. The policy text now describes the actual boundary.
4. The final readiness script used the legacy production inventory for syntax checks. Syntax checks now use documentation-only role-based and legacy-alias inventories; the production inventory is used only for the explicit final readiness operation.
5. The public production inventory template contained private-looking RFC1918 addresses and unstable `/dev/sdX` disk names. It now uses documentation-only addresses, stable by-id placeholders and explicit role groups while retaining the legacy PostgreSQL group alias.
6. The etcd endpoint expression in the shared group variables now uses a safe nested fallback, so a role-based inventory without the legacy alias does not eagerly evaluate a missing group.
7. The controller action/filter plugin paths are now explicit in `ansible.cfg`; the canonical command no longer depends on test-only environment variables to load `lifecycle_state` and `reconcile` plugins.
8. A content-hashed membership plan and durable per-step transaction journal now record topology changes before the canonical entry point stops without managed-host mutation.

## Release blockers — not implemented or not qualified

- **Membership execution:** the planner and durable journal exist, but actual PostgreSQL 3→4→5→4→3, etcd 3→5→3, primary retirement, external fencing, LB migration and membership HBA retirement are not implemented. Existing topology drift is journaled and intentionally fails closed before managed-host mutation.
- **General machine replacement:** current etcd auto-dispatch is restricted to a previously pinned three-member colocated topology. It does not cover arbitrary deleted/replaced hosts or changed management addresses.
- **Journal qualification:** the controller-local, atomic per-step journal is unit-tested and integrated into the canonical topology-drift guard. Interrupted steps become uncertain and require exact observed precondition/target evidence. It is not a distributed lock or fencing mechanism; multi-controller exclusion and safe resume for partial storage/clone operations remain open.
- **Unified services:** application provisioning, backup/WAL/PITR, TLS, firewall enforcement, monitoring integration and DR are not integrated and qualified through the canonical entry point.
- **Production profile:** current Reconcile explicitly rejects synchronous Patroni mode, etcd/Patroni REST/PostgreSQL TLS activation and DR. It is a plaintext lab candidate, not production-ready.
- **Ansible runtime:** `ansible-playbook` is not installed in this authoring environment and network name resolution prevents installing `ansible-core`. Therefore Ansible syntax-check, action-plugin runtime and managed-node integration have not run here.
- **PostgreSQL integration:** the isolated PostgreSQL 16 privilege test remains skipped without a disposable PostgreSQL DSN and `psql` in this environment.

## Required next validation

1. Run the CI workflow with Ansible Core 2.19 and the required collections.
2. Run syntax-check across all playbooks using the role-based and legacy-alias documentation inventories.
3. Run fresh bootstrap and healthy rerun on disposable multi-node VMs.
4. Implement the membership side-effect executor against the journal, with independent observers and failure-injection tests for each operation.
5. Exercise full-node replacement with a new VM identity and explicit external fencing.
6. Validate RW/RO routing, replication lag exclusion, backup restore/PITR and security controls on disposable infrastructure.

Do not run this candidate on protected Lab or production. No remote repository or managed host was changed during this audit.
