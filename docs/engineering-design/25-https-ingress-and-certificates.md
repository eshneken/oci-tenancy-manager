# Managed HTTPS ingress

Terraform owns the public OCI API Gateway and root deployment, public and private IPv4
reservations, subnets and security groups. The private address is the gateway destination.
The sensitive ingress output includes a Kubernetes Service manifest. OKE creates and maintains
the private flexible load balancer (FLB), listener, health checks and worker registrations
only after an authorized deployment submits that Service. The Service selects only browser API
pods. Staging uses Local traffic policy to preserve the FLB peer. Production retains Cluster routing to ready endpoints.
The staging origin is the Oracle-provided gateway hostname with the service-managed certificate.
External DNS and a corporate certificate are deferred. Development has no hosted edge. Production
uses the same opt-in topology and retains its separate approved SSO callback check. New provisioning permissions are staged only. Production needs separate authorization before enabling the gateway.

| Hop | Network boundary |
| --- | --- |
| Browser to gateway | HTTPS 443 from the same approved IPv4 ranges used for console access |
| Gateway to private FLB | HTTP 8080 from the gateway group to the FLB group |
| FLB to private workers | TCP 31080 for requests and TCP 31081 for local staging endpoints (production retains TCP 10256), only from the FLB group |

The public subnet has an internet gateway route. The private FLB subnet has no internet route.
Both use the closed security list. There is no public HTTP listener or challenge exception.
Internal hops use plaintext HTTP. Network controls restrict reachability but do not encrypt
traffic. Staging and production accept this exposure on both private hops, including session cookies and sign-in data. Require HTTPS at the browser and verified TLS to PostgreSQL. The VCN-native cluster also
has internal CNI permissions. These rules do not isolate one pod from another.

The root and wildcard routes use one fixed backend address. The gateway is a transport proxy.
User authentication and CSRF checks stay with the application. The held application Service
remains internal. Before activation, publish the intended service on the reserved private worker
port, normalize the public origin at a trusted boundary and reject spoofed forwarding headers.
Never grant trust to all cluster or internet clients. Browser sessions, redirects, SSO and
cookie behavior require independent [qualification](../how-to/managed-ingress.md).

The OCI provider reads reservations and network bindings during planning. An approved
apply provisions the network, reservations and gateway. The gateway has no usable upstream until
the Service and ready application pods exist. OKE reconciles backend membership as eligible nodes
join or leave. No Terraform run is needed after a worker change. Terraform ignores attachment
changes on the reserved addresses. Verify real bindings independently during qualification.

After Service submission, inspect its UID, events and status before any retry. Check the private
FLB, assigned IP, security group and eligible backend inventory. Leave reconciliation to the OKE
controller on delayed provisioning. Never create a second load balancer manually. Keep the Service
during pod rollouts. Removing it starts load balancer deletion. Verify detachment before any
approved reservation retirement.
