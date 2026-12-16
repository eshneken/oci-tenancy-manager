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

# The existing regional edge subnet can be too small for Gateway on a /20 VCN.
# Index 2 of 64 and index 12 of 256 are disjoint from worker, pod and database ranges.
resource "oci_core_subnet" "frontend" {
  for_each                   = var.gateway_enabled ? toset(["gateway", "flb"]) : toset([])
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
    gateway = { from = oci_core_network_security_group.app["edge"].id, to = one(oci_core_network_security_group.flb[*].id), port = 8080 }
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

resource "oci_load_balancer_load_balancer" "app" {
  count                      = var.gateway_enabled ? 1 : 0
  compartment_id             = var.compartment_ocid
  display_name               = local.name
  is_private                 = true
  subnet_ids                 = [oci_core_subnet.frontend["flb"].id]
  network_security_group_ids = [oci_core_network_security_group.flb[0].id]
  shape                      = "flexible"
  shape_details {
    minimum_bandwidth_in_mbps = 10
    maximum_bandwidth_in_mbps = 100
  }
  freeform_tags = local.tags
}
resource "oci_load_balancer_backend_set" "app" {
  count            = var.gateway_enabled ? 1 : 0
  load_balancer_id = oci_load_balancer_load_balancer.app[0].id
  name             = "otm-api"
  policy           = "ROUND_ROBIN"
  health_checker {
    protocol    = "HTTP"
    url_path    = "/health/ready"
    port        = 31080
    return_code = 200
  }
}
resource "oci_load_balancer_listener" "app" {
  count                    = var.gateway_enabled ? 1 : 0
  load_balancer_id         = oci_load_balancer_load_balancer.app[0].id
  name                     = "otm-api"
  default_backend_set_name = oci_load_balancer_backend_set.app[0].name
  protocol                 = "HTTP"
  port                     = 8080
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
  network_security_group_ids = [oci_core_network_security_group.app["edge"].id]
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
          url                     = "http://${one(oci_load_balancer_load_balancer.app[0].ip_address_details).ip_address}:8080/${routes.value}"
          read_timeout_in_seconds = 60
        }
      }
    }
  }
  depends_on = [oci_load_balancer_listener.app]
}
output "ingress" {
  sensitive = true
  value = var.gateway_enabled ? {
    environment         = var.environment
    compartment_ocid    = var.compartment_ocid
    https_allowed_cidrs = var.app_ingress_allowed_cidrs
    hostname            = oci_apigateway_gateway.app[0].hostname
    load_balancer_id    = oci_load_balancer_load_balancer.app[0].id
    backend_set_name    = oci_load_balancer_backend_set.app[0].name
  } : null
}
