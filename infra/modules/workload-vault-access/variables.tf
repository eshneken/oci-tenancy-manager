# Only hosted release environments use workload identity; laptop development uses an API key.
variable "environment" {
  type = string
  validation {
    condition     = contains(["staging", "production"], var.environment)
    error_message = "Select staging or production."
  }
}
# Tenancy root where the application policy is attached. Individual Vault statements retain
# their name-based compartment scope and immutable Vault selector.
variable "tenancy_ocid" {
  type = string
  validation {
    condition     = can(regex("^ocid1[.]tenancy[.]oc[0-9]+[.][a-z0-9.-]{1,220}$", var.tenancy_ocid))
    error_message = "Provide the root tenancy OCID."
  }
}
# Exact Enhanced OKE cluster identity; token claims and IAM enforcement still require qualification.
variable "cluster_ocid" {
  type = string
  validation {
    condition     = can(regex("^ocid1[.]cluster[.]oc[0-9]+[.][a-z0-9.-]{1,220}$", var.cluster_ocid))
    error_message = "Provide this environment's OKE cluster OCID."
  }
}
# Exact application-secrets Vault from this environment's composed custody module.
variable "application_vault_ocid" {
  type = string
  validation {
    condition     = can(regex("^ocid1[.]vault[.]oc[0-9]+[.][a-z0-9.-]{1,220}$", var.application_vault_ocid))
    error_message = "Provide the application Vault OCID."
  }
}

# Writes belong only to the exact worker workload after explicit environment approval.
variable "application_tenancy_onboarding" {
  type        = bool
  default     = false
  nullable    = false
  description = "Enable parent-tenancy onboarding and scoped application credential writes."
}
# Exact software encryption key; required only when onboarding writes are enabled.
variable "application_key_ocid" {
  type        = string
  default     = null
  description = "Application Vault software key used for onboarding credentials."
  validation {
    condition     = var.application_key_ocid == null ? true : can(regex("^ocid1[.]key[.]oc[0-9]+[.][a-z0-9.-]{1,220}$", var.application_key_ocid))
    error_message = "Provide an exact application encryption key OCID."
  }
}

# Exact administrator sign-in secrets. Omit only in legacy configurations.
variable "login_secrets" {
  type = object({
    # OAuth client credential in the verified environment Vault.
    client = string
    # Recovery MFA seed, pinned to a numeric version in the database.
    mfa = string
  })
  default = null
  validation {
    condition = var.login_secrets == null ? true : (
      var.login_secrets.client != var.login_secrets.mfa &&
      alltrue([for id in values(var.login_secrets) : can(regex("^ocid1[.]vaultsecret[.]oc1[.]iad[.][a-z0-9]+$", id))])
    )
    error_message = "Use two distinct Ashburn sign-in secret OCIDs."
  }
}

# Use the native group OCID from this environment's SSO module for membership writes.
variable "login_group_ocid" {
  type    = string
  default = null
  validation {
    condition     = var.login_secrets == null ? var.login_group_ocid == null : can(regex("^ocid1[.]group[.]oc1[.][.][a-z0-9]+$", var.login_group_ocid))
    error_message = "Bind the exact native group together with the hosted login secrets."
  }
}
