# Managed HTTPS ingress

Terraform owns the public OCI API Gateway and root deployment, reserved IPv4, private flexible load
balancer (FLB), backend set, listeners, worker registrations, subnets and network security groups.
The staging origin is the Oracle-provided gateway hostname with the service-managed certificate.
External DNS and a corporate certificate are deferred. Development has no hosted edge. Production
uses the same opt-in topology and retains its separate approved SSO callback check. New provisioning permissions are staged only. Production needs separate authorization before enabling the gateway.

| Hop | Network boundary |
| --- | --- |
| Browser to gateway | HTTPS 443 from the same approved IPv4 ranges used for console access |
| Gateway to private FLB | HTTP 8080 from the edge group to the FLB group |
| FLB to private workers | HTTP 31080 from the FLB group to the node group for application and readiness traffic |

The public subnet has an internet gateway route. The private FLB subnet has no internet route.
Both use the closed security list. There is no public HTTP listener or challenge exception.
Internal hops use plaintext HTTP. Network controls restrict reachability but do not encrypt
traffic. Review internal TLS before admitting sensitive sessions. The VCN-native cluster also
has internal CNI permissions. These rules do not isolate one pod from another.

The root and wildcard routes use one fixed backend address. The gateway is a transport proxy.
User authentication and CSRF checks stay with the application. The held application Service
remains internal. Before activation, publish the intended service on the reserved private worker
port, normalize the public origin at a trusted boundary and reject spoofed forwarding headers.
Never grant trust to all cluster or internet clients. Browser sessions, redirects, SSO and
cookie behavior require independent [qualification](../how-to/managed-ingress.md).

The OCI provider refreshes managed resources and node pool inventory during planning. Applying
a reviewed plan creates the private listener, gateway and deployment and waits for OCI work
requests. Read back lifecycle, routes, actual NSG attachments and backend health independently.
Do not repeat an uncertain create. Reconcile the existing Terraform state and OCI work request
first. Backend membership is refreshed on Terraform runs, not continuously. Replan after node
replacement, scaling or upgrades. Review the worker list before applying.
