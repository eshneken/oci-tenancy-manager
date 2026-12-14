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
  environment               = "staging"
  compartment_ocid          = var.hosting_compartment_ocid
  vcn_cidr                  = var.vcn_cidr
  app_ingress_allowed_cidrs = var.app_ingress_allowed_cidrs
  smtp_egress               = var.smtp_egress
  caddy_ingress_enabled     = var.caddy_ingress_enabled
  database_bastion_enabled  = var.database_bastion_enabled
  depends_on                = [data.oci_objectstorage_namespace.target]
}

# Keep deployment coordinates out of ordinary output and public CI artifacts.
output "network" {
  description = "Private network bindings for the Enhanced OKE cluster; no app load balancer yet."
  value       = module.network.network
  sensitive   = true
}

# Exact version comes from Actions; image is resolved in staging or bound to its qualified record.
module "oke" {
  source                        = "../../../modules/oke"
  environment                   = "staging"
  compartment_ocid              = var.hosting_compartment_ocid
  network                       = module.network.network
  oke                           = merge(var.oke, { kubernetes_version = var.oke_kubernetes_version })
  worker_cloud_init             = var.worker_cloud_init
  qualified_node_image          = var.qualified_node_image
  operator_qualified_node_image = var.operator_qualified_node_image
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
  environment        = "staging"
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
  environment                    = "staging"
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

# Private input for the offline renderer; never upload actual addresses/NSG IDs as CI artifacts.
output "ingress" {
  value       = module.network.ingress
  sensitive   = true
  description = "Exact firewall/address handoff, null while ingress infrastructure is disabled."
}

# The hostname is a separate handoff so the existing network binding stays compatible.
output "ingress_hostname" {
  description = "Reviewed DNS hostname for the Caddy deployment handoff. Terraform does not manage external DNS."
  value       = var.caddy_ingress_enabled ? var.ingress_hostname : null
  precondition {
    condition     = !var.caddy_ingress_enabled || var.ingress_hostname != null
    error_message = "Provide OTM_PUBLIC_HOSTNAME when Caddy ingress is enabled."
  }
}

output "database_bastion" {
  description = "Private Bastion handoff for operator-created database tunnels."
  value       = module.network.database_bastion
  sensitive   = true
}
