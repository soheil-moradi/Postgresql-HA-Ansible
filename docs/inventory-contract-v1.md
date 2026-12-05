# Inventory Contract v1 (initial deployment)

**Status:** Development contract; controller validation is implemented, but the canonical lifecycle is not release-qualified.

This contract separates **host placement** from service configuration. VMs and
bare-metal servers are equivalent from Ansible's point of view. No Terraform,
hypervisor, or cloud-specific fields are required.

## Role groups

| Inventory group | Installed services | Required in v1 |
| --- | --- | --- |
| `postgresql_nodes` | PostgreSQL and Patroni | Yes (>= 3 for target HA profile) |
| `etcd_nodes` | etcd | Yes (3 or 5 voters in the current qualification profile) |
| `load_balancer_nodes` | HAProxy and Keepalived | Yes (>= 1; 2+ recommended) |
| `backup_nodes` | Future optional backup placement | No |
| `monitoring_nodes` | Future optional monitoring placement | No |

Multiple group memberships are allowed, including all three core roles on
one machine, as in [`topology-3-vm.yml`](../inventory/examples/topology-3-vm.yml).
The same role-based inventory schema supports dedicated LB nodes as in
[`topology-5-vm.yml`](../inventory/examples/topology-5-vm.yml), mixed support
services in [`topology-7-vm.yml`](../inventory/examples/topology-7-vm.yml),
and independent DCS placement in
[`topology-9-vm.yml`](../inventory/examples/topology-9-vm.yml).
The Monitoring **server** is explicitly out of scope; metrics must be made
available for the existing external monitoring stack in a later milestone.

The inventory describes desired role placement. The current canonical
reconcile path accepts only unchanged membership and placement for an existing
cluster. Scaling, role migration and retirement are deliberately blocked until
a complete membership executor is qualified.

## Variables

- `ansible_host`: required per host. Inventory hosts must have distinct IPs.
- `node_fqdn`: required for every PostgreSQL host in the current codebase.
- `postgres_data_device`: required for every PostgreSQL host. Prefer a stable
  `/dev/disk/by-id/` reference; actual physical device safety is validated on
  the target host before initializing LVM + XFS.
- `keepalived_priority`: required for every load balancer host (1..254).
- `postgres_cluster_vip`: **Read/Write** VIP. This preserves the variable name
  used by the legacy HAProxy/Keepalived roles.
- `postgres_read_vip`: **Read-only** VIP. The current candidate has an
  opt-in replica-only HAProxy backend with a lag threshold; live routing is
  not yet integration-qualified.
- `postgres_cluster_dns_name` and `postgres_read_dns_name`: independent DNS
  names for the two VIPs. Both may use TCP/5432 on their respective VIPs.
- `postgresql_dr_enabled`: false for v1; DR workflows are not implemented.
- `patroni_synchronous_mode`: false for the initial asynchronous lab profile;
  production durability policy remains a separate decision.

No machine count, package source, operating system family, or hardware creator
is encoded in the role group names. OS-specific installation is a later
refactor; the legacy deploy playbook currently assumes Ubuntu.

## Controller-only validation

Run this before even considering an on-host deployment:

```bash
ansible-playbook \
  -i inventory/examples/topology-3-vm.yml \
  playbooks/inventory-preflight.yml
```

This reads inventory only: no SSH, no `sudo`, no fact gathering, no disk changes.
It checks the role groups, etcd quorum member count, distinct host IPs,
required host properties, and two distinct Read/Write endpoint definitions.
It does **not** probe the network, disk contents, actual etcd quorum health,
existing cluster membership, VIP ownership, or PostgreSQL readiness.

For a real deployment, create a **private** inventory with real addresses and
disk identifiers outside this public repository. The documentation addresses
in the example intentionally do not route to real servers.

## Explicit non-goals for this increment

1. `site.yml` and `playbooks/deploy.yml` are aliases of the canonical
   `playbooks/reconcile.yml` entry point. The current reconcile profile is a
   development/lab candidate and is not production-qualified. Historical
   component playbooks still contain legacy `postgresql_cluster` references;
   the public template retains that alias for those references.
2. The current candidate includes an opt-in replica-only HAProxy Read backend,
   shared Keepalived VIP ownership and guarded PostgreSQL storage preflight.
   Their live routing, failure and recovery behavior is not yet integration-qualified.
3. It does **not** implement dynamic scale-out/in or data migration. The
   dedicated initial LB entry point `playbooks/lb-bootstrap-lab.yml` supports
   fresh placement only; *existing* LB moves require a separate, approved
   maintenance-window migration and verified PostgreSQL HBA admission.
4. GitHub Actions validates public code only, never accesses company servers.

### Lab-only automatic storage discovery

The `postgres_data_device` requirement is relaxed **only** when
`postgres_storage_discovery_mode: auto` is explicitly enabled. Its default
remains `explicit`, requiring a per-node `/dev/...` path. The private lab
inventory may use auto mode without per-host paths; controller preflight only
checks this opt-in. All actual device and OS-disk identity checks happen
on the hosts, inside the Storage role. See
[`storage-contract-v1.md`](storage-contract-v1.md) for fail-closed safeguards.
