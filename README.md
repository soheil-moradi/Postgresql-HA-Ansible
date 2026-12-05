# 🐘 PostgreSQL Platform

![PostgreSQL 16](https://img.shields.io/badge/PostgreSQL-16-336791?logo=postgresql)
![Ansible](https://img.shields.io/badge/Ansible-lifecycle-EE0000?logo=ansible)
![Status](https://img.shields.io/badge/status-development-orange)

An inventory-driven PostgreSQL platform using Patroni, etcd, HAProxy and Keepalived. Kubernetes and other applications consume stable database endpoints; they do not own database infrastructure.

**Development candidate — not a release or production deployment instruction.** The canonical lifecycle is being qualified incrementally. Historical component-level lab evidence does not establish current end-to-end behavior.

## 🔄 Operator contract

One private inventory/configuration and one command, with normal SSH and Vault configuration supplied externally:

Topology changes are journaled durably and currently stop before membership mutations; see [the transaction journal contract](docs/transaction-journal.md).

```bash
ansible-playbook -i inventory.yml playbooks/reconcile.yml
```

`site.yml` and `playbooks/deploy.yml` are compatibility aliases of the same entry point. There is no implicit production inventory. Historical standalone administrative and lab playbooks are not the lifecycle interface.

```mermaid
flowchart TD
    I[Private inventory and Vault] --> O[Read-only discovery]
    O --> L[Controller lease and pinned cluster identity]
    L --> S{Fresh or existing?}
    S -->|Explicitly authorized pristine hosts| F[Storage and DCS, primary, replicas, LB]
    S -->|Known existing cluster| R[Observe and repair supported roles]
    S -->|Role topology changed| T[Persist transaction journal and stop]
    F --> V[Verify DCS, SQL, replication and VIP]
    R --> V
    V --> P[Persist verified applied state]
```

## Current development scope

| Capability | Qualification status |
|---|---|
| Fresh plaintext Ubuntu 24.04 / PostgreSQL 16 deployment | Integrated candidate; real Ansible and multi-node runtime pending |
| Independent PostgreSQL, DCS and LB placement with unchanged membership | Integrated candidate; runtime pending |
| Lost etcd voter replacement | Shared transaction previously exercised separately; new automatic dispatch restricted to three colocated voters and pinned identity |
| Dedicated storage preflight | Read-only guards and regression tests; real disk failure-injection pending |
| Controller-local lease, receipt and transaction journal | Offline filesystem/state-machine tests pass; Ansible action-plugin runtime fixtures are present but skipped when Ansible is unavailable |
| RW and optional lag-aware RO VIP | Templates and verification tasks; actual routing and health checks pending |
| Dynamic role membership / topology change | Deterministic planner and durable transaction journal; canonical entry point records the plan then fails closed before membership mutations |
| Application provisioning, backup/PITR, TLS, firewall and monitoring | Existing reference capabilities; not unified/qualified |

## Examples and validation

- [Three colocated machines](inventory/examples/topology-3-vm.yml)
- [Five machines, dedicated LBs](inventory/examples/topology-5-vm.yml)
- [Eight machines, independently placed PG/DCS/LB](inventory/examples/topology-8-vm.yml)
- [Seven machines, colocated DCS with backup and monitoring](inventory/examples/topology-7-vm.yml)
- [Nine machines, independent DCS with backup](inventory/examples/topology-9-vm.yml)

All example addresses are documentation-only. Keep real inventory, credentials, receipts and operational logs out of Git. Read the [lifecycle contract](docs/lifecycle-reconciliation.md) before running any automation. Use an isolated disposable environment for runtime qualification.

```bash
python -m unittest discover -s tests -v
bash scripts/validate-local.sh
```

Unit and template tests are not a substitute for a live HA cluster test. See the [documentation index](docs/README.md).
