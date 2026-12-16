# Platform versions and automatic OKE image selection

**Implemented source/input contract; live qualification Pending.** Version selection is an
infrastructure change. Editing a variable does not upgrade a cluster or database and must not
silently change an approved application promotion.

## Protected environment variables

| GitHub Actions variable | Terraform input | Meaning |
| --- | --- | --- |
| `OTM_OKE_KUBERNETES_VERSION` | `oke_kubernetes_version` | Required exact canonical `vMAJOR.MINOR.PATCH`, at most 32 characters; no floating latest/minor-only value |
| `OTM_POSTGRESQL_VERSION` | `postgresql_version` | Required two-digit PostgreSQL major string, such as `18`; no minor/patch suffix or floating value |

Both variables are configured separately in the existing staging and production GitHub Environments.
For initial deployment, set `OTM_OKE_KUBERNETES_VERSION=v1.37.1` and
`OTM_POSTGRESQL_VERSION=18` in both protected GitHub Environments. Oracle
[announced OKE support for Kubernetes 1.37.1 on 17 November 2026](https://docs.oracle.com/en-us/iaas/releasenotes/conteng/conteng-K8s-1-37-1-support.htm).
Before the first staging apply, verify the version, ARM64 node image and add-ons in the
`us-ashburn-1` service catalog. Carry the accepted staging image selection into the separately
reviewed production plan. Both environments use the same qualified versions and topology.
Future upgrades use an exact version input and staged qualification. Oracle added support for
[PostgreSQL 18 database creation](https://docs.oracle.com/en-us/iaas/releasenotes/postgresql/support-postgresql-18.htm)
on 15 October 2026. The disposable integration suite and 16-to-18 logical restore rehearsal qualified
PostgreSQL 18.7 locally. Verify the managed database configuration and existing database upgrade path
in each OCI environment before applying a plan.

The OKE root injects the flat version into the module; remove the old nested version and manual
`node_image_ocid` from private target files. Version inputs belong in the separate rendered candidate,
not duplicate handwritten settings. The existing `[oke]`-equivalent Terraform object retains
placements, capacity and the explicit OS-major setting.

With both variables supplied through the trusted selected environment, run:

```sh
uv run --project backend python -m otm.platform_version_release \
  --output /absolute/private/path/versions.tfvars.json
```

The offline renderer validates syntax and exclusively creates an owner-only `0600` file containing
the two string inputs. It does not authenticate, look up versions, create resources or upgrade
services. Existing files/symlinks are refused and diagnostics are fixed/non-disclosing. Its receipt
contains a digest. The [protected plan and apply workflows](infrastructure-plans.md) are
implemented and remain disabled until OCI qualification. They pass the variables as data
through the job environment:

```yaml
# Protected-environment infrastructure-job fragment; not a deployed workflow.
env:
  OTM_OKE_KUBERNETES_VERSION: ${{ vars.OTM_OKE_KUBERNETES_VERSION }}
  OTM_POSTGRESQL_VERSION: ${{ vars.OTM_POSTGRESQL_VERSION }}
```

## How Terraform selects the node image

1. Query OKE options for the exact Kubernetes version and `AARCH64`, matching the selected
   `VM.Standard.A1.Flex` chipset. Unsupported version/CNI/shape or absence of image sources fails.
2. Deduplicate the OKE-returned image IDs, then read those images by OCID in Compute.
   Keep available Oracle Linux images in `oke.node_os_major` (staging defaults to `9`; supported
   choices are `8` and `9`). The generic Compute image list can omit OKE images.
3. Read the compatible shapes of each remaining exact image and require A1. For a qualified replay,
   check only the pinned image after confirming OKE still advertises its ID.
4. Compare actual parsed `time_created` timestamps, including timezones. Select the unique newest
   compatible image regardless of API order. Missing/conflicting timestamps, zero eligible images or
   multiple distinct images tied for newest block the plan before control-plane/node creation.
5. The reviewed saved plan pins the resolved image OCID. Apply **that exact saved plan**. A replan
   can select a newly published image, even for the same Kubernetes version; it needs renewed review
   and staging qualification. Application-only releases do not invoke Terraform/image discovery.

Catalog support does not prove GA status, correct image hardening, sensor health, available A1
capacity or runtime behavior. These are [live qualification requirements](real-oci-test-manifest.md#platform-version-and-image-promotion).

## Qualify a staging image when the workflow cannot read the node-pool catalog

Use a staging operator authorized to read the OKE catalog in Ashburn. Query
`GetNodePoolOptions` with `all`, the staging hosting compartment, the exact reviewed
Kubernetes patch and the `AARCH64` filter. Verify that the catalog lists `VM.Standard.A1.Flex`
and includes the exact Oracle Linux OKE source name and image OCID. The initial staging selection uses Oracle Linux 9.8. Verify that Compute
returns that image as available and lists the same image as compatible with A1 Flex.

In the protected staging GitHub environment, set `OTM_STAGING_QUALIFIED_NODE_IMAGE` as a
variable containing an object with `image_ocid`, `image_name`, and `kubernetes_version`.
Use the exact values from the operator qualification. Keep the source response private.
The workflow binds this record into the reviewed plan inputs. Terraform verifies the exact
image ID, full name, Oracle Linux major, availability, and A1 compatibility against Compute.
It also checks the live regional OKE patch and VCN-native CNI. With the pin present, it skips
the regional node-pool catalog read that the workflow identity cannot perform.

Requalify the replacement build before updating the pin. Its full name fixes the OS minor and image
build. Change `oke.node_os_major` in the protected infrastructure inputs for an OS major change.
When changing Kubernetes, update both the image record and `OTM_OKE_KUBERNETES_VERSION` before
requesting a fresh plan. Remove the variable to return to normal staging catalog discovery. Production requires the accepted staging handoff below and independently
checks its own live node-pool catalog.

## Production uses the staging selection

The cluster output includes `image_selection`, a record with:

| Field | Meaning |
| --- | --- |
| `image_ocid` | Exact resolved region-local image ID |
| `kubernetes_version` | Exact selected patch |
| `architecture` | `AARCH64` for the A1 pool |
| `os_major` | Explicit Oracle Linux major |

After staging acceptance, the deployment pipeline must retain this selection with the trusted
source/plan/acceptance evidence and verify artifact provenance before production credentials are
available. Standard protected GitHub release artifacts/attestations will be used; no separate
qualification service or custom signing system is introduced.

Pass that record as `qualified_node_image` to production in a private qualification tfvars file.
When promoting the accepted staging OL9 image, set production’s `oke.node_os_major = "9"`
in the reviewed production inputs so it matches the handoff.
Production refuses a missing record or a version/architecture/OS mismatch. The selected ID must
still be eligible in production's region/catalog; if it was withdrawn, fail and requalify a new
candidate. A newer catalog image does not replace the older still-eligible staging-qualified one.
The same optional record can pin a deliberate staging replay.

### Executable operator handoff

The offline `otm.image_handoff` command now connects the staging output to the production input.
It does not establish deployment credentials or verify staging acceptance. After testing the applied
staging deployment, the authorized operator must verify its approved source revision, selected image,
saved plan and acceptance result before exporting the record. Export from the matching staging state;
never export a speculative plan as evidence of a successful deployment.

Use an owner-only directory outside the checkout. With the correct staging backend already initialized
and the production `OTM_OKE_KUBERNETES_VERSION` supplied through the approved private environment:

```sh
umask 077
# OTM_HANDOFF_DIR must already identify a private operator-owned directory outside the checkout.
terraform -chdir=infra/environments/staging/infrastructure output -json cluster \
  > "$OTM_HANDOFF_DIR/staging-cluster.json"
uv run --project backend python -m otm.image_handoff \
  --staging-cluster-output "$OTM_HANDOFF_DIR/staging-cluster.json" \
  --os-major 8 --region us-ashburn-1 \
  --output "$OTM_HANDOFF_DIR/qualified-image.tfvars.json"
```

Use `--os-major 9` only when both the accepted staging deployment and reviewed production target
explicitly select that family. The command accepts the **single cluster output**, not full Terraform
state or the all-outputs wrapper. It validates the staging label, matching cluster/selection version,
A1 architecture, OS and Ashburn image OCID. Input is bounded to 64 KiB; duplicate JSON fields,
unexpected selection fields, malformed/mismatched records and existing destination files are rejected.
The new file is owner-only `0600`, contains only `qualified_node_image`, and the command prints only
its SHA-256 digest. Private endpoints and other cluster metadata are not copied. The source output
remains private; never publish it, Terraform state, cloud-init or secret-bearing plans as GitHub artifacts.

Supply the qualified image record through the production workflow's private inputs when the
[composed production plan](infrastructure-plans.md#generate-and-review) is authorized.
Production's Terraform
validation and live discovery independently check the binding and current eligibility. Review and
apply that production saved plan; a successful conversion alone authorizes no deployment. Keep the
handoff file and recorded digest with the private staging acceptance evidence.

The future protected Actions workflow will invoke this same converter after verifying the trusted
staging run. Automated transfer, artifact provenance verification and production approval enforcement
are **not implemented** by this command. This initial operator procedure intentionally adds no custom
release registry, signing system or qualification service.

**A matching input record is a binding, not proof of qualification.** Terraform cannot prove that an
arbitrary supplied JSON object came from a trusted successful staging run. The future workflow must
verify source revision, environment, selected version/image/OS/architecture and acceptance evidence;
that verification is not implemented by this module. Operators performing initial manual deployment
must make and record the same checks privately.

## PostgreSQL boundary

OCI's managed database resource takes a PostgreSQL **major** version in `db_version`. Its supported
upgrade behavior depends on the provider/service and an explicit upgrade setting; a bare version
change can otherwise plan database replacement. See [OCI provider's database version contract](https://docs.oracle.com/en-us/iaas/tools/terraform-provider-oci/latest/docs/r/psql_db_system.html).

The [managed database module](managed-postgresql.md) now consumes this input in both platform roots,
with service configuration/shape checks, private networking, Vault-referenced provisioning credentials,
backup/PITR policy and replacement protection. Its `database.requested_version` output labels the
configured major, not an observed deployed minor/build. No live service was created/upgraded during
source validation. Major changes require an explicit reviewed upgrade opt-in and backup/maintenance
procedure; managed minor/security patch maintenance remains separate.

Before increasing the major, qualify application drivers, migrations, native Procrastinate schema,
extensions and recovery on that major. The saved local Atlas instance now runs PostgreSQL 18.7.
Disposable CI and fresh local installs pin the same PostgreSQL 18.7 Docker image by digest.
The OCI build input specifies major 18. OCI manages minor versions separately. Production receives its
version change through a separately reviewed infrastructure plan after staging qualification.

## Prior version/image source verification — 13 November 2026

All seven native Terraform suites passed: 19 bootstrap, 23 network, 30 OKE and 19 platform-root
cases (91 total), plus the state-bucket and cluster replacement guards. Image cases cover parsed
timezone comparison, response-order independence, identical/conflicting duplicates, invalid times,
missing/tied images, incompatible qualification records and an older still-eligible staging image.
After the operator handoff addition, backend unit-only validation passed 2,495 tests without skips
and 95.17% complete-source line coverage. The version renderer has 19 focused cases, and the handoff
has 30 focused cases covering target mismatches, malformed/duplicate/oversized JSON, private-field
exclusion, exclusive file creation, OS-family selection and non-disclosing CLI behavior.
Inline documentation, link/contracts, publication, credential scanning, Ruff and focused Bandit checks
passed. Independent documentation and security reviews found no material issues; the independent
design review's complete-selection, saved-plan and qualification-boundary requirements are captured above.

These are offline source checks, not OCI qualification. Full PostgreSQL/browser/frontend integration
and the other required milestone gates still precede the combined milestone PR. The running Atlas
snapshot and all live resources remain unchanged.
