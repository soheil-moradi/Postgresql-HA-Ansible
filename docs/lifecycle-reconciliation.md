# 🐘 Inventory-driven cluster lifecycle

![Status](https://img.shields.io/badge/Lifecycle-development-orange)

## Operator contract and scope

Use one private inventory with explicit roles (`postgresql_nodes`, `etcd_nodes`, `load_balancer_nodes`), private Vault configuration and one canonical entry point: `playbooks/reconcile.yml`. Prepare machines outside the automation. No routine operator edits to role code, member IDs or individual service configuration should be required. Historical standalone paths remain implementation references, not an alternative deployment contract.

**This checkpoint is not release-qualified.** Fresh bootstrap, independent placement, automatic three-voter recovery and dual VIP are newly integrated candidates, with offline regression coverage but no real Ansible or multi-node verification in the authoring environment. The earlier isolated lab evidence applies to the older standalone workflows only.

| Workflow | Current boundary |
|---|---|
| Fresh cluster | Explicit plaintext-lab approval, no receipt, all core hosts pristine and PG disks verified blank; any ambiguous interrupted bootstrap stops |
| Existing cluster | Exact role map, original DCS and SQL identity, healthy existing quorum, one leader and at least one streaming replica; at most one missing PG and one inactive LB |
| Independent placement | Healthy 3/5 etcd voters, at least 3 PG and at least 1 LB; no role changes from recorded topology |
| Automatic DCS replacement | Three colocated PG/etcd/LB hosts only, two surviving voters, prior pinned identities and scoped fencing/backup evidence |
| Read endpoint | Opt-in, explicit lag threshold, separate VIP, only Patroni `/replica?lag=...` candidates; same VRRP group; no primary fallback |
| Membership scaling/role retirement | Deterministic planner and durable controller-local transaction journal are implemented; canonical entry point records topology changes then stops before membership side effects. Executor remains disabled. |
| Interrupted operations | Atomic receipt plus per-step transaction journal; interrupted side effects become uncertain and require exact live observation before retry. Storage/clone recovery still requires separate qualification. |
| Production services | Application provisioning, backups/PITR, TLS/firewall/monitoring, DR remain unqualified and not integrated in the canonical path |

## Safe deployment policy

Raw machines must have verified SSH host identities, working SSH/sudo, supported Ubuntu 24.04 LTS, independent storage, approved repositories and network/time policy. Use a single authorized controller and user for the entire cluster. The automation detects and stops on foreign role footprints on declared hosts; it cannot discover undisclosed hosts outside inventory or establish external fencing on its own.

The explicit policy below is a fragment, not a runnable inventory. Never initialize a reused or ambiguous data disk. The remaining operator approvals are incident-specific, not routine command-line flags.

### Inventory policy

Merge the following values into the existing **private** inventory, preserving
its topology and all other settings. This is a fragment, not a full inventory.
Use the actual verified disk identity or the existing approved discovery mode.

```yaml
all:
  vars:
    reconcile_lab_recovery_enabled: true
  children:
    postgresql_nodes:
      vars:
        postgres_data_disk_allow_initialize: true
```


For a genuinely new, isolated cluster set `reconcile_lab_bootstrap_enabled: true` in the private all-group policy in addition to the recovery policy above. It does not authorize reinitialization when a receipt or role footprint is present. Four distinct database/API passwords (at least 20 characters) and an 8-character lab VRRP credential are required by the current bootstrap candidate. Plaintext is restricted to the isolated lab profile.

For the read endpoint, declare `postgresql_read_endpoint_enabled: true`, a distinct `postgres_read_vip`, and a reviewed integer `postgresql_read_max_lag_bytes` in the private common configuration before the initial deployment. Enabling or changing the policy on an existing pinned cluster is intentionally blocked until a controlled endpoint transition is implemented. RO unavailability is preferable to routing to the writable primary.

The current final endpoint verification uses `psql` from each declared LB host. The canonical path therefore ensures `postgresql-client-16` is installed on every LB; the approved APT repository must publish this package and its dependencies.

For a future lost-voter incident, the replacement must be externally fenced from its predecessor and backups verified. The target's private inventory may carry the scoped attestations `reconcile_etcd_replacement_enabled`, `reconcile_old_node_fenced`, `reconcile_offcluster_backups_verified`. Do not treat these as permanent blanket approvals. The lost member ID is derived from live membership or the exact owned recovery marker. If no prior receipt exists for an already degraded cluster, automatic replacement is refused. Never delete a receipt to bypass this guard.

## Controller state and safety

State lives under `~/.local/state/postgresql-platform/` on the authorized Linux controller, directory mode 0700 and files 0600. A controller-wide lease ties ownership to the original `ansible-playbook` PID, process start time and boot identity; state writes use atomic replace and fsync. A stale lease can be reclaimed only when the process identity no longer exists. The lease is local to one OS user/controller, not a distributed lock, and does not fence other writers or prevent legacy commands from being run. Production multi-controller ownership is still open.

A fresh intent is persisted before packages or storage, then the DCS cluster ID and PG system ID are pinned before joining replicas. Existing repair pins IDs before changing services; bounded automatic DCS replacement records pending state before the shared membership transaction. A receipt is marked complete only after final DCS quorum/identity, PostgreSQL and endpoint checks. The receipt is supplemented by a per-step, content-hashed transaction journal. Topology drift is recorded by the canonical entry point and then intentionally blocked before managed-host mutation until the membership executor is implemented and qualified. Endpoint-policy drift remains blocked. An incomplete fresh bootstrap without both pinned IDs stops rather than automatically adopting or reinitializing. See [Transaction Journal](transaction-journal.md).

## Verification

```bash
python -m unittest discover -s tests -v
bash scripts/validate-local.sh
```

The test suite includes offline transaction-journal state-machine coverage and a localhost Ansible fixture for the controller action plugin, automatically skipped if Ansible is absent. It is not a managed-cluster test. Qualify the canonical fresh -> healthy rerun -> full machine loss path first on disposable VMs, then scale/migration and recovery failure injection, RW/RO routing, application privileges, backup/PITR and production security. Do not run this candidate against the existing managed lab until the required integration gates and review are complete.
