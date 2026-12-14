# Give the source endpoint only the egress needed to reach the isolated database subnet.
resource "oci_core_security_list" "database_bastion" {
  count          = var.database_bastion_enabled ? 1 : 0
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.app.id
  display_name   = "${local.name}-database-bastion"
  freeform_tags  = local.tags
  egress_security_rules {
    destination      = local.subnets.database.cidr
    destination_type = "CIDR_BLOCK"
    protocol         = "6"
    stateless        = false
    tcp_options {
      min = 5432
      max = 5432
    }
  }
}

# Reserve the next unused subnet after the database. Keep public IPs and internet ingress off.
resource "oci_core_subnet" "database_bastion" {
  count                      = var.database_bastion_enabled ? 1 : 0
  compartment_id             = var.compartment_ocid
  vcn_id                     = oci_core_vcn.app.id
  cidr_block                 = cidrsubnet(var.vcn_cidr, 8, 3)
  display_name               = "${local.name}-database-bastion"
  dns_label                  = "dbbastion"
  route_table_id             = oci_core_route_table.app["database"].id
  security_list_ids          = [oci_core_security_list.database_bastion[0].id]
  prohibit_public_ip_on_vnic = true
  prohibit_internet_ingress  = true
  freeform_tags              = local.tags
}

# The managed endpoint accepts only approved clients. Operators create and expire sessions.
resource "oci_bastion_bastion" "database" {
  count                        = var.database_bastion_enabled ? 1 : 0
  bastion_type                 = "STANDARD"
  compartment_id               = var.compartment_ocid
  name                         = "${local.name}-database"
  target_subnet_id             = oci_core_subnet.database_bastion[0].id
  client_cidr_block_allow_list = sort(tolist(var.app_ingress_allowed_cidrs))
  max_session_ttl_in_seconds   = 1800
  freeform_tags                = local.tags
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = length(var.app_ingress_allowed_cidrs) <= 20
      error_message = "OCI Bastion accepts at most 20 client CIDRs. Review the allowlist before enabling database tunnels."
    }
  }
}

# Expose PostgreSQL only to this Bastion endpoint, in addition to the existing pod NSG.
resource "oci_core_network_security_group_security_rule" "database_bastion" {
  count                     = var.database_bastion_enabled ? 1 : 0
  network_security_group_id = oci_core_network_security_group.app["database"].id
  direction                 = "INGRESS"
  source                    = "${oci_bastion_bastion.database[0].private_endpoint_ip_address}/32"
  source_type               = "CIDR_BLOCK"
  protocol                  = "6"
  stateless                 = false
  description               = "Private PostgreSQL port forwarding from the managed Bastion endpoint"
  tcp_options {
    destination_port_range {
      min = 5432
      max = 5432
    }
  }
}

output "database_bastion" {
  description = "Exact operator tunnel binding without a session, key or credentials."
  sensitive   = true
  value = var.database_bastion_enabled ? {
    id                  = oci_bastion_bastion.database[0].id
    private_endpoint_ip = oci_bastion_bastion.database[0].private_endpoint_ip_address
    session_ttl_seconds = oci_bastion_bastion.database[0].max_session_ttl_in_seconds
  } : null
}
