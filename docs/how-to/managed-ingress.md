# Qualify managed HTTPS ingress

Start with the [staging infrastructure workflow](infrastructure-plans.md) and the
[network design](../engineering-design/25-https-ingress-and-certificates.md). Use the
staging profile, region, compartment and cluster context. Do not publish live inputs or logs.

Staging and production use HTTP only on the private gateway-to-FLB and FLB-to-API hops.
Reject public HTTP, bypass routes and untrusted forwarding headers. Anyone able to observe
those private hops could read session cookies. Retain verified TLS for PostgreSQL.

1. Review the single `manage api-gateway-family` grant on `otm-staging-github-platform`.
   Verify the staging compartment, exchange domain, protected workflow on master and staging
   environment. This covers all [API Gateway resources](https://docs.oracle.com/en-us/iaas/Content/Identity/policyreference/apigatewaypolicyreference.htm),
   including certificates, work requests, subscribers and usage plans. Production withholds
   this grant. Development has no hosted platform policy. OKE retains load balancer ownership.
   Plan and approve bootstrap separately before provisioning.
2. Verify the cluster controller can create a private FLB, attach the designated NSG and use a reserved private IP.
   Enable `gateway_enabled` in the protected infrastructure JSON. The saved staging ingress switch maps to this field during migration. Supply only one boolean switch. Verify that the reserved address is unbound before the first gateway apply. Check `OTM_ALLOWED_CIDRS`
   in the GitHub Environment. Review the plan for a retained public address, reserved private address, dedicated
   subnets, stateful paired rules and removal of every legacy HTTP and direct edge-to-worker rule.
   Reject changes to the database, cluster, worker pool, development or unrelated resources.
3. After approval and apply, inspect the API Gateway hostname, assigned IP, certificate, deployed
   routes and exact security groups. Check the subnet security lists too. Use the generated
   HTTPS origin. The previous external A record can be removed independently.
4. Run the staging bootstrap and qualification below. Match the Service address to the
   reservation. Check FLB health on TCP 31081 and NodePort 31080 on each worker with a ready local API endpoint.
   Confirm the private subnet and NSG, listener 8080 and the absence of a public listener.
   During an approved worker change verify automatic removal and registration without Terraform.
5. From an approved source verify the certificate chain and hostname, root, nested static path,
   query preservation, expected methods and readiness. From an independent unapproved source
   require TCP 443 to fail before HTTP. Require port 80 to be unreachable from both. Verify
   there is no second public load balancer, direct worker access or alternate IPv6 route.
6. Before app launch, verify Host and HTTPS scheme handling, forged forwarding headers,
   authentication redirects, cookies, CSRF, upload limits and backend timeouts. Ensure request
   bodies, tokens, authorization headers and passwords stay out of diagnostics. Stop if any
   negative case succeeds or if credentials traverse an unapproved transport.
7. Remove only the test workload after checking its immutable identity. Run a fresh plan to
   check for controller drift. Record results in the [test manifest](real-oci-test-manifest.md#managed-ingress).

## Staging bootstrap

Review a staging-only in-place cluster update for [external OIDC](https://docs.oracle.com/en-us/iaas/Content/ContEng/Tasks/contengOpenIDConnect-Authentication.htm)
and the API NSG's outbound HTTPS rule for GitHub discovery and signing keys. Recheck the issuer
and JWKS addresses against the reviewed GitHub web range if discovery fails. Stop on replacement,
unexpected plan changes or an unexpected external issuer. Keep the regular OCI administrator path.
The Kubernetes issuer trust binds the repository ID, staging, master, dispatch, caller and
reusable workflow. Verify the decoded AuthenticationConfiguration contains six separate claim
rules. OKE combined the legacy required claims into one literal environment value and rejected
valid jobs with HTTP 401. The runner independently requires RS256. The staging infrastructure exchange separately authenticates OCI network access.

With approved operator access, match the current Terraform cluster ID, endpoint and CA. Check
the three nodes, worker security evidence, unused NodePort and empty namespace before applying
[the scoped grant](../../infra/kubernetes/staging-ingress-bootstrap.yaml). Use a single-cluster
kubeconfig under ignored local storage. From the repository root, with the approved staging
Terraform root initialized and all paths set privately, run in a shell with tracing disabled.

```sh
set -euo pipefail
umask 077
kubectl --kubeconfig "$staging_config" apply --server-side -f infra/kubernetes/staging-ingress-bootstrap.yaml
terraform -chdir="$staging_root" output -json |
  uv run --project backend python scripts/staging_ingress_handoff.py "$staging_config" > "$private_handoff"
gh secret set OTM_STAGING_INGRESS --env staging < "$private_handoff"
```

Use a new private file under ignored local storage. Never save the full state output.
The handoff includes the public CA and staging coordinates, excludes kubeconfig credentials
and must be refreshed on cluster or Service changes. Check named server-side apply permissions
and negative tests for Secrets, RoleBindings and other namespaces. Keep this namespace free of
application credentials and privileged service accounts while the probe grant exists.

## Protected rehearsal

Use **Staging infrastructure** on master with the staging environment approval for each dispatch.
Enable `OTM_INFRASTRUCTURE_ENABLED` in staging only for the rehearsal and removal. Leave
Terraform apply disabled. Restore the switch after each session. The cleanup-only dispatch
remains available with the switch off. The [qualification job](../../.github/workflows/qualify-staging.yml) shares the environment lock.
The same-commit reusable job inherits secrets from its caller, selects staging and maps
only the six staging inputs and job token into the runner. If `missing_staging_inputs`
appears, check the environment, caller handoff and listed setting names. No runner admission
was attempted. Only an admission that started can trigger the fallback cleanup step.
The probe selects Linux AMD64 workers. Verify all three E5 workers are Ready before rollout.
The [runner](../../scripts/staging_ingress.py) verifies the signed release and pinned fingerprint
before each rollout. Replace the pin through review when the artifact expires.
The responder overrides the application command,
has no mounted credentials and makes no database calls.

1. Run `deploy-probe`. The hosted runner must be denied TCP 80 and 443 on the gateway. A
   temporary runner address may reach only the Kubernetes API through the deployment NSG.
   Check the private listener and backend health independently. From an approved network
   require HTTPS GET on `/`, `/assets/probe.txt`, `/api/probe?check=1` and `/health/ready`
   to return `OTM staging ingress v1`. Check HEAD, an unknown path and the wrong query.
2. Run `upgrade-probe`, verify v2, then `deploy-probe` again and verify v1. Require the same
   Service UID and FLB address throughout. Reserve authenticated application testing for later.
3. Run `remove-probe` after operator inspection. Verify the exact Deployment and pods disappear
   and the Service remains. Remove the qualification RoleBinding before adding application
   privileges. Revoke external trust explicitly if retiring it and verify the cluster readback.

Each normal run reads the cluster and attached deployment NSG, pages through ingress rules
before admission, adds once, checks visibility, then lists, revokes and confirms absence.
Retry transient reads only. A failed rollout may leave the Service or Deployment in place.
Inspect the target and UID before resuming. After runner loss inspect the run marker and exact
rule independently. Use `close-admission` with `admission_receipt` set to the interrupted run
ID and attempt joined by a hyphen. Verify absence even after cancellation. Never broaden
ingress to work around changing runner addresses. Record any unconfirmed cleanup as an incident.

## Authentication diagnostics

The runner verifies the GitHub signature and required claims before each Kubernetes request.
A claim mismatch reports only the field and mismatch category. If `kubernetes_post_401`
follows successful local token verification, inspect the cluster issuer, signing key reachability
and OKE authentication logs. Do not grant additional Kubernetes roles for an authentication failure.
A failed runner admission reports the OCI HTTP status. Reconcile any ambiguous write against
the deployment NSG before a new dispatch. The job never retries an admission write.

## Staging origin and replica checks

The gateway sends the reserved private listener address and port as Host. Both hosted environments use the same network contract. The
Service uses `externalTrafficPolicy: Local` to preserve the FLB peer. Keep the exact FLB
subnet as the only trusted proxy range. Actions supplies `OTM_FLB_IP` from the
verified Service reservation. Production deployment must supply its own reservation and trusted subnet. The API requires both checks, drops forwarding hints and
uses the configured public HTTPS origin. Browser Origin and CSRF checks still apply.

For the first transition, schedule a brief interruption. Confirm the staging plan changes
only the paired FLB-to-node health rules from 10256 to 31081 and the rendered Service.
For this release only, bind an additional temporary role granting the release principal
`patch` solely on Service `otm-edge`. Remove it with the release grant even on failure.
Actions validates the listener and reserved address, tests UID and resource version, then
switches to Local with `healthCheckNodePort: 31081` before migration. Routine deployments
retain read-only Service access. Preserve the private address, annotations and traffic port. Roll back
both health rules and the Service policy together if needed.

Verify three available API pods on three workers across three availability domains.
Each revision spreads independently by hostname so retiring pods do not affect placement.
With fewer than three eligible workers the third replica stays pending. Restore worker
capacity before continuing the rollout.
Check HTTPS readiness, login, a static asset, anonymous session denial and rejection of a
foreign Origin. Confirm forged forwarding headers cannot change the browser authority.

For origin failures, first compare the Gateway response to the readiness probe. If a
temporary diagnostic endpoint is necessary, isolate it from credentials and service
account tokens, admit only a synthetic request during the maintenance window and record
only header classifications. Restore the original Service selector by UID and version,
remove the diagnostic workload and confirm that only signed API pods receive traffic.
Never trust a client-provided forwarding header to work around a changed peer address.
