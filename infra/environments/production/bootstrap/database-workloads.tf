# Set once after the infrastructure handoff. Keep these bindings on every subsequent
# operator plan. Only the temporary bootstrap grant is switched off after qualification.
variable "database_workloads" {
  description = "Verified production cluster, database encryption key and provisioning secret. Enable temporary access only for bootstrap."
  type = object({
    # Active production OKE cluster OCID pinned on every workload statement.
    cluster_id = string
    # Original Ashburn database encryption key OCID for all generated passwords.
    key_id = string
    # Existing provisioning secret OCID retained for pgAdmin and initial setup.
    administrator_id = string
    # Default false. True adds four temporary reads. Reset after each bootstrap window.
    bootstrap_enabled = optional(bool, false)
  })
  default = null
  validation {
    condition = var.database_workloads == null ? true : var.database_provisioning_vault_ocid != null && alltrue([
      for kind, id in { cluster = var.database_workloads.cluster_id, key = var.database_workloads.key_id, vaultsecret = var.database_workloads.administrator_id } :
      can(regex("^ocid1[.]${kind}[.]oc1[.]iad[.][a-z0-9.]+$", id))
    ])
    error_message = "Database bindings require Ashburn cluster, key and secret OCIDs."
  }
}

locals {
  database_roles = toset(["api", "worker", "migration"])
  database_credentials = var.database_workloads == null ? {} : merge(
    { for role, secret in oci_vault_secret.database_login : role => secret.id },
    { admin = var.database_workloads.administrator_id }
  )
}

# Vault generates every password internally. No bundle contents enter Terraform.
resource "oci_vault_secret" "database_login" {
  depends_on             = [oci_identity_policy.database_reader, data.oci_containerengine_cluster.database_target]
  for_each               = var.database_workloads == null ? toset([]) : local.database_roles
  compartment_id         = oci_identity_compartment.hosting.id
  secret_name            = "otm-production-database-${each.key}"
  vault_id               = data.oci_kms_vault.database_provisioning[0].id
  key_id                 = var.database_workloads.key_id
  enable_auto_generation = true
  secret_generation_context {
    generation_type     = "PASSPHRASE"
    generation_template = "DBAAS_DEFAULT_PASSWORD"
    passphrase_length   = 30
  }
  lifecycle { prevent_destroy = true }
}

# This operator-owned boundary must survive application policy replacement.
resource "oci_identity_policy" "database_workloads" {
  count          = var.database_workloads == null ? 0 : 1
  compartment_id = oci_identity_compartment.hosting.id
  name           = "otm-production-database-workloads"
  description    = "Read individual database credentials from approved workloads"
  statements = concat(
    [for role in local.database_roles :
      "Allow any-user to read secret-bundles in compartment otm-production where all {request.principal.type = 'workload', request.principal.cluster_id = '${var.database_workloads.cluster_id}', request.principal.namespace = 'otm-production', request.principal.service_account = 'otm-${role}', target.secret.id = '${local.database_credentials[role]}', request.operation = 'GetSecretBundle'}"
    ],
    var.database_workloads.bootstrap_enabled ? [for id in values(local.database_credentials) :
      "Allow any-user to read secret-bundles in compartment otm-production where all {request.principal.type = 'workload', request.principal.cluster_id = '${var.database_workloads.cluster_id}', request.principal.namespace = 'otm-production-bootstrap', request.principal.service_account = 'otm-database-bootstrap', target.secret.id = '${id}', request.operation = 'GetSecretBundle'}"
    ] : []
  )
  lifecycle { prevent_destroy = true }
}

data "oci_vault_secret" "database_administrator" {
  count     = var.database_workloads == null ? 0 : 1
  secret_id = var.database_workloads.administrator_id
  lifecycle {
    postcondition {
      condition     = self.compartment_id == oci_identity_compartment.hosting.id && self.secret_name == "otm-production-database-admin" && self.vault_id == var.database_provisioning_vault_ocid && self.key_id == var.database_workloads.key_id && self.state == "ACTIVE"
      error_message = "Expected the active administrator credential in the production database Vault under its original key."
    }
  }
}

data "oci_containerengine_cluster" "database_target" {
  count      = var.database_workloads == null ? 0 : 1
  cluster_id = var.database_workloads.cluster_id
  lifecycle {
    postcondition {
      condition     = self.compartment_id == oci_identity_compartment.hosting.id && self.name == "otm-production" && self.state == "ACTIVE"
      error_message = "Expected the active production cluster in its hosting compartment."
    }
  }
}
