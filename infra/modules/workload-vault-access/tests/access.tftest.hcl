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
      length(oci_identity_policy.application.statements) == 24 &&
      alltrue([for purpose in ["automation-key", "recovery-password"] : length([for statement in oci_identity_policy.application.statements : statement if strcontains(statement, "ScheduleSecretDeletion") && strcontains(statement, "SECRET_DELETE") && strcontains(statement, "target.secret.name = /otm-${purpose}-*/")]) == 1]) &&
      alltrue([for purpose in ["automation-key", "recovery-password"] : alltrue([for permission in ["SECRET_UPDATE", "SECRET_VERSION_DELETE"] : length([for statement in oci_identity_policy.application.statements : statement if strcontains(statement, "ScheduleSecretVersionDeletion") && strcontains(statement, "request.permission = '${permission}'") && strcontains(statement, "target.secret.name = /otm-${purpose}-*/")]) == 1])]) &&
      alltrue([for statement in oci_identity_policy.application.statements : !strcontains(statement, "ScheduleSecretVersionDeletion") || (
        strcontains(statement, "service_account = 'otm-worker'") && strcontains(statement, "in compartment otm-${var.environment}") && strcontains(statement, var.application_vault_ocid) &&
        (strcontains(statement, "manage secrets ") && strcontains(statement, "request.permission = 'SECRET_UPDATE'") ||
        strcontains(statement, "manage secret-versions ") && strcontains(statement, "request.permission = 'SECRET_VERSION_DELETE'"))
      )]) &&
      length([for statement in oci_identity_policy.application.statements : statement if strcontains(statement, "service_account = 'otm-worker'")]) == 17 &&
      length([for statement in oci_identity_policy.application.statements : statement if strcontains(statement, "manage organizations-tenancy") && strcontains(statement, "request.operation = 'CreateChildTenancy'") && strcontains(statement, "request.permission = 'ORGANIZATIONS_TENANCY_CREATE'")]) == 1 &&
      length([for statement in oci_identity_policy.application.statements : statement if strcontains(statement, "ScheduleSecretDeletion") && strcontains(statement, "target.secret.name = /otm-bootstrap-key-*/")]) == 1 &&
      length([for statement in oci_identity_policy.application.statements : statement if strcontains(statement, "to read organizations-sender-invitation in tenancy") && strcontains(statement, "service_account = 'otm-api'")]) == 1 &&
      length([for statement in oci_identity_policy.application.statements : statement if strcontains(statement, "to manage organizations-sender-invitation in tenancy") && strcontains(statement, "service_account = 'otm-api'") && strcontains(statement, "request.operation = 'CreateSenderInvitation'") && strcontains(statement, "request.permission = 'ORGANIZATIONS_SENDER_INVITATION_CREATE'")]) == 1 &&
      alltrue([for role in ["api", "worker"] : length([for statement in oci_identity_policy.application.statements : statement if strcontains(statement, "to read organizations-tenancy in tenancy") && strcontains(statement, "service_account = 'otm-${role}'") && strcontains(statement, "request.operation = 'GetOrganizationTenancy'") && strcontains(statement, "request.permission = 'ORGANIZATIONS_TENANCY_READ'")]) == 1]) &&
      alltrue([for statement in oci_identity_policy.application.statements : !strcontains(statement, " to manage ") || strcontains(statement, "service_account = 'otm-worker'") || (
        strcontains(statement, "to manage organizations-sender-invitation in tenancy") && strcontains(statement, "service_account = 'otm-api'") && strcontains(statement, "request.operation = 'CreateSenderInvitation'") && strcontains(statement, "request.permission = 'ORGANIZATIONS_SENDER_INVITATION_CREATE'")
      )]) &&
      alltrue([for statement in oci_identity_policy.application.statements : !strcontains(statement, " to use keys ") || (strcontains(statement, var.application_key_ocid) && strcontains(statement, "KEY_ENCRYPT") && strcontains(statement, "KEY_DECRYPT"))]) &&
      alltrue([for statement in oci_identity_policy.application.statements : !(strcontains(statement, "secret-family") || strcontains(statement, "manage secrets") || strcontains(statement, "manage secret-versions")) || (
        strcontains(statement, "in compartment otm-${var.environment}") && strcontains(statement, var.application_vault_ocid)
      )])
    )
    error_message = "The worker retains onboarding and exact Vault/key writes. The API can only create sender invitations."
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
