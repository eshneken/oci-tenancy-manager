# Explicit approval opt-in; default plans retain the existing discovery/enrollment permissions.
variable "application_tenancy_onboarding" {
  description = "Permit the application signer to create/manage child tenancies and application Vault credentials."
  type        = bool
  default     = false
  nullable    = false
}

# Approve user creation separately. The protected development inputs preserve the existing
# setting during policy adoption.
variable "application_create_federated_users" {
  description = "Allow the development application's exact signer group to create federated users in the Default domain."
  type        = bool
  default     = false
  nullable    = false
}

# Bootstrap owns the signer and membership. Use an exact metadata-only read in the protected
# Default-domain endpoint, which also works with the exchanged workflow identity.
data "oci_identity_domains_groups" "local_application" {
  idcs_endpoint = var.identity_domain_url
  group_filter  = "displayName eq \"otm-development-localapp\""
  group_count   = 2
  attributes    = "id,ocid,displayName,tenancyOcid"

  lifecycle {
    postcondition {
      condition = try(
        self.total_results == 1 &&
        one(self.groups).display_name == "otm-development-localapp" &&
        one(self.groups).tenancy_ocid == var.target.tenancy_ocid &&
        can(regex("^[0-9a-f]{32}$", one(self.groups).id)) &&
        can(regex("^ocid1[.]group[.]oc1[.][.][a-z0-9]{1,220}$", one(self.groups).ocid)) &&
        try(length(one(self.groups).members), 0) == 0,
        false
      )
      error_message = "Expected the exact Default-domain local application group in this tenancy without membership data."
    }
  }
}

locals {
  local_application_subject = "Allow group Default/${one(data.oci_identity_domains_groups.local_application.groups).display_name}"
}

# Own both enrollment and inventory statements under the existing policy name and description.
resource "oci_identity_policy" "runtime_application" {
  compartment_id = var.target.tenancy_ocid
  name           = "otm-development-localapp"
  description    = "Identity domain access for development administrator enrollment"
  statements = concat([
    "${local.local_application_subject} to use groups in tenancy",
    "${local.local_application_subject} to use users in tenancy",
    ], var.application_create_federated_users ? [
    # IAM restricts the domain and operation. Atlas enforces federation and suppresses notifications.
    "${local.local_application_subject} to manage users in tenancy where all {target.resource.domain.name = 'Default', request.operation = 'CreateUser'}",
    ] : [], [
    "${local.local_application_subject} to inspect organizations-entity in tenancy",
    ], var.application_tenancy_onboarding ? [
    # Child deletion is signed in the child. Never authorize a parent DELETE or restore.
    "${local.local_application_subject} to manage organizations-family in tenancy where any {request.operation = 'ListOrganizationTenancies', request.operation = 'GetOrganizationTenancy', request.operation = 'ListSenderInvitations', request.operation = 'GetSenderInvitation', request.operation = 'CreateSenderInvitation', request.operation = 'CreateChildTenancy', request.operation = 'GetWorkRequest'}",
    "${local.local_application_subject} to inspect tenancies in tenancy",
    "${local.local_application_subject} to use vaults in compartment otm-development where target.vault.id = '${oci_kms_vault.application.id}'",
    "${local.local_application_subject} to use keys in compartment otm-development where all {target.key.id = '${oci_kms_key.application_software.id}', any {request.permission = 'KEY_READ', request.permission = 'KEY_ENCRYPT', request.permission = 'KEY_DECRYPT'}}",
    # Preserve the existing development app grant on its exact live application Vault.
    "${local.local_application_subject} to manage secret-family in compartment otm-development where target.vault.id = '${oci_kms_vault.application.id}'",
  ] : ["${local.local_application_subject} to inspect organizations-tenancy in tenancy"])

  lifecycle { prevent_destroy = true }
}

# Keep live read permission during the ownership transfer. Retire the redundant OCI policy only
# after verifying the consolidated policy and obtaining approval for the exact deletion.
removed {
  from = module.organization_discovery
  lifecycle { destroy = false }
}
