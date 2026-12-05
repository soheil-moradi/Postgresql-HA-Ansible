# Load Balancer placement migration — lab 3 → 5 VMs

**Status:** reviewed-offline migration candidate. Live 3→5 migration has **NOT**
been verified. The existing three-node RW VIP deployment, one-node LB failover,
authenticated SQL, and idempotent initial Bootstrap **were** verified in the lab.
This runbook does not activate the RO VIP, DR, or TLS.

## Placement and prerequisites

- `postgresql_nodes`: existing `pg01`, `pg02`, `pg03` (unchanged).
- `etcd_nodes`: existing `pg01`, `pg02`, `pg03` (unchanged).
- `previous_load_balancer_nodes`: **all** three former LB hosts (`pg01`–`pg03`).
  Keep them in the private inventory even after removing them from the desired
  `load_balancer_nodes` group. The migration and cleanup playbooks target them.
- `load_balancer_nodes`: at least two **new, dedicated** hosts (`lb01`, `lb02`),
  with distinct `ansible_host` and `keepalived_priority` values.
- Both LB sets must be reachable over SSH, even though they do not share a
  Keepalived unicast peer list. Both must have the RW VIP on a routable L2/VLAN
  and permit VRRP unicast (IP protocol 112) between members **of each group**.
  The network/security team owns provisioning, VLAN, policy, ARP and route
  changes; this playbook does **not** create or modify those rules.
- The lab profile uses Ubuntu/Debian APT, Patroni REST HTTP and PostgreSQL
  non-enforcing TLS policy. TLS/DR variants intentionally fail closed.
- `vault_keepalived_auth_password` is exactly 8 alphanumeric characters and
  `vault_postgres_superuser_password` must be available via private Ansible Vault.
- PostgreSQL `pg_hba` must permit authenticated SQL from `lb01/lb02` **to the
  current primary**. Do not use `trust`, a wide source subnet, or a generic
  HBA exception. Existing PostgreSQL/Patroni/etcd membership must remain fixed.
- Confirm the `keepalived_interface`, priority order, `postgres_cluster_vip`
  and `postgres_cluster_vip_prefix` match the intended network. **Do not**
  copy the RFC5737 documentation IPs into a live inventory.

The [generic example](../inventory/examples/topology-5-vm-migration.yml)
contains both the old and new groups. `inventory/examples/topology-5-vm.yml`
is a distinct *fresh installation* example, not a migration inventory. **Do
not run `site.yml`, `deploy.yml`, or `lb-bootstrap-lab.yml` to migrate** the
active VIP; these entrypoints do not reconcile former LB hosts.

## Safety boundary / acceptance criteria

A migration is successful only if **all** conditions hold:

1. All three old LB hosts are known and carry `lb-managed-v1` markers and
   the expected managed `VI_POSTGRESQL` configuration.
2. Patroni shows one healthy leader and all other PostgreSQL members streaming.
3. Each new LB can authenticate with `psql` to the current leader and reach
   its Patroni `/primary` endpoint; HAProxy/Keepalived config validation passes.
4. Every new Keepalived instance remains stopped and disabled until **every**
   old Keepalived instance has stopped and the VIP is absent on both groups.
5. Only then can new Keepalived start; **one and only one new host** owns the
   RW VIP; an authenticated SQL query through it confirms a writable primary.
6. Old HAProxy and configuration remain untouched until a **separate**
   explicitly approved cleanup, which revalidates VIP ownership and SQL.
7. A clean rerun after successful cutover validates the endpoint and makes no
   changes. Ambiguous/partial states fail closed and require explicit recovery.

### Scope of rollback

A normal Ansible task failure **inside the disruptive cutover block** triggers
ordered automatic rollback: stop **all new** Keepalived instances, check the
VIP has disappeared from new hosts, restart the old group, verify one old VIP
owner, and query authenticated SQL. If a new host is unreachable, the old group
is **not** blindly restarted. Recovery after `SIGKILL`, controller/network
loss, or a hard VM failure is **not guaranteed to run automatically**. In such
cases determine actual ownership first, then use the separate rollback
entrypoint below if old configs still exist. Never manually start both groups.

`VRRP PASS` is legacy weak authentication; VRRP network isolation remains
mandatory. A short application interruption, existing TCP-session loss, stale
ARP/neighbor caches, or a longer outage if rollback fails are possible. Do
not claim zero downtime or any RTO/RPO from offline tests.

## Operator commands (not yet authorized for live use)

Run all examples on the authorized Ansible controller. Create `../lab-migration.yml` in the **private**
workspace, based on the documented migration example, with real hosts and
VIPs. Keep `../patroni-lab-vault.yml` outside the public repository. The old
`$INV` remains the source of truth for the current running three-node system
until an approved maintenance window. Before starting, coordinate app
maintenance and backups and verify new VM network/SSH/privileges. Do not run
competing Ansible deployments on the same hosts.

```bash
cd /path/to/Postgresql-HA-Ansible
MIG_INV=../lab-migration.yml

# Controller-only / no machine changes:
ansible-playbook -i "$MIG_INV" playbooks/inventory-preflight.yml
ansible-playbook -i "$MIG_INV" playbooks/lb-migrate-placement-lab.yml --syntax-check
ansible-playbook -i "$MIG_INV" playbooks/lb-migrate-rollback-lab.yml --syntax-check
ansible-playbook -i "$MIG_INV" playbooks/lb-migrate-cleanup-lab.yml --syntax-check
```

**Only after the code has passed local syntax tests, change review, private
inventory validation, and an explicit maintenance-window approval**, run the
following command. The approval gate is `lb_migration_approved=true`.
`flock` here reduces simultaneous runs by operators sharing this control host;
it is not a distributed lock. This command changes VIP/service ownership:

```bash
flock -n /tmp/pg-ha-lb-migration.lock \
  ansible-playbook -i "$MIG_INV" -u ansible -b -K --ask-vault-pass \
    -e @../patroni-lab-vault.yml \
    -e lb_migration_approved=true \
    playbooks/lb-migrate-placement-lab.yml
```

Do not retry blindly if a task fails. Examine `PLAY RECAP`, the exact failing
Task and actual `ip -o -4 addr show` from all old/new hosts. Ansible reports a
failed run after a successful automatic rollback, intentionally. A clean rerun
**after verified success** performs validation and no disruptive changes.

### Explicit rollback (before cleanup only)

After an interrupted cutover, **first** inspect VIP addresses and the two
Keepalived groups. The rollback requires intact, marker-owned old configs and
active old HAProxy. It stops every new Keepalived instance, proves zero new
VIP owners, and only then restarts old Keepalived and verifies SQL:

```bash
flock -n /tmp/pg-ha-lb-migration.lock \
  ansible-playbook -i "$MIG_INV" -u ansible -b -K --ask-vault-pass \
    -e @../patroni-lab-vault.yml \
    -e lb_migration_rollback_approved=true \
    playbooks/lb-migrate-rollback-lab.yml
```

**Do not use this after old configs have been deleted**. If an old/new host
cannot be contacted, a VIP remains unexpectedly assigned, or Patroni is
unhealthy, stop and escalate for manual recovery; never bypass the ownership
guard. Independent network checks are required to exclude a device outside
both inventory groups announcing the same VIP.

### Separate, destructive approval for legacy LB cleanup

Only after app traffic, Failover, and query validation have succeeded through
the new LB hosts, approve decommissioning old project-managed LB services.
Keep the former group in inventory during cleanup:

```bash
flock -n /tmp/pg-ha-lb-migration.lock \
  ansible-playbook -i "$MIG_INV" -u ansible -b -K --ask-vault-pass \
    -e @../patroni-lab-vault.yml \
    -e lb_migration_cleanup_approved=true \
    playbooks/lb-migrate-cleanup-lab.yml
```

Cleanup re-verifies one new VIP owner and authenticated SQL, checks old
Keepalived is already inactive, confirms old ownership markers/configs, stops
and disables **only** old HAProxy/Keepalived, and removes the exact old
HAProxy/Keepalived config files, health script and project marker. It does
**not** uninstall packages, reset the `ip_nonlocal_bind` sysctl, change
`pg_hba`, change PostgreSQL/Patroni/etcd services, remove data disks, or
modify network rules. External monitoring scrapes may need retargeting.

### Known limits

- Controller/unit/syntax tests are **not** live E2E or traffic continuity
  tests. Two real VMs, SSH, ACLs, PostgreSQL HBA, VRRP connectivity and
  application-level connection testing are necessary before production.
- This version only supports the existing managed 3-node source and at least
  two **dedicated** targets; it does not migrate etcd membership or generalize
  arbitrary LB rebalancing.
- A controller crash during the cutover may require the explicit recovery
  command. New-LB VRRP peers misconfigured at the network layer may cause
  duplicate ownership within the *new* group, requiring immediate containment.
- After cleanup, the explicit old-group rollback is unavailable. Retain a
  tested recovery plan, configuration backups and an approved window.
