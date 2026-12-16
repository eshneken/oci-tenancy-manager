# Qualify managed HTTPS ingress

Start with the [staging infrastructure workflow](infrastructure-plans.md) and the
[network design](../engineering-design/25-https-ingress-and-certificates.md). Use the
staging profile, region, compartment and cluster context. Do not publish live inputs or logs.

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
4. Only after separate deployment approval, verify the Terraform workspace and cluster identity.
   Use the infrastructure root with the approved state. Extract only the Service into a private
   file and inspect it before applying. Never log the full ingress output.

   ```sh
   umask 077
   terraform output -json ingress | jq -e '.service | select(.kind == "Service" and .metadata.namespace == "otm-staging" and .metadata.name == "otm-edge")' > "$service_file"
   kubectl --context "$staging_context" -n otm-staging apply --dry-run=server -f "$service_file"
   ```

   Set `service_file` to a new file under ignored `.local-dev` and `staging_context` to the
   verified staging context. Confirm the private address, subnet and group and a free NodePort
   31080. After review, submit the same command without the dry-run flag. Match the Service
   status to the private reservation. Verify FLB node health on TCP 10256. Separately check application readiness through the gateway at
   `/health/ready` against a non-sensitive workload with API labels and named HTTP port.
   Do not create a second Service on that NodePort. During an approved worker change verify
   automatic removal and registration without Terraform. Retain the Service across upgrades.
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
