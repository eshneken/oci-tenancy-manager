# Keep the existing reservation address in state. Only API Gateway owns its VNIC binding.
resource "oci_core_public_ip" "ingress" {
  count          = var.gateway_enabled ? 1 : 0
  compartment_id = var.compartment_ocid
  lifetime       = "RESERVED"
  display_name   = "${local.name}-gateway"
  freeform_tags  = local.tags
  lifecycle {
    prevent_destroy = true
    ignore_changes  = [private_ip_id]
  }
}

# OKE needs its private load balancer subnet even before API Gateway is enabled.
# Index 2 of 64 and index 12 of 256 are disjoint from worker, pod and database ranges.
resource "oci_core_subnet" "frontend" {
  for_each                   = var.gateway_enabled ? toset(["gateway", "flb"]) : toset(["flb"])
  compartment_id             = var.compartment_ocid
  vcn_id                     = oci_core_vcn.app.id
  display_name               = "${local.name}-${each.key}"
  cidr_block                 = each.key == "gateway" ? cidrsubnet(var.vcn_cidr, 6, 2) : cidrsubnet(var.vcn_cidr, 8, 12)
  route_table_id             = oci_core_route_table.app[each.key == "gateway" ? "edge" : "database"].id
  security_list_ids          = [oci_core_security_list.closed.id]
  prohibit_public_ip_on_vnic = each.key == "flb"
  prohibit_internet_ingress  = each.key == "flb"
  freeform_tags              = local.tags
}

resource "oci_core_network_security_group" "flb" {
  count          = var.gateway_enabled ? 1 : 0
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.app.id
  display_name   = "${local.name}-flb"
  freeform_tags  = local.tags
}

locals {
  ingress_links = {
    gateway = { from = oci_core_network_security_group.app["gateway"].id, to = one(oci_core_network_security_group.flb[*].id), port = 8080 }
    # Staging preserves the FLB peer and checks local endpoints on its fixed health port.
    health  = { from = one(oci_core_network_security_group.flb[*].id), to = oci_core_network_security_group.app["nodes"].id, port = var.environment == "staging" ? 31081 : 10256 }
    workers = { from = one(oci_core_network_security_group.flb[*].id), to = oci_core_network_security_group.app["nodes"].id, port = 31080 }
  }
}
# Stateful pairs authorize only the next hop. No direct gateway-to-worker rule.
resource "oci_core_network_security_group_security_rule" "frontend_in" {
  for_each                  = var.gateway_enabled ? local.ingress_links : {}
  network_security_group_id = each.value.to
  direction                 = "INGRESS"
  protocol                  = "6"
  source_type               = "NETWORK_SECURITY_GROUP"
  source                    = each.value.from
  stateless                 = false
  tcp_options {
    destination_port_range {
      min = each.value.port
      max = each.value.port
    }
  }
}
resource "oci_core_network_security_group_security_rule" "frontend_out" {
  for_each                  = var.gateway_enabled ? local.ingress_links : {}
  network_security_group_id = each.value.from
  direction                 = "EGRESS"
  protocol                  = "6"
  destination_type          = "NETWORK_SECURITY_GROUP"
  destination               = each.value.to
  stateless                 = false
  tcp_options {
    destination_port_range {
      min = each.value.port
      max = each.value.port
    }
  }
}

# Gateway addresses a stable, private reservation. The OKE controller alone owns
# its attachment, flexible load balancer, listener, health checks and backend inventory.
resource "oci_core_private_ip" "flb" {
  count         = var.gateway_enabled ? 1 : 0
  subnet_id     = oci_core_subnet.frontend["flb"].id
  display_name  = "${local.name}-flb"
  lifetime      = "RESERVED"
  freeform_tags = local.tags
  lifecycle {
    prevent_destroy = true
    ignore_changes  = [vnic_id]
  }
}

resource "oci_apigateway_gateway" "app" {
  count          = var.gateway_enabled ? 1 : 0
  compartment_id = var.compartment_ocid
  display_name   = local.name
  subnet_id      = oci_core_subnet.frontend["gateway"].id
  endpoint_type  = "PUBLIC"
  ip_mode        = "IPV4"
  ipv4address_configuration {
    reserved_ip_ids = [oci_core_public_ip.ingress[0].id]
  }
  network_security_group_ids = [oci_core_network_security_group.app["gateway"].id]
  freeform_tags              = local.tags
  # Install the client allowlist before creating the managed HTTPS endpoint.
  depends_on = [oci_core_network_security_group_security_rule.https]
}
resource "oci_apigateway_deployment" "app" {
  count          = var.gateway_enabled ? 1 : 0
  compartment_id = var.compartment_ocid
  display_name   = local.name
  gateway_id     = oci_apigateway_gateway.app[0].id
  path_prefix    = "/"
  freeform_tags  = local.tags
  specification {
    dynamic "routes" {
      for_each = { "/" = "", "/{path*}" = "$${request.path[path]}" }
      content {
        path    = routes.key
        methods = ["GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"]
        backend {
          type                    = "HTTP_BACKEND"
          url                     = "http://${oci_core_private_ip.flb[0].ip_address}:8080/${routes.value}"
          read_timeout_in_seconds = 60
        }
      }
    }
  }
}
output "ingress" {
  sensitive = true
  value = var.gateway_enabled ? {
    environment         = var.environment
    compartment_ocid    = var.compartment_ocid
    https_allowed_cidrs = var.app_ingress_allowed_cidrs
    hostname            = oci_apigateway_gateway.app[0].hostname
    # Render only. An authorized cluster deployment submits this Service separately.
    service = {
      apiVersion = "v1"
      kind       = "Service"
      metadata = {
        name      = "otm-edge"
        namespace = local.name
        annotations = {
          "oci.oraclecloud.com/load-balancer-type"                                     = "lb"
          "oci.oraclecloud.com/compartment-id"                                         = var.compartment_ocid
          "service.beta.kubernetes.io/oci-load-balancer-internal"                      = "true"
          "service.beta.kubernetes.io/oci-load-balancer-subnet1"                       = oci_core_subnet.frontend["flb"].id
          "oci.oraclecloud.com/reserved-private-ips"                                   = oci_core_private_ip.flb[0].ip_address
          "oci.oraclecloud.com/oci-network-security-groups"                            = oci_core_network_security_group.flb[0].id
          "oci.oraclecloud.com/security-rule-management-mode"                          = "None"
          "service.beta.kubernetes.io/oci-load-balancer-security-list-management-mode" = "None"
          "service.beta.kubernetes.io/oci-load-balancer-shape"                         = "flexible"
          "service.beta.kubernetes.io/oci-load-balancer-shape-flex-min"                = "10"
          "service.beta.kubernetes.io/oci-load-balancer-shape-flex-max"                = "100"
        }
      }
      spec = merge({
        type                  = "LoadBalancer"
        externalTrafficPolicy = var.environment == "staging" ? "Local" : "Cluster"
        selector              = { "app.kubernetes.io/name" = "otm", "app.kubernetes.io/component" = "api" }
        ports                 = [{ name = "http", protocol = "TCP", port = 8080, targetPort = "http", nodePort = 31080 }]
      }, var.environment == "staging" ? { healthCheckNodePort = 31081 } : {})
    }
  } : null
}
