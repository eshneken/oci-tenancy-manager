# Operator-controlled activation. Never pass secret contents into Terraform.
variable "application_login" {
  type = object({
    # Ashburn application Vault OCID from the environment custody output.
    vault_id = string
    # Allow signed mail submission independently of child provisioning.
    email_delivery = optional(bool, false)
    # Set the application encryption key OCID only when enabling the lifecycle worker.
    worker_key_id = optional(string)
    # Exact production OAuth client secret OCID, distinct from the public client ID.
    client_id = string
    # Recovery seed secret OCID in the same Vault.
    mfa_id = string
  })
  default = null
  validation {
    condition = var.application_login == null ? true : (
      var.production_login != null && var.database_workloads != null &&
      !try(var.database_workloads.bootstrap_enabled, true)
    )
    error_message = "Complete production SSO and retire privileged database bootstrap before activation."
  }
}

data "oci_kms_vault" "login" {
  count    = var.application_login == null ? 0 : 1
  vault_id = var.application_login.vault_id
  lifecycle {
    postcondition {
      condition     = self.compartment_id == oci_identity_compartment.hosting.id && self.display_name == "otm-production-application-secrets" && self.state == "ACTIVE"
      error_message = "The application must use the verified production Vault."
    }
  }
}

data "oci_vault_secret" "login" {
  for_each  = var.application_login == null ? {} : { client = var.application_login.client_id, mfa = var.application_login.mfa_id }
  secret_id = each.value
  lifecycle {
    postcondition {
      condition = (
        self.compartment_id == oci_identity_compartment.hosting.id && self.vault_id == data.oci_kms_vault.login[0].id &&
        (var.application_login.worker_key_id == null || self.key_id == var.application_login.worker_key_id) &&
        self.state == "ACTIVE" && self.secret_name == (each.key == "client" ? "otm-production-sso-client" : "otm-production-recovery-mfa")
      )
      error_message = "Use only the active production application login bindings."
    }
  }
}

module "application_access" {
  count                          = var.application_login == null ? 0 : 1
  source                         = "../../../modules/workload-vault-access"
  depends_on                     = [module.production_login, oci_identity_policy.database_workloads]
  environment                    = "production"
  tenancy_ocid                   = var.target.tenancy_ocid
  cluster_ocid                   = data.oci_containerengine_cluster.database_target[0].id
  application_vault_ocid         = data.oci_kms_vault.login[0].id
  email_delivery                 = var.application_login.email_delivery
  application_key_ocid           = var.application_login.worker_key_id
  application_tenancy_onboarding = var.application_login.worker_key_id != null
  login_secrets                  = { for k, v in data.oci_vault_secret.login : k => v.id }
}
