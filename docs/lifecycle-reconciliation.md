# 🐘 Inventory-driven cluster lifecycle

![Status: staged](https://img.shields.io/badge/Lifecycle-staged-orange)
![Recovery scope](https://img.shields.io/badge/Reconcile-existing%20lab%20only-blue)
![Safety](https://img.shields.io/badge/Destructive%20operations-denied-red)

## 🎯 Approved product contract

The public interface is a private inventory describing desired placement and one
Ansible entry point, `playbooks/reconcile.yml`. The operator prepares machines;
the platform reconciles their roles. Changes to cluster size or placement belong
in inventory, not in application code or a sequence of manual commands. Secrets
belong in a private encrypted Vault. Host creation is deliberately outside the
platform: VMware, KVM, cloud and bare metal are equally valid foundations.

These are **product requirements, not claims that all features are implemented**.

| Requirement | Status in this revision |
| --- | --- |
| One entry point and inventory-driven placement | 🧩 Entry point added; bounded recovery slice only |
| Restore a lost etcd voter | ✅ Separate recovery workflow previously verified in a disposable lab; not dispatched by reconcile yet |
| Restore a missing PostgreSQL replica and its colocated LB after etcd is healthy | 🧪 Candidate for live testing |
| No-op when healthy | 🧪 Candidate for live testing |
| Fresh deployment through reconcile | ⏳ Planned |
| PostgreSQL and etcd scale-out / scale-in | ⏳ Planned |
| Independent role placement and migration through reconcile | ⏳ Planned |
| Resume after an interrupted operation | 🧩 Bounded retry; unknown or partially initialized storage/data stops safely |
| Production safety, TLS and disaster recovery | ⏳ Not supported by this entry point yet |

## 🏗️ Desired architecture

```mermaid
flowchart TD
    I[Private inventory and encrypted Vault] --> D[Discover live state]
    D --> P[Calculate plan and validate safety]
    P --> G{Supported and safe?}
    G -->|No| S[Stop without unsafe mutation]
    G -->|Yes| R[Reconcile only required roles]
    R --> V[Verify identity quorum replication and SQL]
    V --> N[Repeat with no unnecessary changes]
```

PostgreSQL, etcd, and load balancing are independent roles. Valid target
architectures include the following (not all are supported by reconcile today):

| Example | PostgreSQL | etcd voters | LB | Machines |
| --- | ---: | ---: | ---: | ---: |
| Compact | 3 | 3 | 3 | 3 |
| Dedicated LB | 3 | 3 | 2 | 5 |
| Expanded | 5 | 3 | 2 | 7 |
| Fully dedicated | 3 | 3 | 2 | 8 |
| Larger dedicated | 5 | 5 | 2 | 12 |

A PostgreSQL replica does not need to be an etcd voter. Prefer odd voter counts
of at least three; scale etcd separately from PostgreSQL. Each service must meet
its own availability and capacity requirements. These are example counts, not a
fixed product limit. Independent placement is a requirement for the completed
platform, rather than support for arbitrary unsafe topologies.

## 🖥️ Machine preparation — operator responsibility

Before adding or replacing a host, the operator must provide:

- A reachable supported Ubuntu machine with a unique inventory identity, correct
  management IP, SSH host key verification, Python 3, and working SSH/sudo.
- An approved package repository reachable from the host, synchronized time, and
  network access to the declared peer/client/health-check ports. Verify the new
  SSH host key through a trusted console rather than disabling verification.
- For a database host, a separate, genuinely empty data disk, preferably using a
  persistent `/dev/disk/by-id/` identity. Do not create LVM or install cluster
  services manually on a replacement. Do not reuse an OS disk.
- For a replacement, confirmation that the lost machine cannot return with its
  previous identity, addresses, data or VIP. Fencing is mandatory; unreachability
  alone is not fencing. If a VM is deleted, confirm it cannot be restored and
  started concurrently. For bare metal use an appropriate power/network fence.
- Capacity, network and storage prerequisites for the declared roles. Never place
  secret values, private addresses, inventory or backups in the public repository.

See [the inventory contract](inventory-contract-v1.md) and the generic
[three-machine inventory](../inventory/examples/topology-3-vm.yml).

## 🧪 Current supported recovery slice

This first `reconcile.yml` implementation is limited to an existing, plaintext,
asynchronous PostgreSQL 16 lab with exactly three colocated database, etcd and LB
hosts. It requires three reachable, healthy etcd voting members and an existing
Patroni namespace with the original database system identifier. It supports one
missing database replica with missing local LB services, or a single inactive
non-VIP-owning LB on an otherwise healthy database topology. There must be a
running primary, a surviving streaming replica, and exactly one current VIP owner.
Existing bootstrap ownership markers are required; foreign data or unsupported
states fail closed. A pre-existing initialized but missing replica is deliberately
not adopted or reinitialized in this revision.

For the current lab, the previously verified etcd replacement workflow must have
already completed successfully. See [etcd node replacement](etcd-node-replacement-lab.md).
The completed product will dispatch that workflow automatically; this revision
**does not** restore a lost etcd voter through `reconcile.yml`.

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

🛡️ This is a persistent, group-level policy for PostgreSQL nodes, not a
per-replacement approval. Configure it once in the private inventory. No
host-specific flag needs to be added when a machine is replaced. The default
remains `false` when initialization has not been authorized. A host-specific
`false` can deny initialization on a particular host.

The operator must supply a dedicated disposable data disk on each new machine;
use a verified stable device identifier in production. A lack of recognized
signatures does not prove that a disk contains no valuable data. Auto discovery
is intended for controlled labs, not arbitrary production disk selection.

| Observed storage | Action |
| --- | --- |
| Dedicated whole disk with no recognized signatures or children; policy enabled | Initialize through the guarded storage role |
| Same disk; policy disabled | Stop before LVM or filesystem creation |
| Exact managed PV/VG/LV and expected filesystem | Reuse without initialization permission |
| Foreign signature, unexpected topology or conflicting mount | Stop; never wipe or force-format |
| Existing or nonempty PostgreSQL data after mounting | Stop this bounded replica recovery path |

Only the missing replica enters the storage role in this revision. Healthy
nodes are not sent through the storage initialization workflow. The role checks
device ancestry, signatures, mountpoint and LVM identity, and the recovery path
checks the mounted database directory again before installing PostgreSQL. The
lab policy is not production approval. Keep the original VM fenced, and retain off-cluster backups
of PostgreSQL and etcd. Do not run concurrent lifecycle operations. For a stable
lab setup, keep inventory, Vault and connection settings constant across reruns.

### Run the single entry point

From the repository root, using the existing private inventory and Vault:

```bash
flock -n /tmp/pg-ha-lifecycle.lock \
  ansible-playbook -i ../hosts.yml \
  -u operator -k -b -K --ask-vault-pass \
  -e @../lab-vault.yml playbooks/reconcile.yml
```

The paths and login above are examples; configure SSH credentials or key access
once for your environment. The controller lock is local to the controller: do not
run this workflow from multiple controllers at the same time. No `--limit`,
`--check`, fresh-cluster bootstrap, scale operation or role migration is supported
in this version. Never override internal calculated facts with extra variables.

```mermaid
flowchart TD
    E[Verify all existing etcd voters] --> P[Discover existing Patroni topology]
    P --> Q{Known database identity and safe target?}
    Q -->|No| X[Stop for investigation]
    Q -->|Yes| H{Missing replica?}
    H -->|Yes| S[Guarded storage role]
    S --> A[Install Patroni and test authentication]
    A --> B[Start and verify replacement replica]
    H -->|No| L{Inactive managed endpoint?}
    B --> L
    L -->|Yes| R[Restore local HAProxy and Keepalived]
    L -->|No| V[Validate live topology and exclusive VIP]
    R --> V
```

The workflow checks the PostgreSQL system identity on the surviving hosts,
validates authenticated SQL through the existing VIP, and starts Patroni only on
an empty or recognized uninitialized replacement. Replication authentication is
checked before starting the replica. Only the recovering LB is configured; no
intentional restart or reconfiguration of surviving database nodes occurs.
Existing roles are reused, not copied. It does not delete data, change DCS
membership, rewrite HBA rules, or change VIP placement. If a partial base backup
or partial LVM/filesystem creation leaves unrecognized data, it stops rather
than attempting to erase it.

## 🛡️ Approved scale-in and recovery policy

The following rules are mandatory for future scale-in and full replacement
implementations, and must be enforced before enabling those operations:

- Reconcile a live inventory difference only after verifying identities, quorum,
  replication, endpoint health, ownership and the authorization policy. Removing
  a host from desired inventory is a decommission intent, not permission to erase
  disks. Retain enough last-known inventory/state to contact or fence removed
  hosts; desired inventory alone is insufficient to prove decommissioning.
- If removing the primary, perform a safe planned switchover, verify its successor,
  and remove the former primary only after the new topology is healthy.
- Reconfigure etcd voters sequentially; validate quorum and identity at every step.
  Use learner/catch-up/promotion when adding a voter. Do not bootstrap a new DCS
  over an existing database or silently remove an unreachable voting member.
- Adjust HBA, HAProxy backends, VIP role placement, replication slots and monitoring
  deliberately. Remove or fence former active services before exposing overlapping
  endpoints. Never automatically wipe a retired node's data.
- Fail safely when a healthy successor, fencing evidence, known ownership or
  required backup is missing. Production must have validated recoverable backups,
  defined RPO/RTO, appropriate authorization and coordinated execution.

If no valid data copy survives, or DCS quorum is lost, automatic recovery is not
guaranteed. A tested backup or an explicit disaster-recovery decision may be
required. The one-command interface must never silently create an empty cluster.

## ✅ Acceptance and evidence

Run offline tests and syntax validation first:

```bash
python -m unittest discover -s tests -q
ansible-playbook -i ../hosts.yml playbooks/reconcile.yml --syntax-check
```

Then run the entry point with the prepared lab inventory. Accept the first run
only if there are no failed/unreachable hosts, three healthy etcd voters, the
original database system identifier on all database nodes, one running leader,
two streaming replicas, one VIP owner and successful authenticated read-write
endpoint routing (a non-mutating primary check). Rerun exactly the same command;
accept idempotency only if every host has `changed=0` and the original identities
remain unchanged. Check application availability continuously if claiming zero
interruption; the built-in before/after checks alone do not establish that.

The acceptance test is not a production certification. Offline unit tests do not
prove Ansible runtime behavior, service recovery, or absence of downtime. Scale,
TLS, role migration, fresh deployment and disaster recovery require their own
end-to-end scenarios before the public entry point can be called feature-complete.
