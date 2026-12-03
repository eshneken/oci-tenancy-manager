# Architecture

[Documentation home](../README.md) · [Application overview](../../README.md)

| View | Scope |
| --- | --- |
| [OCI deployment (SVG)](diagrams/oci-deployment.svg) | OKE, managed PostgreSQL and Vault context. |
| [Software/data flows (SVG)](diagrams/logical-architecture.svg) | Application components, durable work and explicit simulated/OCI provider separation. |
| [Complete implemented ER source](diagrams/implemented-full-er.mmd) | 34 public tables, 440 columns and 89 declared foreign keys, reflected at 0032; the table/column/FK shape is unchanged through 0042. [SVG](diagrams/implemented-full-er.svg) · [PNG](diagrams/implemented-full-er.png). |
| [Implemented table/column directory](implemented-database.md) | Human-readable responsibilities, exact PostgreSQL types, keys and relationships. |
| [Focused diagrams and editable sources](diagrams/README.md) | Feature subsets, sources and generated views with implemented/proposed labels. |

The [table directory](implemented-database.md) records the 25 November empty-database reflection
through migration 0032 and the new administrator cleanup column. The 17 November reflection through
0029 and its [saved 8443 publication](../engineering-design/24-imported-membership-adoption.md#scoped-local-development-risk-acceptance-and-follow-up)
remain historical qualification records.

The hosting tenancy/compartment need not be the managed parent tenancy. The OCI context view is a
logical target, not evidence that services are running. Terraform foundations, scoped workload IAM,
held Kubernetes manifests and hosted startup seams are implemented source. Full credential/service
launch composition, delivery activation and live qualification remain separate work; see [platform and delivery](../engineering-design/06-platform-and-delivery.md) and
the [live-OCI qualification manifest](../how-to/real-oci-test-manifest.md).

The OCI context view describes one environment's layout. [Staging and production](../engineering-design/24-environments-and-promotion.md)
each have their own instance of that layout, separate OCI parent/child tenancies and isolated
hosting, databases, Vault, Terraform state and identities. The shared delivery pipeline builds once,
qualifies the exact release in staging and promotes those immutable artifacts to production.

The complete ER was reflected from a freshly migrated disposable PostgreSQL database; it includes
native Procrastinate coordination tables and Alembic's migration marker. Source and frozen migrations
determine actual runtime storage. [Engineering chapters](../engineering-design/README.md) describe
current and planned behavior; proposed future entities are not implied to exist in the database.

Architecture flowcharts have Mermaid sources and Excalidraw exports. The logical component scene
is element-editable; the nested OCI export contains a single SVG for annotation. Edit diagram
Mermaid sources to change structure, then re-render. Screenshots use public synthetic fixtures and
are documented in [screenshot provenance](../screenshots/README.md).


## Laptop with real OCI — 14 November 2026

[Development topology](../how-to/laptop-oci-development.md): local API/workers and Rancher PostgreSQL may use a named API-key profile to reach a development Vault and registered children under the non-production parent. Hosted staging uses its own sibling compartment, platform, Vaults, database and children with OKE workload identity. There is no shared application database or cross-environment inventory service; production remains isolated. The full live adapter/launcher composition is still pending.

Migration 0034 extends baseline publication constraints/provenance without changing the rendered
0032 table, column or foreign-key shape; see the [implemented database](implemented-database.md).

Migration0035 extends only operation-step constraints for an isolated OCI create claim and uncertain external effect. It changes no table, column or foreign-key inventory.

Migration0036 extends the exact OCI step-key constraint for durable bootstrap Vault preparation.
It adds no tables, columns or foreign keys; deployment to the saved laptop remains separate.

Migrations0037 and0038 extend only the closed operation-step constraint: per-object OCI user/access/baseline receipts, then bounded read-only child observation and authenticated handoff. No table, column or foreign key is added. They are forward-only source migrations qualified on disposable PostgreSQL; this does not claim they are installed on the saved laptop applications. Real-tenancy registry, managed-identity and credential enrollment constraints still require a separately qualified v5 publication path.


Migrations0039–0042 preserve the table/column/FK inventory. They extend the fixed Console/password
step family, permit only independently observed pending OCI children and owners, reserve OCI worker
proof/registry writes to the existing worker capability, and separate permanent recovery-password
installation from user creation and authentication. All remain source changes qualified on disposable
PostgreSQL, not a claim of installation on either saved laptop application. Active v5 credential and
registry completion still requires its own forward publication guards.
