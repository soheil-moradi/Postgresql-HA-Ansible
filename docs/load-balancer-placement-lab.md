# Load Balancer placement — initial lab slice

**Status:** proposed/testable code; real deployment is NOT verified. This is
an initial, inventory-driven RW endpoint deployment, **not** a migration tool.

## Scope and topology

- `postgresql_nodes`: existing Patroni and PostgreSQL nodes (not modified).
- `etcd_nodes`: existing DCS members (not modified).
- `load_balancer_nodes`: HAProxy + Keepalived, independent of other groups.
- Colocated three-node and dedicated five-node placement use the same templates.
- This increment implements **only the existing RW VIP**. The declared RO VIP
  is not activated or routed by this playbook.
- Ubuntu/Debian with APT only, as in the current codebase.

## Run only after approval

Use the **private** `$INV` and external encrypted Vault already used by the lab.
The Vault must supply `vault_keepalived_auth_password` and
`vault_postgres_superuser_password`. No passwords, private IP addresses, or
organization network details belong in this repository.

```bash
ansible-playbook -i "$INV" playbooks/inventory-preflight.yml
ansible-playbook -i "$INV" -K \
  -e @/path/to/private/vault.yml \
  -e lb_lab_deploy_approved=true \
  playbooks/lb-bootstrap-lab.yml
```

For this lab workflow use at least two `load_balancer_nodes` hosts and an
**exactly eight-character alphanumeric** Keepalived PASS secret. PASS is a weak
VRRP authentication mechanism and is not a production security boundary.

`-e @/path/to/private/vault.yml` is an **example path**. If it is encrypted,
pass `--ask-vault-pass` or the configured vault identity. The private
inventory must supply `ansible_user`, or pass your chosen `-u` separately. Do not use the legacy
`site.yml` or `playbooks/deploy.yml` with the role-based lab inventory.

The playbook fails closed for a previously managed LB on a former host and
for unmanaged existing LB configurations. It does not steal an existing VIP.

## Authentication and verification

PostgreSQL's `pg_hba` must authorize client connections **from each LB host**,
not just from PostgreSQL nodes. This is distinct from network connectivity.
An authenticated direct SQL probe runs **before Keepalived starts**. If that
probe is denied, no new VIP is started; the operator should investigate HBA
policy rather than bypassing authentication. Do not add a wide-open rule.

The playbook requires Patroni to show exactly one leader with all other
members streaming, checks **exactly one LB owns the RW VIP**, then validates
authenticated SQL through the RW VIP.
Existing DB storage, services and etcd membership are not changed.

## Moving existing LB nodes to new hosts (new lab migration workflow)

The separately gated [migration workflow](load-balancer-migration-lab.md)
prepares dedicated LBs with VRRP disabled, transfers the existing RW VIP in
a planned outage with ordered rollback, and requires a **separate** approval
for old-LB cleanup. It is an offline-tested candidate, **not a live-tested
3→5-VM migration**. Keep `previous_load_balancer_nodes` in the private
inventory throughout the migration. Never rerun `lb-bootstrap-lab.yml` to
move an already active VIP.
