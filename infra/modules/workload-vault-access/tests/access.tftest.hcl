# IAM statements are planned synthetically; no live identity or authorization is exercised.
mock_provider "oci" {
  override_during = plan
  mock_resource "oci_identity_policy" {
    defaults = { id = "ocid1.policy.oc1..synthetic" }
  }
}
variables {
  environment            = "staging"
  tenancy_ocid           = "ocid1.tenancy.oc1..syntheticstaging"
  cluster_ocid           = "ocid1.cluster.oc1.iad.synthetic"
  application_vault_ocid = "ocid1.vault.oc1.iad.syntheticapplication"
}
run "consolidated_staging_runtime_permissions" {
  command = plan
  assert {
    condition = (
      oci_identity_policy.application.name == "otm-staging-application" &&
      oci_identity_policy.application.compartment_id == var.tenancy_ocid &&
      output.access.policy_ocids.api == oci_identity_policy.application.id &&
      output.access.policy_ocids.worker == oci_identity_policy.application.id
    )
    error_message = "Staging must attach one policy at its tenancy root and preserve both workload output bindings."
  }
  assert {
    condition = toset(oci_identity_policy.application.statements) == toset(concat([
      for role in ["api", "worker"] :
      "Allow any-user to read secret-family in compartment otm-staging where all {request.principal.type = 'workload', request.principal.cluster_id = '${var.cluster_ocid}', request.principal.namespace = 'otm-staging', request.principal.service_account = 'otm-${role}', target.vault.id = '${var.application_vault_ocid}'}"
      ], [
      "Allow any-user to inspect organizations-entity in tenancy where all {request.principal.type = 'workload', request.principal.cluster_id = '${var.cluster_ocid}', request.principal.namespace = 'otm-staging', request.principal.service_account = 'otm-api'}",
      "Allow any-user to inspect organizations-tenancy in tenancy where all {request.principal.type = 'workload', request.principal.cluster_id = '${var.cluster_ocid}', request.principal.namespace = 'otm-staging', request.principal.service_account = 'otm-api'}",
      "Allow any-user to inspect tenancies in tenancy where all {request.principal.type = 'workload', request.principal.cluster_id = '${var.cluster_ocid}', request.principal.namespace = 'otm-staging', request.principal.service_account = 'otm-api', request.permission = 'TENANCY_INSPECT', any {request.operation = 'GetTenancy', request.operation = 'ListRegionSubscriptions'}}",
    ]))
    error_message = "Consolidation retains exact API and worker Vault grants and only the API's scoped discovery grants."
  }
}
run "exact_production_namespace" {
  command = plan
  variables {
    environment  = "production"
    tenancy_ocid = "ocid1.tenancy.oc1..syntheticproduction"
  }
  assert {
    condition = (
      oci_identity_policy.application.name == "otm-production-application" &&
      oci_identity_policy.application.compartment_id == var.tenancy_ocid &&
      output.access.namespace == "otm-production" &&
      alltrue([for statement in oci_identity_policy.application.statements : strcontains(statement, "namespace = 'otm-production'")])
    )
    error_message = "Production IAM must not use staging's namespace."
  }
}
run "reject_local_environment" {
  command = plan
  variables { environment = "local" }
  expect_failures = [var.environment]
}
run "reject_cluster_injection" {
  command = plan
  variables { cluster_ocid = "bad' or anything" }
  expect_failures = [var.cluster_ocid]
}
run "reject_non_tenancy_attachment" {
  command = plan
  variables { tenancy_ocid = "ocid1.compartment.oc1..synthetic" }
  expect_failures = [var.tenancy_ocid]
}
run "reject_wrong_vault_type" {
  command = plan
  variables { application_vault_ocid = "ocid1.compartment.oc1..synthetic" }
  expect_failures = [var.application_vault_ocid]
}

# Onboarding authority is an explicit opt-in and is confined to the worker identity.
run "onboarding_worker_permissions" {
  command = plan
  variables {
    application_tenancy_onboarding = true
    application_key_ocid           = "ocid1.key.oc1.iad.syntheticsoftware"
  }
  assert {
    condition = alltrue([
      for statement in oci_identity_policy.application.statements :
      alltrue([for permission in ["KEY_EXPORT", "KEY_SIGN", "KEY_VERIFY"] : !strcontains(statement, permission)])
    ])
    error_message = "Onboarding must not add master-key export, signing or verification authority."
  }
  assert {
    condition = (
      alltrue([for grant in oci_identity_policy.application.statements :
        !strcontains(grant, "organizations-") || contains([
          "Allow any-user to manage organizations-family in tenancy where all {${local.workload_subjects.api}, any {request.operation = 'ListOrganizations', request.operation = 'ListOrganizationTenancies', request.operation = 'GetOrganizationTenancy', request.operation = 'ListSenderInvitations', request.operation = 'GetSenderInvitation', request.operation = 'CreateSenderInvitation'}}",
          "Allow any-user to manage organizations-family in tenancy where all {${local.workload_subjects.worker}, any {request.operation = 'ListOrganizations', request.operation = 'ListOrganizationTenancies', request.operation = 'GetOrganizationTenancy', request.operation = 'CreateChildTenancy', request.operation = 'GetWorkRequest'}}"
        ], grant)
      ]) &&
      contains(oci_identity_policy.application.statements, "Allow any-user to inspect secrets in compartment otm-staging where all {${local.workload_subjects.worker}, target.vault.id = '${var.application_vault_ocid}', request.operation = 'ListSecrets', request.permission = 'SECRET_INSPECT'}") &&
      length(distinct([for grant in oci_identity_policy.application.statements : grant if strcontains(grant, "organizations-family")])) == 2 &&
      contains(oci_identity_policy.application.statements, "Allow any-user to manage secret-family in compartment otm-staging where all {${local.workload_subjects.worker}, target.vault.id = '${var.application_vault_ocid}', any {target.secret.name = /otm-bootstrap-key-*/, target.secret.name = /otm-automation-key-*/, target.secret.name = /otm-recovery-password-*/}, any {request.operation = 'GetSecret', request.operation = 'GetSecretBundle', request.operation = 'ListSecretVersions', request.operation = 'GetSecretVersion', request.operation = 'CreateSecret', request.operation = 'UpdateSecret', request.operation = 'ScheduleSecretDeletion'}}") &&
      alltrue([for grant in oci_identity_policy.application.statements : !strcontains(grant, " to use keys ") || (strcontains(grant, var.application_key_ocid) && strcontains(grant, "KEY_ENCRYPT") && strcontains(grant, "KEY_DECRYPT"))])
    )
    error_message = "Keep the exact child lifecycle operations and exclude parent deletion, restore and unrelated credential changes."
  }
}
run "production_onboarding_isolated" {
  command = plan
  variables {
    environment                    = "production"
    application_tenancy_onboarding = true
    application_key_ocid           = "ocid1.key.oc1.iad.syntheticsoftware"
  }
  assert {
    condition     = alltrue([for statement in oci_identity_policy.application.statements : strcontains(statement, "namespace = 'otm-production'") && !strcontains(statement, "otm-staging") && strcontains(statement, var.cluster_ocid)])
    error_message = "All production permissions must preserve the exact production namespace and cluster."
  }
}
run "onboarding_requires_key" {
  command = plan
  variables { application_tenancy_onboarding = true }
  expect_failures = [oci_identity_policy.application]
}
run "reject_wrong_key_type" {
  command = plan
  variables { application_key_ocid = "ocid1.vault.oc1..a" }
  expect_failures = [var.application_key_ocid]
}

run "isolated_administrator_login" {
  command = plan
  variables {
    login_secrets = { client = "ocid1.vaultsecret.oc1.iad.client", mfa = "ocid1.vaultsecret.oc1.iad.mfa" }
  }
  assert {
    condition = (
      length(oci_identity_policy.application.statements) == 8 &&
      alltrue([for resource in ["users", "groups"] : contains(oci_identity_policy.application.statements,
        "Allow any-user to use ${resource} in tenancy where all {${local.workload_subjects.api}}"
      )]) &&
      alltrue([for grant in oci_identity_policy.application.statements : strcontains(grant, "request.principal.service_account = 'otm-api'") && strcontains(grant, "request.principal.namespace = 'otm-staging'") && strcontains(grant, var.cluster_ocid)]) &&
      alltrue([for id in values(var.login_secrets) : length([for grant in oci_identity_policy.application.statements : grant if strcontains(grant, "target.secret.id = '${id}'")]) == 1]) &&
      contains(oci_identity_policy.application.statements, "Allow any-user to manage users in tenancy where all {${local.workload_subjects.api}, target.resource.domain.name = 'Default', request.operation = 'CreateUser'}") &&
      !contains(keys(output.access.service_accounts), "worker")
    )
    error_message = "Only the API may use the application login secrets and staging membership."
  }
}

run "production_administrator_login" {
  command = plan
  variables {
    environment   = "production"
    login_secrets = { client = "ocid1.vaultsecret.oc1.iad.client", mfa = "ocid1.vaultsecret.oc1.iad.mfa" }
  }
  assert {
    condition = (
      length(oci_identity_policy.application.statements) == 8 &&
      alltrue([for resource in ["users", "groups"] : contains(oci_identity_policy.application.statements,
        "Allow any-user to use ${resource} in tenancy where all {${local.workload_subjects.api}}"
      )]) &&
      alltrue([for grant in oci_identity_policy.application.statements : strcontains(grant, "request.principal.service_account = 'otm-api'") && strcontains(grant, "request.principal.namespace = 'otm-production'") && strcontains(grant, var.cluster_ocid)]) &&
      alltrue([for id in values(var.login_secrets) : length([for grant in oci_identity_policy.application.statements : grant if strcontains(grant, "target.secret.id = '${id}'")]) == 1]) &&
      contains(oci_identity_policy.application.statements, "Allow any-user to manage users in tenancy where all {${local.workload_subjects.api}, target.resource.domain.name = 'Default', request.operation = 'CreateUser'}") &&
      !contains(keys(output.access.service_accounts), "worker")
    )
    error_message = "Only the API may use the application login secrets and production membership."
  }
}

run "reject_aliased_credentials" {
  command = plan
  variables {
    login_secrets = { client = "ocid1.vaultsecret.oc1.iad.client", mfa = "ocid1.vaultsecret.oc1.iad.client" }
  }
  expect_failures = [var.login_secrets]
}

run "staging_worker_mail" {
  command = plan
  variables {
    environment    = "staging"
    email_delivery = true
    login_secrets  = { client = "ocid1.vaultsecret.oc1.iad.client", mfa = "ocid1.vaultsecret.oc1.iad.mfa" }
  }
  assert {
    condition = (
      [for grant in oci_identity_policy.application.statements : grant if strcontains(grant, "approved-senders")] == ["Allow any-user to use approved-senders in compartment otm-staging where all {${local.workload_subjects.worker}, request.permission = 'APPROVED_SENDER_USE'}"] &&
      length(oci_identity_policy.application.statements) == 9 &&
      length([for grant in oci_identity_policy.application.statements : grant if strcontains(grant, "otm-worker")]) == 1
    )
    error_message = "Email alone must add exactly one worker grant without adding access to credentials or tenancy operations."
  }
}

run "production_worker_mail" {
  command = plan
  variables {
    environment    = "production"
    email_delivery = true
    login_secrets  = { client = "ocid1.vaultsecret.oc1.iad.client", mfa = "ocid1.vaultsecret.oc1.iad.mfa" }
  }
  assert {
    condition = (
      [for grant in oci_identity_policy.application.statements : grant if strcontains(grant, "approved-senders")] == ["Allow any-user to use approved-senders in compartment otm-production where all {${local.workload_subjects.worker}, request.permission = 'APPROVED_SENDER_USE'}"] &&
      length(oci_identity_policy.application.statements) == 9 &&
      length([for grant in oci_identity_policy.application.statements : grant if strcontains(grant, "otm-worker")]) == 1
    )
    error_message = "Email alone must add exactly one worker grant without adding access to credentials or tenancy operations."
  }
}

run "staging_full_lifecycle" {
  command = plan
  variables {
    environment                    = "staging"
    application_tenancy_onboarding = true
    email_delivery                 = true
    application_key_ocid           = "ocid1.key.oc1.iad.syntheticsoftware"
    login_secrets                  = { client = "ocid1.vaultsecret.oc1.iad.client", mfa = "ocid1.vaultsecret.oc1.iad.mfa" }
  }
  assert {
    condition = (
      length(oci_identity_policy.application.statements) == 16 &&
      alltrue([for grant in oci_identity_policy.application.statements :
        strcontains(grant, var.cluster_ocid) && strcontains(grant, "namespace = 'otm-staging'") &&
        !strcontains(grant, "DeleteOrganizationTenancy") && !strcontains(grant, "RestoreOrganizationTenancy") &&
        (!strcontains(grant, "secret-family") || strcontains(grant, local.child_names) ||
        (strcontains(grant, "ScheduleSecretVersionDeletion") && strcontains(grant, local.workload_subjects.worker) && strcontains(grant, var.application_vault_ocid) && !strcontains(grant, "bootstrap-key") && strcontains(grant, "any {target.secret.name = /otm-automation-key-*/, target.secret.name = /otm-recovery-password-*/}")) || (strcontains(grant, local.workload_subjects.api) && strcontains(grant, "target.secret.id = ")))
      ]) &&
      alltrue([for op in ["CreateChildTenancy", "CreateSenderInvitation", "GetWorkRequest", "ListSecrets", "ScheduleSecretDeletion", "ScheduleSecretVersionDeletion"] :
        length([for grant in oci_identity_policy.application.statements : grant if strcontains(grant, "request.operation = '${op}'")]) == 1
      ])
    )
    error_message = "Both hosted roots must support lifecycle and cleanup without permitting parent deletion or worker access to login credentials."
  }
}

run "production_full_lifecycle" {
  command = plan
  variables {
    environment                    = "production"
    application_tenancy_onboarding = true
    email_delivery                 = true
    application_key_ocid           = "ocid1.key.oc1.iad.syntheticsoftware"
    login_secrets                  = { client = "ocid1.vaultsecret.oc1.iad.client", mfa = "ocid1.vaultsecret.oc1.iad.mfa" }
  }
  assert {
    condition = (
      length(oci_identity_policy.application.statements) == 16 &&
      alltrue([for grant in oci_identity_policy.application.statements :
        strcontains(grant, var.cluster_ocid) && strcontains(grant, "namespace = 'otm-production'") &&
        !strcontains(grant, "DeleteOrganizationTenancy") && !strcontains(grant, "RestoreOrganizationTenancy") &&
        (!strcontains(grant, "secret-family") || strcontains(grant, local.child_names) ||
        (strcontains(grant, "ScheduleSecretVersionDeletion") && strcontains(grant, local.workload_subjects.worker) && strcontains(grant, var.application_vault_ocid) && !strcontains(grant, "bootstrap-key") && strcontains(grant, "any {target.secret.name = /otm-automation-key-*/, target.secret.name = /otm-recovery-password-*/}")) || (strcontains(grant, local.workload_subjects.api) && strcontains(grant, "target.secret.id = ")))
      ]) &&
      alltrue([for op in ["CreateChildTenancy", "CreateSenderInvitation", "GetWorkRequest", "ListSecrets", "ScheduleSecretDeletion", "ScheduleSecretVersionDeletion"] :
        length([for grant in oci_identity_policy.application.statements : grant if strcontains(grant, "request.operation = '${op}'")]) == 1
      ])
    )
    error_message = "Both hosted roots must support lifecycle and cleanup without permitting parent deletion or worker access to login credentials."
  }
}
