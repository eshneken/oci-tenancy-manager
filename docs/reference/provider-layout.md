# Provider contracts and simulators

The current application explicitly composes simulated providers. This refactor changes Python file
locations only: no live OCI calls, dependencies, migrations, operation-state changes or saved-review
server updates. Existing inspection contracts and the `TenancyInspection` validation wrapper remain
unchanged.

| Contract and shared boundary types | Concrete local implementation |
| --- | --- |
| `backend/src/otm/providers/lifecycle.py` — `LifecycleFacade`, lifecycle results/errors | `lifecycle_simulator.py` — `SimulatedLifecycleFacade` |
| `backend/src/otm/providers/configuration.py` — `ConfigurationFacade`, recipe/scope helpers | `configuration_simulator.py` — `SimulatedConfigurationFacade` |
| `backend/src/otm/providers/budget.py` — `BudgetFacade`, normalized read error | `budget_simulator.py` — `SimulatedBudgetFacade` |
| `backend/src/otm/providers/baseline.py` — `BaselineQualifier`, normalized publication error | `baseline_simulator.py` — `SimulatedBaselineQualifier` |

Existing shared DTOs stay in their domain contract modules, including financial results and managed
configuration observations. Contract modules never import simulators. `local_server.py` and
`local_worker.py` choose concrete implementations explicitly; the lifecycle and budget simulators
reuse the configuration simulator's synthetic guards through simulator-only imports. There is no
registry, forwarding compatibility layer or automatic fallback.

`require_configuration_target` checks configured parent/organization scope and excludes the parent
itself. It is a shared scope check, not discovery, credential validation or proof of child membership.
The simulator additionally requires a synthetic child OCID. Existing credential bindings, exact object
identities, observation completeness checks and normalized error codes remain enforced.

`desired_objects` remains a pure recipe helper; `configure_target` remains shared orchestration
that calls injected apply/readback capabilities. Neither imports a concrete implementation. To preserve existing stored observations and hashes, the recipe still generates deterministic
`otmsim` object identities. This recipe is **not qualified for real OCI identity allocation**; a future
adapter must establish real bindings separately and must not import a simulator. No empty OCI adapter
files or OCI SDK dependency are introduced here.

Boundary regressions verify clean imports without credentials or concrete implementations and the
shared/synthetic target distinction. Existing lifecycle, publication, configuration, drift, budget,
PostgreSQL and Playwright suites continue to qualify the unchanged local behavior. The
[required coverage and merge gates](../engineering-test-plan.md#d53-required-test-and-merge-gates)
apply to both contract and simulator files. See the
[accepted file-layout decision](../engineering-design/02-operations-and-provider.md#provider-contract-and-implementation-files--5-november-2026)
and [reference index](README.md).


The [required-user presence capability](required-user-presence.md) follows the existing inspection pattern: neutral contracts, a result-validation wrapper and a separate explicit simulator. The later [manual check worker](user-presence-checks.md) selects that simulator explicitly from authenticated producer facts, with no live adapter or fallback.


`LifecycleFacade.capture_onboarding_users` now returns the shared `OnboardingUsers` readback contract;
its concrete synthetic implementation remains in `lifecycle_simulator.py`. The
[version 3 onboarding capture](tenancy-onboarding.md#permanent-user-capture--6-november-2026)
uses these facts as immutable provenance, not an access-health observation or credential binding.


Fresh onboarding capture now also creates [canonical identity mappings](managed-object-bindings.md)
through the neutral storage boundary. Simulated provider identities remain synthetic; storage does
not import a simulator, infer names or generate OCI IDs. Presence worker/UI composition still waits
for real assignment and authority heads.

## Manual presence checks — 6 November 2026 source checkpoint

The [manual check implementation](user-presence-checks.md) now connects the selected simulated
connection and exact bound automation/recovery identities to explicit authenticated Check now,
existing native operations/worker/audit and independent dated presence results. This supersedes
no-check/no-result/no-UI statements from the preceding foundation only for this presence-only path.
The [screen map](required-users-screen.md) has 22 effective display fields; Permissions remains
Not checked. Legacy unbound/unconfigured children cannot check. Simulation reconstructs authenticated
producer fixtures and does not verify live OCI. Assignments/profiles are deferred until separately
needed for privileges/repair; no credential IDs are fabricated. Daily scheduling, emails, credential
custody, readiness and repair remain outside this checkpoint. Local simulation qualification and the main-preview upgrade pass; the parallel preview is unchanged. [Final receipt](../history/manual-presence-checkpoint-2026-11-06.md).

Current user-facing terminology and independently implemented assignment checks are described in
[Required users](required-users-screen.md) and the [assignment field map](administrator-assignments.md).
The extraction checkpoint itself did not add those later capabilities.

## OCI creation foundation — 30 November 2026

The real creation source is separate from simulator execution and remains unmounted. Its current
[source and qualification boundary](tenancy-onboarding.md#oci-creation-implementation-boundary--30-november-2026)
records component evidence and the remaining runtime/publication work.

| Source | Boundary |
|---|---|
| [Child identity and access](../../backend/src/otm/providers/onboarding_identity_oci.py), [assignment deltas](../../backend/src/otm/providers/onboarding_access_oci.py) | Explicit child signer, immutable SCIM/native pairs, purpose capabilities, exact native group/role/key receipts |
| [Child baseline](../../backend/src/otm/providers/onboarding_baseline_oci.py) | Frozen policy/quota/budget/tag objects, exact ancestry, independent GETs; billing currency requires separate proof |
| [Recovery Console compiler](../../backend/src/otm/providers/onboarding_console_oci.py) | Fixed SCIM Groups, NetworkPerimeters, Conditions, ConditionGroups and Rules creates/reads; projected Apps/Policies reads; policy PATCH and activation absent |
| [Permanent signer](../../backend/src/otm/providers/onboarding_signer_oci.py), [audit gate](../../backend/src/otm/tenancies/signer_oci.py) | Exact operation Vault version, independent permanent-key authentication, returned-client binding and current approval/revision fences; unmounted |
| [Write transport](../../backend/src/otm/providers/oci_write_transport.py) | Standard pinned SDK, non-refreshing local signer, zero hidden header retries/redirects/adapter retries; hosted refresh qualification pending |
| [Vault writer](../../backend/src/otm/secrets/vault_writer_oci.py) | Exact custody binding/version/commitment, candidate promotion and explicitly authorized delayed bootstrap-secret deletion |

The historical [design API inventory](../contracts/oci-provider-call-inventory.json) remains a dated
SDK source study, not an inventory of currently mounted routes or live-qualified permissions.
