# etcd member replacement — phase 1 of node lifecycle recovery

**Status:** lab candidate. Offline tests do not establish successful live recovery.
This entry point replaces one permanently lost etcd voter in an existing
three-member, colocated PostgreSQL/etcd lab using the original inventory.
It does not install PostgreSQL, format disks, start Patroni, change HBA, or move
VIPs. PostgreSQL replica and LB recovery are subsequent milestones. This is not
an add/remove-node or disaster-recovery workflow.

## Preconditions

- Two original surviving voters are healthy and can commit requests. The old
  VM is permanently destroyed/fenced; its replacement has the same inventory
  name and IP, verified SSH host key and no foreign etcd data.
- Verified etcd snapshot and recoverable PostgreSQL backup stored securely
  outside the cluster. A snapshot status/checksum is not a restore test.
- Exclusive maintenance window and controller lock; no other etcd membership,
  bootstrap, migration or database configuration work. Both surviving voters
  must remain up; never restart either while quorum is degraded.
- Matching etcd 3.4.x server releases (this legacy version is unsupported;
  production upgrade planning is separate). Plaintext, standard lab ports
  2379/2380 and `/var/lib/etcd` only. The configured APT source must offer the
  matching release. Do not downgrade or switch repository sources to bypass
  the version guard.

## Plan first (read only)

The actual old member ID comes from `etcdctl member list`, never a name alone.
Use the original inventory, not the dedicated-LB migration inventory.

```sh
ansible-playbook -i ../lab.yml -u OPERATOR -k -b -K \
  -e replacement_node=pg03 \
  -e replacement_old_member_id=0123456789abcdef \
  playbooks/replace-etcd-member.yml
```

Inspect the plan's `cluster_id`, original ID, target peer URL and state. Initial
state must be `replace`. This also checks Patroni and VIP readiness, but is
not an authenticated SQL or backup validation. Do not share snapshots or Vault
secrets. Do not use `--limit`, `--check`, `--tags`, `--skip-tags`, or `--start-at-task`.

## Apply only after reviewing plan and backup evidence

```sh
flock -n /tmp/pg-ha-lifecycle.lock \
  ansible-playbook -i ../lab.yml -u OPERATOR -k -b -K \
  -e replacement_node=pg03 \
  -e replacement_old_member_id=0123456789abcdef \
  -e replacement_cluster_id=REVIEWED_HEX_CLUSTER_ID \
  -e replacement_apply=true \
  -e replacement_approved=true \
  -e replacement_old_vm_fenced=true \
  -e replacement_offcluster_backups_verified=true \
  playbooks/replace-etcd-member.yml
```

The backup/fencing flags are operator attestations, not automated backup
validation. A controller `flock` is not a distributed lock. No concurrent
operators are supported. The target is prepared with service auto-start blocked
and `ETCD_INITIAL_CLUSTER_STATE=existing`. The workflow then removes only the
approved old ID, adds a learner, starts only that new member, checks its ID
and cluster ID, promotes after etcd accepts synchronization, and requires
health on all three endpoints. Membership operations run through a surviving
node but do not restart its service. No new voting member is added until the
old ID is removed. See https://etcd.io/docs/v3.4/op-guide/runtime-configuration/.

## Failure handling and rerun

The local root-only `/etc/postgresql-ha/etcd-replacement-v1.json` marker binds
resumption to the old ID, cluster ID, target name and peer address. Do not edit
or remove it. If interrupted, use the same read-only plan first. A missing
slot or learner can resume only with the matching marker; a complete state
verifies the new voter without reissuing remove/add/promote. Keep the original
old ID in all reruns. Never supply the new ID as the old one. No automatic
rollback removes the learner or restores snapshots. A failed membership RPC
may have committed; re-observe before any retry. If the plan rejects the
state or either survivor is unhealthy, stop and escalate; never force a new
cluster, delete member data, or restore the snapshot into a functioning quorum.

After successful promotion, verify the three member IDs and quorum, Patroni
state, authenticated SQL via existing VIP and then proceed to storage and
replica recovery. Do not run the old `site.yml`, `deploy.yml` or initial etcd
bootstrap to recover the node; those are not replacement workflows. Keep the
replacement's `existing` configuration. The old bootstrap can rewrite that
setting and is not a supported reconciliation path for this increment.
