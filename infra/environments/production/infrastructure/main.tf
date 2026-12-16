# Provider identity is explicit and separate from backend authentication and app credentials.
provider "oci" {
  auth                = var.oci_auth
  region              = var.target.region
  tenancy_ocid        = var.target.tenancy_ocid
  config_file_profile = var.oci_auth == "SecurityToken" ? var.oci_profile : null
}

# Compare the caller's namespace with the approved target. A compartment query would require
# separate cross-tenancy namespace lookup permission; the workflow already verifies the principal.
data "oci_objectstorage_namespace" "target" {
  lifecycle {
    postcondition {
      condition     = self.namespace == var.target.object_storage_namespace
      error_message = "The live namespace does not match this environment's approved target."
    }
  }
}

module "network" {
  source                    = "../../../modules/networking"
  environment               = "production"
  compartment_ocid          = var.hosting_compartment_ocid
  vcn_cidr                  = var.vcn_cidr
  app_ingress_allowed_cidrs = var.app_ingress_allowed_cidrs
  smtp_egress               = var.smtp_egress
  gateway_enabled           = var.gateway_enabled
  database_bastion_enabled  = var.database_bastion_enabled
  depends_on                = [data.oci_objectstorage_namespace.target]
}

# Keep deployment coordinates out of ordinary output and public CI artifacts.
output "network" {
  description = "Private network bindings for the Enhanced OKE cluster; managed ingress returned separately."
  value       = module.network.network
  sensitive   = true
}

# Exact version comes from Actions; image is resolved in staging or bound to its qualified record.
module "oke" {
  source               = "../../../modules/oke"
  environment          = "production"
  compartment_ocid     = var.hosting_compartment_ocid
  network              = module.network.network
  oke                  = merge(var.oke, { kubernetes_version = var.oke_kubernetes_version })
  worker_cloud_init    = var.worker_cloud_init
  qualified_node_image = var.qualified_node_image
}

# Operational endpoints/IDs remain private and contain no kubeconfig token or signing material.
output "cluster" {
  description = "Environment-bound cluster/nodepool deployment references; live qualification pending."
  value       = module.oke.cluster
  sensitive   = true
}

# Database consumes this environment's existing private subnet/NSG and provisioning Vault reference.
module "postgresql" {
  source             = "../../../modules/postgresql"
  environment        = "production"
  compartment_ocid   = var.hosting_compartment_ocid
  postgresql_version = var.postgresql_version
  network            = module.network.network
  administrator = {
    username       = var.database_administrator.username
    secret_ocid    = oci_vault_secret.database_admin.id
    secret_version = "1"
  }
  database = var.database
}
# No application database login is created or exposed by this source composition.
output "database" {
  value       = module.postgresql.database
  sensitive   = true
  description = "Private PostgreSQL endpoint/CA references; live database recovery and runtime roles unqualified."
}

# Created after the exact cluster is known; security Vault already exists, avoiding a state cycle.
module "workload_vault_access" {
  source                         = "../../../modules/workload-vault-access"
  environment                    = "production"
  tenancy_ocid                   = var.target.tenancy_ocid
  cluster_ocid                   = module.oke.cluster.id
  application_vault_ocid         = module.secrets.custody.domains["application-secrets"].vault_ocid
  application_key_ocid           = module.secrets.custody.domains["application-secrets"].key_ocid
  application_tenancy_onboarding = var.application_tenancy_onboarding
}
output "workload_vault_access" {
  value       = module.workload_vault_access.access
  sensitive   = true
  description = "Exact workload/Vault IAM references; effective live permissions remain unqualified."
}

# Private gateway handoff; never upload actual addresses/NSG IDs as CI artifacts.
output "ingress" {
  precondition {
    condition = !var.gateway_enabled || (length(local.workers) == var.oke.node_count && alltrue([
      for ip in values(local.workers) : try(cidrhost("${ip}/${tonumber(split("/", var.vcn_cidr)[1]) + 6}", 0) == cidrhost(cidrsubnet(var.vcn_cidr, 6, 1), 0), false)
    ]))
    error_message = "Require the complete active worker inventory in the expected private subnet."
  }
  value       = module.network.ingress
  sensitive   = true
  description = "Exact firewall/address handoff, null while ingress infrastructure is disabled."
}

# Key by address so a replaced worker never causes unaffected backends to be recreated.
# Only the hash is public as a Terraform instance key. The IP remains sensitive.
locals {
  workers = var.gateway_enabled ? { for ip in module.oke.cluster.worker_ips : sha256(ip) => ip } : {}
}

resource "oci_load_balancer_backend" "worker" {
  for_each         = nonsensitive(toset(keys(local.workers)))
  load_balancer_id = module.network.ingress.load_balancer_id
  backendset_name  = module.network.ingress.backend_set_name
  ip_address       = local.workers[each.key]
  port             = 31080
}

output "database_bastion" {
  description = "Private Bastion handoff for operator-created database tunnels."
  value       = module.network.database_bastion
  sensitive   = true
}
