# Identity is the exact cluster/namespace/service-account tuple, never the node dynamic group.
locals {
  namespace = "otm-${var.environment}"
  readers   = toset(["api", "worker"])
  workload_subjects = {
    for role in local.readers :
    role => "request.principal.type = 'workload', request.principal.cluster_id = '${var.cluster_ocid}', request.principal.namespace = '${local.namespace}', request.principal.service_account = 'otm-${role}'"
  }
}

# Organizations discovery requires a tenancy-root policy. Vault statements retain the exact
# hosting compartment, workload and application Vault boundaries.
resource "oci_identity_policy" "application" {
  compartment_id = var.tenancy_ocid
  name           = "otm-${var.environment}-application"
  description    = "Runtime access for OCI Tenancy Manager"
  statements = concat(var.login_secrets == null ? [] : [
    for id in values(var.login_secrets) :
    "Allow any-user to read secret-family in compartment otm-${var.environment} where all {${local.workload_subjects.api}, target.secret.id = '${id}', any {request.operation = 'GetSecret', request.operation = 'GetSecretBundle'}}"
    ], var.login_secrets == null ? [] : [
    # Native IAM lists require both inspect grants without a domain target. Keep
    # domain reads and membership writes separately scoped below.
    for resource in ["users", "groups"] :
    "Allow any-user to inspect ${resource} in tenancy where all {${local.workload_subjects.api}, request.operation = 'ListUserGroupMemberships'}"
    ], var.login_secrets == null ? [] : [
    "Allow any-user to read users in tenancy where all {${local.workload_subjects.api}, target.resource.domain.name = 'Default'}",
    "Allow any-user to read groups in tenancy where all {${local.workload_subjects.api}, target.resource.domain.name = 'Default'}",
    "Allow any-user to manage users in tenancy where all {${local.workload_subjects.api}, target.resource.domain.name = 'Default', request.operation = 'CreateUser'}",
    # Native membership operations use the exact group OCID, without a SCIM domain condition.
    "Allow any-user to use users in tenancy where all {${local.workload_subjects.api}, any {request.operation = 'AddUserToGroup', request.operation = 'RemoveUserFromGroup'}}",
    "Allow any-user to use groups in tenancy where all {${local.workload_subjects.api}, target.group.id = '${var.login_group_ocid}', any {request.operation = 'AddUserToGroup', request.operation = 'RemoveUserFromGroup'}}",
    ], [
    for role in local.readers :
    "Allow any-user to read secret-family in compartment otm-${var.environment} where all {${local.workload_subjects[role]}, target.vault.id = '${var.application_vault_ocid}'}" if var.login_secrets == null && (!var.application_tenancy_onboarding || role == "api")
    ], [
    "Allow any-user to inspect organizations-entity in tenancy where all {${local.workload_subjects.api}}",
    "Allow any-user to inspect organizations-tenancy in tenancy where all {${local.workload_subjects.api}}",
    "Allow any-user to inspect tenancies in tenancy where all {${local.workload_subjects.api}, request.permission = 'TENANCY_INSPECT', any {request.operation = 'GetTenancy', request.operation = 'ListRegionSubscriptions'}}",
    ], var.application_tenancy_onboarding ? [
    "Allow any-user to read organizations-sender-invitation in tenancy where all {${local.workload_subjects.api}}",
    "Allow any-user to manage organizations-sender-invitation in tenancy where all {${local.workload_subjects.api}, request.operation = 'CreateSenderInvitation', request.permission = 'ORGANIZATIONS_SENDER_INVITATION_CREATE'}",
    "Allow any-user to read organizations-tenancy in tenancy where all {${local.workload_subjects.api}, request.operation = 'GetOrganizationTenancy', request.permission = 'ORGANIZATIONS_TENANCY_READ'}",
    "Allow any-user to read organizations-tenancy in tenancy where all {${local.workload_subjects.worker}, request.operation = 'GetOrganizationTenancy', request.permission = 'ORGANIZATIONS_TENANCY_READ'}",
    "Allow any-user to manage organizations-tenancy in tenancy where all {${local.workload_subjects.worker}, request.operation = 'CreateChildTenancy', request.permission = 'ORGANIZATIONS_TENANCY_CREATE'}",
    "Allow any-user to inspect organizations-tenancy in tenancy where all {${local.workload_subjects.worker}}",
    "Allow any-user to inspect organizations-entity in tenancy where all {${local.workload_subjects.worker}}",
    "Allow any-user to inspect tenancies in tenancy where all {${local.workload_subjects.worker}}",
    "Allow any-user to use vaults in compartment otm-${var.environment} where all {${local.workload_subjects.worker}, target.vault.id = '${var.application_vault_ocid}'}",
    "Allow any-user to use keys in compartment otm-${var.environment} where all {${local.workload_subjects.worker}, target.key.id = '${coalesce(var.application_key_ocid, "unconfigured")}', any {request.permission = 'KEY_READ', request.permission = 'KEY_ENCRYPT', request.permission = 'KEY_DECRYPT'}}",
    "Allow any-user to read secret-family in compartment otm-${var.environment} where all {${local.workload_subjects.worker}, target.vault.id = '${var.application_vault_ocid}'}",
    "Allow any-user to manage secrets in compartment otm-${var.environment} where all {${local.workload_subjects.worker}, target.vault.id = '${var.application_vault_ocid}', request.operation = 'CreateSecret', request.permission = 'SECRET_CREATE'}",
    "Allow any-user to manage secrets in compartment otm-${var.environment} where all {${local.workload_subjects.worker}, target.vault.id = '${var.application_vault_ocid}', request.operation = 'UpdateSecret', request.permission = 'SECRET_UPDATE'}",
    "Allow any-user to manage secrets in compartment otm-${var.environment} where all {${local.workload_subjects.worker}, target.vault.id = '${var.application_vault_ocid}', request.operation = 'ScheduleSecretVersionDeletion', request.permission = 'SECRET_UPDATE', target.secret.name = /otm-automation-key-*/}",
    "Allow any-user to manage secret-versions in compartment otm-${var.environment} where all {${local.workload_subjects.worker}, target.vault.id = '${var.application_vault_ocid}', request.operation = 'ScheduleSecretVersionDeletion', request.permission = 'SECRET_VERSION_DELETE', target.secret.name = /otm-automation-key-*/}",
    "Allow any-user to manage secrets in compartment otm-${var.environment} where all {${local.workload_subjects.worker}, target.vault.id = '${var.application_vault_ocid}', request.operation = 'ScheduleSecretVersionDeletion', request.permission = 'SECRET_UPDATE', target.secret.name = /otm-recovery-password-*/}",
    "Allow any-user to manage secret-versions in compartment otm-${var.environment} where all {${local.workload_subjects.worker}, target.vault.id = '${var.application_vault_ocid}', request.operation = 'ScheduleSecretVersionDeletion', request.permission = 'SECRET_VERSION_DELETE', target.secret.name = /otm-recovery-password-*/}",
    "Allow any-user to manage secrets in compartment otm-${var.environment} where all {${local.workload_subjects.worker}, target.vault.id = '${var.application_vault_ocid}', request.operation = 'ScheduleSecretDeletion', request.permission = 'SECRET_DELETE', target.secret.name = /otm-bootstrap-key-*/}",
    "Allow any-user to manage secrets in compartment otm-${var.environment} where all {${local.workload_subjects.worker}, target.vault.id = '${var.application_vault_ocid}', request.operation = 'ScheduleSecretDeletion', request.permission = 'SECRET_DELETE', target.secret.name = /otm-automation-key-*/}",
    "Allow any-user to manage secrets in compartment otm-${var.environment} where all {${local.workload_subjects.worker}, target.vault.id = '${var.application_vault_ocid}', request.operation = 'ScheduleSecretDeletion', request.permission = 'SECRET_DELETE', target.secret.name = /otm-recovery-password-*/}",
  ] : [])

  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = !var.application_tenancy_onboarding || var.application_key_ocid != null
      error_message = "Onboarding writes require this environment's exact software key binding."
    }
  }
}

# A prior deployment may still have separate reader policies. Retire obsolete OCI policies only
# after verifying consolidated access and approving their exact deletion.
removed {
  from = oci_identity_policy.reader
  lifecycle { destroy = false }
}
# No secret values, kubeconfig tokens or newly granted identity are returned.
output "access" {
  sensitive = true
  value = {
    environment            = var.environment
    cluster_ocid           = var.cluster_ocid
    namespace              = local.namespace
    application_vault_ocid = var.application_vault_ocid
    service_accounts       = { for role in local.readers : role => "otm-${role}" if var.login_secrets == null || role == "api" || var.application_tenancy_onboarding }
    policy_ocids           = { for role in local.readers : role => oci_identity_policy.application.id if var.login_secrets == null || role == "api" || var.application_tenancy_onboarding }
  }
}
