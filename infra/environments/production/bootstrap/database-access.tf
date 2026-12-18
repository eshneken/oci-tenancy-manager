# Operator bootstrap owns the native Default-domain provisioning group.
resource "oci_identity_group" "database_provisioners" {
  compartment_id = var.target.tenancy_ocid
  name           = "otm-${var.target.environment}-database-provisioners"
  description    = "Read initial database provisioning secrets for OCI Tenancy Manager."
  lifecycle { prevent_destroy = true }
}

# Set after the environment Vault exists. An immutable ID and metadata check fence the grant.
variable "database_provisioning_vault_ocid" {
  description = "Production database-provisioning Vault OCID, or null before the initial Vault handoff."
  type        = string
  default     = null
  validation {
    condition     = var.database_provisioning_vault_ocid == null || can(regex("^ocid1[.]vault[.]oc1[.]iad[.][a-z0-9]+([.][a-z0-9]+)?$", var.database_provisioning_vault_ocid))
    error_message = "Provide the exact production database-provisioning Vault in Ashburn."
  }
}

data "oci_kms_vault" "database_provisioning" {
  count    = var.database_provisioning_vault_ocid == null ? 0 : 1
  vault_id = var.database_provisioning_vault_ocid
  lifecycle {
    postcondition {
      condition     = self.compartment_id == oci_identity_compartment.hosting.id && self.display_name == "otm-production-database-provisioning" && self.state == "ACTIVE"
      error_message = "The reader policy requires the active production provisioning Vault."
    }
  }
}

resource "oci_identity_policy" "database_reader" {
  count          = var.database_provisioning_vault_ocid == null ? 0 : 1
  compartment_id = oci_identity_compartment.hosting.id
  name           = "otm-production-database-provisioning-read"
  description    = "Read initial database provisioning secrets only in the designated Vault"
  statements = [
    var.database_workloads == null ? "Allow group Default/${oci_identity_group.database_provisioners.name} to read secret-family in compartment otm-production where target.vault.id = '${data.oci_kms_vault.database_provisioning[0].id}'" : "Allow group Default/${oci_identity_group.database_provisioners.name} to read secret-family in compartment otm-production where target.secret.id = '${data.oci_vault_secret.database_administrator[0].id}'",
    "Allow group Default/${oci_identity_group.database_provisioners.name} to read vaults in compartment otm-production where target.vault.id = '${data.oci_kms_vault.database_provisioning[0].id}'",
  ]
  lifecycle { prevent_destroy = true }
  freeform_tags = { "otm-environment" = "production", "otm-component" = "database-provisioning" }
}
