# OCI Tenancy Manager

Make the final reply stand on its own. Lead with the outcome, then surface any decision or approval I need to give and what you recommend. Link the evidence behind consequential claims and flag any inference or verification gap that could change the conclusion.

Use `otm` / `OTM` for project identifiers. The application Python package is `backend/src/otm`.
Use explicit `uv --project backend` commands. The unit coverage gate lives in
`scripts/check_unit_coverage.py`.

## Code documentation

Follow [the code documentation policy](docs/code-documentation-policy.md) for every change.
Document every class, named function, method, nested helper, async function and test with a meaningful
`#` purpose comment block immediately above the declaration, or above its entire decorator block.
Match the declaration's indentation and leave no blank line before its decorators/class/def.
Class and function docstrings inside their bodies are prohibited. Retain module docstrings and critical
comments inside bodies. Explain invariants, transaction boundaries, retries and destructive-operation
guards. Update documentation alongside code; avoid boilerplate that merely repeats syntax or types.

Run `uv run --project backend python scripts/check_inline_docs.py`, Ruff and checks appropriate to the
change before finishing. The checker verifies above-declaration placement and rejects class/function
docstrings; human/agent review must still assess purpose, accuracy and difficult logic. The user authorizes the
persistent `inline_documentation` subagent for every development slice. Reuse it; if unavailable in a
later session, recreate the role with this same convention and the linked policy. Default reviews to
read-only and coordinate documentation edits explicitly.

Document every application configuration field with an adjacent purpose comment explaining units,
allowed values/bounds and operational effects where relevant. The persistent `inline_documentation`
reviewer must include configuration-field coverage and accuracy in its reviews going forward.

## Infrastructure

In OCI, do not launch a VM that has IMDSv1 enabled. Do not include secrets in code,
documentation, logs or tool output. Keep local connection files under ignored `.local-dev`.

### OCI naming

Use lowercase, hyphenated `otm` names. Spell environments `development`, `staging`, and
`production` consistently.

- Integrated applications use `otm-<purpose>-<environment>`, such as
  `otm-github-development` and `otm-sso-development`.
- IAM policies and groups use `otm-<environment>-<purpose>`, such as
  `otm-development-github-infrastructure` and `otm-development-users`.
- In managed child tenancies, use username `otm-automation` with given name `OTM Application`
  and family name `Automation`, and username `otm-recovery` with given name `OTM Recovery`
  and family name `Administrator`. Use the joined given and family names for the display names.
  Preserve the human owner's display name from Forge. These labels apply to operational child
  users only. Corporate administrator profiles retain their own names.
- New OCI bootstrap secrets use `otm-bootstrap-key-<tenancy-label>-<suffix>`, such as
  `otm-bootstrap-key-exampletenancy-123456789abc`. Derive the stable 12-character lowercase hex
  suffix from the first 12 hex characters of the exact credential UUID for the attempt. Permanent
  credentials use `otm-automation-key-<tenancy-label>` and `otm-recovery-password-<tenancy-label>`.
  Freeze the initial label at binding. Rotations add versions under the original name and secret
  OCID, even if the tenancy display name changes. A name collision holds for review. Preserve
  existing names and ownership markers, and read legacy secrets through their exact bindings.
  Use immutable IDs, ownership markers and recorded bindings to establish authority.

Write neutral descriptions that explain what the resource does. Keep ports, activation status,
organization-specific references, and personal information out of names and descriptions. Keep
live and Terraform names consistent. Match existing bindings by immutable IDs when renaming
resources.

Prefer exact, readable OCI names in Terraform IAM statements where Oracle documents the
name syntax and the name identifies the intended resource without weakening the scope.
Use a domain-qualified group name, such as `Default/otm-development-localapp`, when the
tenancy and domain are verified. Use exact name conditions, such as
`target.resource.domain.name` and `target.group.name`, where supported for the operation.
Retain OCIDs for Terraform lookups and resource bindings, and in IAM conditions when a name
does not have an equivalent documented scope. Preserve exact workload, federation, Vault,
compartment and other immutable identity bindings where required for isolation.

### Application policy consolidation

Minimize the number of OCI policies by collecting related application permission statements
in one human-inspectable policy per environment or managed child tenancy. Keep application
runtime grants separate from bootstrap and infrastructure deployment grants. Development
uses `otm-development-localapp`, staging uses `otm-staging-application`, and production uses
`otm-production-application`. Extend the existing application policy as tenancy, organization,
identity, Vault and other runtime capabilities grow. Preserve independent principal and target
conditions inside that policy. Apply the same consolidation preference to policies and related
IAM artifacts created in child tenancies. Introduce another policy only for a concrete ownership,
security-boundary or OCI service-limit requirement, and document the reason.

### OCI request efficiency

Route child-tenancy regional service operations to the child's verified home region. Do not use
another region as a fallback or run cross-region diagnostic probes unless the user requests them.
Parent organization and Vault operations retain their own verified scope and region; identity-domain
requests retain the exact discovered domain endpoint. Do not attribute a same-region failure to
cross-region propagation without request-specific evidence.

Use the approved temporary bootstrap child identity for the full initial setup: automation and
recovery/owner users, child assignments, recovery policy and baseline. Authenticate the permanent
automation identity only after setup, during finalization, and independently verify its required
access before deleting either temporary administrator. Resumes reuse retained receipts; never
replay setup or fall back to bootstrap after finalization/retirement begins.

For V1 OCI request efficiency, reduce and measure redundant verification calls before adding
coordination machinery. The user has rejected shared quota admission/accounting for now. Do not
add it or substitute fixed per-operation waits for request reduction. Account for concurrent users
and background work when measuring traffic; preserve exact-target authorization and independent
post-write verification.

### Environment parity

Staging is the like-for-like qualification environment for production. Carry verified
development behavior into staging by default. Every staging change must include the
equivalent production implementation in the same change, including application behavior,
IAM permissions, Terraform, deployment workflows, runtime settings, migrations, scheduled
jobs, tests and operator procedures. Prefer shared code and templates. Bind each environment
to its own identities, credentials, resources and state.

Only explicit, user-approved differences are allowed. For example, staging routes mail to
the initiating administrator or a designated test administrator for scheduled work.
Production delivers to the intended recipients. Document each exception and test both
behaviors. If parity is unclear or a new exception seems necessary, ask the user before
diverging. Flag existing differences found during the work.

Qualify the same release and deployment procedure in staging before production. Keeping
production source in sync never authorizes a live production apply or deployment.

### Terraform environment parity

For every Terraform change, compare the corresponding development, staging and production
roots. Update equivalent modules, defaults, guardrails, tests and runbooks in the same
slice. Document intentional differences, such as a laptop signer versus hosted OKE Workload
Identity. Use the read-only `terraform_environment_parity` subagent for this check. The user
authorizes reuse or recreation of this reviewer on each Terraform update. Run the affected
mock suites and `scripts/check_infrastructure.sh` before declaring the Terraform slice
complete. Parity review and mock plans do not authorize a live apply.

## UI/UX review

All UI changes require the user's approval before implementation, including copy, labels, layouts,
controls and workflow presentation. Reviewer recommendations do not authorize UI changes.
Keep pilot qualification procedures, manual test attestations and development-only instructions in
operator/testing documentation; do not inject them into the product UI. Preserve approved wording
and workflows unless the user explicitly approves a change.
Keep Forge-only background procedures and implementation explanations in documentation.
Product UI should present actions the user can take, essential confirmation consequences,
user-visible status, and recovery guidance. The main agent and UI/UX reviewer must actively
look for background procedures presented as interface guidance during UI reviews, including
in existing copy in the affected flow. The reviewer alerts the main agent, who promptly tells
the user where the copy appears, why it belongs in documentation, and what removal is proposed.
Wait for the user's explicit confirmation before removing or moving the flagged copy.

Prioritize connecting existing simulated screens and workflows to real OCI data and operations.
Discuss and obtain the user's agreement before adding a new screen. The OCI discovery screen
is an explicitly approved exception for the initial provider qualification flow.

The user has authorized a persistent UI/UX review subagent, `ui_ux_review`, alongside the
code-documentation agent. Reuse that agent for UI changes. If it is unavailable in a later
session, recreate the role with the same instructions; this standing authorization applies.
Follow [the UI/UX review policy](docs/ui-ux-review-policy.md) and the approved [UI baseline](DESIGN.md).
Ask the reviewer to check the whole affected flow, shared components, both pages and responsive
layouts. Fix material findings and re-verify before finishing UI work. Preserve the user's live
data; use read-only inspection or an isolated workspace for mutating browser scenarios.
Apply the button emphasis roles in DESIGN.md across all screens; the UI reviewer must flag
inconsistent routine-action coloring before slice completion.
Keep interface guidance, empty states and errors independent of any particular organization.
Real employee names and configured LOB labels belong in data, not hardcoded instructional copy.


## Required testing and merge gates

Follow [the D53 test and merge policy](docs/engineering-test-plan.md#d53-required-test-and-merge-gates).
Unit tests must achieve at least 95% line coverage of first-party application code; measure unit-only
coverage separately for backend and frontend application code, including unimported source files. Add meaningful Playwright
UI integration tests and database integration tests against disposable Docker PostgreSQL. Run every
required suite on every CI build. Any failed test, insufficient coverage or missing/skipped required
result blocks merging into protected `master`. Use PR-only changes and required checks; direct/force
pushes, branch deletion and routine check bypass are prohibited. Configure and verify hosted controls
in P0; these instructions do not imply that a remote CI/protection setup already exists.


Every application module enters the complete-source 95% unit-only coverage gate immediately.

## Design simplicity

Prefer the simplest solution that satisfies the actual V1 requirement. Reuse existing tables,
services and workflows. Do not add a coordinator, journal, service, table or elaborate automation
solely for a rare edge case unless it is critical to correctness/security or an explicit requirement.
For rare recovery cases, prefer an owned manual procedure where adequate. Audit previous designs
for avoidable complexity too. If a material proposal may be too complicated, explain the concrete
failure scenario and the simpler alternative, then ask the user before adopting the extra machinery.
Do not silently weaken essential authorization, destructive-target checks, secret handling or D53
quality gates in the name of simplicity. D54 selects Vault CURRENT for normal recovery-password
retrieval and manual paused database restore; the withdrawn C6-A control/journal is not V1 work.


Tenancy workflows require an administrator-authored, published configuration baseline before
new create/import or other tenancy commands may be admitted. An editable draft is insufficient.
Enforce the prerequisite server-side, including independent maintenance/configuration command
paths; read-only parent information remains available. Forge owns its registry: discovery never
creates a registration or owner association. Parent drift compares exact OCI child OCIDs with
that workspace's Forge records, rather than treating OCI organization inventory as the registry.

## Repository layout and design finalization

Keep current application design under `docs/engineering-design`, production contracts under
`docs/contracts`, approved screens under `docs/walkthroughs` and production ER under `docs/architecture/diagrams`.
Historical alternatives in `reference/history` do not supersede current decisions. Keep local
actor, reset and synchronous-success shortcuts out of the production app.
Complete an independent Astra design review and address material findings before final user signoff.
Do not commit, push, create a PR or publish the repository before the user approves the finalized design.


## Independent security review — D56

The user authorizes a persistent `security_review` subagent alongside documentation and UI/UX
reviewers. Reuse it for every completed development slice and security-sensitive change; recreate
from [the security review policy](docs/security-review-policy.md) if unavailable in a future session.
Review application/OWASP risks, secret/PII exclusion, direct/transitive dependencies, images/IaC and
CI supply chain. Use independent read-only review with exact scope/evidence; fix blocking findings,
re-review changes and record disposition before slice completion/merge. Never publish real employee
data, secrets, private keys, raw screenshots or HR feeds to GitHub, including a private repository or
CI artifacts. Preserve originals locally; use synthetic repository fixtures. Current local design
examples are not yet cleared for publication. Add required automated `security` checks in P0; an
agent review does not replace scanners, negative tests or live provider qualification. No Git
check-in/publishing is authorized before final user design approval and the publication review.


## Selected visual direction — D57

The user chose **original A / Field Console (left)** after comparing it with rounded A2 on
28 October 2026. Follow [DESIGN.md](DESIGN.md): navy navigation, cobalt accents, cool light
surfaces, crisp 3px corners and technical typography. Do not introduce A2's 9px rounding or
B/C/D styling without a later user decision. Preserve approved workflows, accessibility and
security; this visual decision does not authorize Git check-ins or publishing.


## Saved local preview consistency

New provider-backed screens must support both the real OCI provider and the simulated
provider through the same application interface. Backfill simulated behavior and synthetic
tests as each flow is added, so the saved 8443 demo can receive it in a later matched release.
Clearly identify simulated observations in the interface.

As of 9 November 2026, 8444 is retired and 8443 is the only saved local review instance.
Do not create additional persistent review instances unless the user requests them. Required
automated tests still use their owned temporary disposable environments. Interactive recovery-network
repair testing is deferred to a real OCI tenancy; do not manufacture drift in the saved main app.

The sole saved review instance on 8443 must serve a private snapshot of qualified built frontend
assets. Do not point their running APIs at the mutable shared frontend/dist while building the next
slice: a new form can otherwise reach an older in-memory API. Publish frontend and backend together,
with the existing private backup, migration and preserved-data checks. Disposable tests may use the
working build. Keep normal development serving and stable saved-review serving distinct.


## Documentation table of contents

[docs/README.md](docs/README.md) is the top-level documentation table of contents. When adding,
moving, removing or materially changing documentation, update that index and affected section
indexes in the same change. Every intentional docs subdirectory must be directly referenced.
Keep current design, implemented reference, operating procedures and historical checkpoints distinct;
public links must resolve within the publication candidate, not depend on ignored local evidence.


## Incremental GitHub checkpoints — 5 November 2026

The user approved sanitized public source checkpoints after repository review. Keep public OCI
provider/API information, but no source-organization names, corporate contacts, real business-segment
labels, private feeds or internal project observations. The required public candidate checks are
`scripts/publication_guard.py`, `scripts/check_secrets.py` and `scripts/check_design_docs.py`, in
addition to application tests, independent reviews and dependency scans. Asset-manifest changes need
privacy/provenance review; never add broad secret-scanner exceptions to silence findings.

The initial qualified checkpoint established master; baseline `db08b3b` has all five hosted
Checkpoint jobs passing and protected master verified with administrator enforcement. Thereafter
use one pull request per completed coherent milestone, grouping related implementation slices,
fixes, tests and documentation. Keep small local commits; optional privacy-checked feature-branch
backup pushes may preserve unfinished work without opening a PR. Normally maintain one active
development PR. Every reviewed milestone must pass all five required gates; administrator
protection, PR-only master merges, no force pushes and no branch deletion remain unchanged.
Do not use initial-bootstrap or backup-push authorization for routine direct master updates or
bypasses. Keep commit metadata publication-safe and use the configured GitHub no-reply identity.
Update docs/README.md and affected section indexes with documentation structure changes.


## Local development cadence — 9 November 2026

The user approved reserving complete integration runs for milestone/PR checkpoints, not every turn
or UI inspection. This supersedes the 7 November full-suite-at-every-UI-checkpoint rule. Batch
related slices; run focused units/static/contracts while implementing and add meaningful regression
tests alongside changes. At UI checkpoints, both backend/frontend complete-source unit-only coverage
gates must pass at 95% or higher. Run targeted disposable PostgreSQL/native-worker/SMTP/browser
cases for changed behavior. Cosmetic changes over already qualified behavior may use affected
units, build and independent responsive review instead of another full integration run.

For small, scoped application fixes and deployment-only fixes without schema, IAM or image
changes, focused local regression tests may replace the full local checkpoint. Investigate
every observed failure and report local
test gaps. Require the full GitHub Actions suite on the PR before merging and verify it
again on master before deploying. No CI checks may be skipped.

Otherwise run the complete required suite before declaring a milestone ready, opening its PR or merging;
also run it when explicitly requested or when justified cross-cutting risk requires it. All relevant
tests must pass: no missing/failing relevant result can be hidden by choosing a narrower scope.
Every CI build still runs all required suites with no path-skip, optional gate or merge bypass.
The 900-second aggregate budget, individual timeouts, no-skip evidence rules and coverage thresholds
are unchanged. Frontend tooling and the integration runner must still run sequentially below.

The sole saved 8443 application may receive a matched API/assets/worker update after relevant targeted
gates and independent documentation/security/responsive reviews, with private backup and exact data/
settings-preservation checks. Never publish partial snapshots. Record targeted versus full validation
explicitly; a targeted UI checkpoint is not a new full-suite/milestone qualification. Keep live-only
cases Pending in the manual manifest.

For local changes limited to an already-tested delay/timeout value, use focused unit and relevant
database timing checks. Do not rerun browser tests solely for that value change. Run browser
regressions when queue, UI or other behavior changes, and retain all required milestone/CI gates.

Run frontend unit tests and browser tooling **sequentially** with
`scripts/run_backend_postgres_tests.py`. That runner executes `npm ci`, replacing the shared
`frontend/node_modules`; concurrent Vitest/tool writes have caused ENOTEMPTY reinstall failures
and worker exits. Wait for one frontend-consuming lane to finish before starting the other.
Backend-only unit and documentation checks can remain independent. This scheduling rule changes
no tests, required gates, coverage threshold or timeout.


## OCI read retries and eventual consistency

For signing-key rotation, allow at least 240 seconds after independently confirming the uploaded
replacement key before first authenticating it, then retain bounded exponential backoff for
eligible reads. Use the existing durable queue timestamp rather than blocking a worker. Successful
reads and unrelated operations incur no fixed pause. Keep this change scoped to rotation;
onboarding, bootstrap and other working identity flows are deferred unless separately requested.
Do not retry mutations or authentication attempts inside read callbacks, extend readiness proofs,
or treat every 401 as transient. Negative authentication caching remains an unverified mechanism.

Use the fewest OCI API calls needed to establish the required facts. Inventory expected calls
and pagination for the normal path, reuse already verified reads within the same operation
when their scope and freshness still match, and avoid duplicate discovery, credential reads,
or repeated verification of successful checks. Account for concurrent users and background
workers when choosing fan-out and polling intervals. Measure call counts in qualification
and test that unaffected work does not run again after a transient failure.
Use the read-only `astra_read_backoff` subagent to review OCI call efficiency for each provider
change across the application. The user authorizes reuse or recreation of this reviewer.
Ask for normal and retry call counts, pagination and fan-out bounds, and evidence that a
throttled request does not repeat successful reads or send an additional mutation.

For every new OCI operation, inventory all provider interactions in its design: preflight reads,
asynchronous work-request polling, post-acknowledgement readback, inter-step checkpoints, readiness
and final verification. Apply this to import, deletion, tenancy-user enrollment and every future
provider slice; a retry only around final readback is not complete coverage.

Reuse `backend/src/otm/providers/read_backoff_oci.py`. Give each eligible read or small verification
group exactly one bounded retry owner, with exponential backoff/jitter and a current authority,
revision and immutable-target check before each attempt. Successful reads must not incur fixed
pauses. Do not stack SDK retries with application retries or repeat an entire verified baseline.
SDK operation defaults differ; inspect and explicitly configure them. Account for throttling,
transport failures and successful responses whose exact expected state is not visible yet.
Treat OCI HTTP 429 as temporary throttling. Use bounded exponential backoff with jitter for
the affected eligible read and preserve prior results after the retry budget is exhausted.
A 429 on a mutation does not authorize resending it. Follow the operation's existing
acknowledgement and reconciliation rules.

Never put a create, update, authentication attempt, grant, password write or deletion inside a retry
callback. Retain the original receipt, request token, immutable IDs, version/digest and CAS guards.
Unknown writes require read-only reconciliation, not a resend. A preflight read-authority check
must not mark a request as sent. Different scope/identity/key/content, invalid metadata and TLS
failures must stop immediately. A delayed deletion read must still prove positive authorized
inventories; a 404 alone is insufficient. Backoff must not extend the 30-second readiness proof.

For each operation, test transient recovery, exhaustion before/after egress, cancellation/revocation
while waiting, exact mutation counts across retries/redelivery and absence of unrelated writes.
Use the actual pinned SDK exception classes. Record intentional non-retrying reads and live-only
qualification gaps in the design/test manifest. Include this audit in security and documentation
review before declaring a provider flow ready. No UI copy or new screen is implied by this policy.
