# Identity is the exact cluster/namespace/service-account tuple, never the node dynamic group.
locals {
  # The parent discovers children and initiates onboarding. Only a child signs its own DELETE.
  organization_operations = {
    api    = ["ListOrganizations", "ListOrganizationTenancies", "GetOrganizationTenancy", "ListSenderInvitations", "GetSenderInvitation", "CreateSenderInvitation"]
    worker = ["ListOrganizations", "ListOrganizationTenancies", "GetOrganizationTenancy", "CreateChildTenancy", "GetWorkRequest"]
  }
  # Limit operations. CreateSecret and UpdateSecret still accept provider-supported settings.
  credential_operations = ["GetSecret", "GetSecretBundle", "ListSecretVersions", "GetSecretVersion", "CreateSecret", "UpdateSecret", "ScheduleSecretDeletion"]
  # Keep SSO and MFA secrets out of child-credential access.
  child_names = "any {target.secret.name = /otm-bootstrap-key-*/, target.secret.name = /otm-automation-key-*/, target.secret.name = /otm-recovery-password-*/}"
  namespace   = "otm-${var.environment}"
  readers     = toset(["api", "worker"])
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
    # Match development for native IAM membership. The application checks the exact
    # domain, bound group and user before writing. The workload itself has tenancy-wide use.
    "Allow any-user to use groups in tenancy where all {${local.workload_subjects.api}}",
    "Allow any-user to use users in tenancy where all {${local.workload_subjects.api}}",
    "Allow any-user to manage users in tenancy where all {${local.workload_subjects.api}, target.resource.domain.name = 'Default', request.operation = 'CreateUser'}",
    ], [
    for role in local.readers :
    "Allow any-user to read secret-family in compartment otm-${var.environment} where all {${local.workload_subjects[role]}, target.vault.id = '${var.application_vault_ocid}'}" if var.login_secrets == null && (!var.application_tenancy_onboarding || role == "api")
    ], var.application_tenancy_onboarding ? [
    for role, operations in local.organization_operations :
    "Allow any-user to manage organizations-family in tenancy where all {${local.workload_subjects[role]}, any {${join(", ", [for op in operations : "request.operation = '${op}'"])}}}"
    ] : [
    "Allow any-user to inspect organizations-entity in tenancy where all {${local.workload_subjects.api}}",
    "Allow any-user to inspect organizations-tenancy in tenancy where all {${local.workload_subjects.api}}",
    ], [
    "Allow any-user to inspect tenancies in tenancy where all {${local.workload_subjects.api}, request.permission = 'TENANCY_INSPECT', any {request.operation = 'GetTenancy', request.operation = 'ListRegionSubscriptions'}}",
    ], var.email_delivery ? [
    "Allow any-user to use approved-senders in compartment otm-${var.environment} where all {${local.workload_subjects.worker}, request.permission = 'APPROVED_SENDER_USE'}",
    ] : [], var.application_tenancy_onboarding && var.login_secrets != null ? [
    "Allow any-user to read secret-family in compartment otm-${var.environment} where all {${local.workload_subjects.api}, target.vault.id = '${var.application_vault_ocid}', ${local.child_names}}",
    ] : [], var.application_tenancy_onboarding ? [
    # Reconciliation lists metadata in the application Vault without reading login bundles.
    "Allow any-user to inspect secrets in compartment otm-${var.environment} where all {${local.workload_subjects.worker}, target.vault.id = '${var.application_vault_ocid}', request.operation = 'ListSecrets', request.permission = 'SECRET_INSPECT'}",
    "Allow any-user to inspect tenancies in tenancy where all {${local.workload_subjects.worker}}",
    "Allow any-user to use vaults in compartment otm-${var.environment} where all {${local.workload_subjects.worker}, target.vault.id = '${var.application_vault_ocid}'}",
    "Allow any-user to use keys in compartment otm-${var.environment} where all {${local.workload_subjects.worker}, target.key.id = '${coalesce(var.application_key_ocid, "unconfigured")}', any {request.permission = 'KEY_READ', request.permission = 'KEY_ENCRYPT', request.permission = 'KEY_DECRYPT'}}",
    "Allow any-user to manage secret-family in compartment otm-${var.environment} where all {${local.workload_subjects.worker}, target.vault.id = '${var.application_vault_ocid}', ${local.child_names}, any {${join(", ", [for op in local.credential_operations : "request.operation = '${op}'"])}}}",
    # Bootstrap credentials retire as whole secrets. Only permanent credentials rotate versions.
    "Allow any-user to manage secret-family in compartment otm-${var.environment} where all {${local.workload_subjects.worker}, target.vault.id = '${var.application_vault_ocid}', request.operation = 'ScheduleSecretVersionDeletion', any {target.secret.name = /otm-automation-key-*/, target.secret.name = /otm-recovery-password-*/}}",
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
    service_accounts       = { for role in local.readers : role => "otm-${role}" if var.login_secrets == null || role == "api" || var.application_tenancy_onboarding || var.email_delivery }
    policy_ocids           = { for role in local.readers : role => oci_identity_policy.application.id if var.login_secrets == null || role == "api" || var.application_tenancy_onboarding || var.email_delivery }
  }
}
