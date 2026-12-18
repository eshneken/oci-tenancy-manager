# Never destroy a legacy group or its memberships during the ownership transition.
removed {
  from = oci_identity_group.database_provisioners
  lifecycle { destroy = false }
}

module "secrets" {
  source                          = "../../../modules/secret-foundation"
  environment                     = "production"
  hosting_compartment_ocid        = var.hosting_compartment_ocid
  database_provisioner_group_name = null
  depends_on                      = [data.oci_objectstorage_namespace.target]
}
# No secret content is exposed or shared through Terraform remote-state reads.
output "custody" {
  value       = module.secrets.custody
  sensitive   = true
  description = "Private environment-bound compartment/Vault/key references used by the environment infrastructure."
}

# Vault generates the initial password internally. Terraform receives only secret metadata.
resource "oci_vault_secret" "database_admin" {
  compartment_id         = var.hosting_compartment_ocid
  secret_name            = "otm-${var.target.environment}-database-admin"
  vault_id               = module.secrets.custody.domains["database-provisioning"].vault_ocid
  key_id                 = module.secrets.custody.domains["database-provisioning"].key_ocid
  enable_auto_generation = true
  secret_generation_context {
    generation_type     = "PASSPHRASE"
    generation_template = "DBAAS_DEFAULT_PASSWORD"
    passphrase_length   = 30
  }
  lifecycle { prevent_destroy = true }
}
