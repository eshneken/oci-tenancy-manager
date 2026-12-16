# Qualify managed HTTPS ingress

Start with the [staging infrastructure workflow](infrastructure-plans.md) and the
[network design](../engineering-design/25-https-ingress-and-certificates.md). Use the
staging profile, region, compartment and cluster context. Do not publish live inputs or logs.

1. Review the hosted bootstrap policy for managing gateways, deployments and load balancers
   and reading gateway work requests. Plan and approve bootstrap separately before provisioning.
2. Provision the managed pool first. Worker addresses must be known at plan time.
   Enable `gateway_enabled` in the protected infrastructure JSON. The saved staging ingress switch maps to this field during migration. Supply only one boolean switch. Verify that the reserved address is unbound before the first gateway apply. Check `OTM_ALLOWED_CIDRS`
   in the GitHub Environment. Review the plan for a retained reservation, private FLB, dedicated
   subnets, stateful paired rules and removal of every legacy HTTP and direct edge-to-worker rule.
   Reject changes to the database, cluster, worker pool, development or unrelated resources.
3. After approval and apply, inspect the API Gateway hostname, assigned IP, certificate, deployed
   routes and exact security groups. Check the subnet security lists too. Use the generated
   HTTPS origin. The previous external A record can be removed independently.
4. Inspect the private load balancer named for the environment. Compare backend addresses with
   the active node pool. After any node change, rerun the plan and reconcile membership. Without
   a workload the backend health checks should fail. Use a disposable non-sensitive test Service
   on NodePort 31080 with a successful `/health/ready` response before admitting real users.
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
