# Place staging operator identities beside the verified staging workflow application.
resource "oci_identity_domains_group" "database_provisioners" {
  idcs_endpoint = module.delivery.identity_domain_url
  display_name  = "otm-staging-database-provisioners"
  schemas       = ["urn:ietf:params:scim:schemas:core:2.0:Group"]
  lifecycle {
    prevent_destroy = true
    postcondition {
      condition     = self.domain_ocid == var.github_delivery.identity_domain_ocid
      error_message = "The operator group must belong to the verified staging identity domain."
    }
  }
}

# Set after the environment Vault exists. An immutable ID and metadata check fence the grant.
variable "database_provisioning_vault_ocid" {
  description = "Staging database-provisioning Vault OCID, or null before the initial Vault handoff."
  type        = string
  default     = null
  validation {
    condition     = var.database_provisioning_vault_ocid == null || can(regex("^ocid1[.]vault[.]oc1[.]iad[.][a-z0-9]+([.][a-z0-9]+)?$", var.database_provisioning_vault_ocid))
    error_message = "Provide the exact staging database-provisioning Vault in Ashburn."
  }
}

data "oci_kms_vault" "database_provisioning" {
  count    = var.database_provisioning_vault_ocid == null ? 0 : 1
  vault_id = var.database_provisioning_vault_ocid
  lifecycle {
    postcondition {
      condition     = self.compartment_id == oci_identity_compartment.hosting.id && self.display_name == "otm-staging-database-provisioning" && self.state == "ACTIVE"
      error_message = "The reader policy requires the active staging provisioning Vault."
    }
  }
}

resource "oci_identity_policy" "database_reader" {
  count          = var.database_provisioning_vault_ocid == null ? 0 : 1
  compartment_id = oci_identity_compartment.hosting.id
  name           = "otm-staging-database-provisioning-read"
  description    = "Read initial database provisioning secrets only in the designated Vault"
  statements = [
    "Allow group otm-staging-exchange/${oci_identity_domains_group.database_provisioners.display_name} to read secret-family in compartment otm-staging where target.vault.id = '${data.oci_kms_vault.database_provisioning[0].id}'",
    "Allow group otm-staging-exchange/${oci_identity_domains_group.database_provisioners.display_name} to read vaults in compartment otm-staging where target.vault.id = '${data.oci_kms_vault.database_provisioning[0].id}'",
  ]
  lifecycle { prevent_destroy = true }
  freeform_tags = { "otm-environment" = "staging", "otm-component" = "database-provisioning" }
}
