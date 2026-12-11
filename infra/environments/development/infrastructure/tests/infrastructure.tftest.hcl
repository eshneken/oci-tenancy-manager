# Mock-only plans; no local OCI profile, cloud identity, remote backend or API is used.
mock_provider "oci" {
  override_during = plan
  mock_data "oci_identity_domains_groups" {
    defaults = {
      total_results = 1
      groups = [{
        id           = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        ocid         = "ocid1.group.oc1..syntheticlocalapp"
        display_name = "otm-development-localapp"
        tenancy_ocid = "ocid1.tenancy.oc1..synthetic"
      }]
    }
  }
}
override_resource {
  override_during = plan
  target          = oci_kms_key.application_software
  values          = { id = "ocid1.key.oc1.iad.syntheticsoftware" }
}
override_resource {
  override_during = plan
  target          = oci_kms_vault.application
  values          = { id = "ocid1.vault.oc1.iad.syntheticapplication" }
}
override_module { target = module.atlas_sso }
variables {
  identity_domain_url = "https://idcs-synthetic.identity.oraclecloud.com"
  atlas_sso = {
    corporate_idp_id = "dddddddddddddddddddddddddddddddd"
  }
  oci_auth                 = "ResourcePrincipal"
  hosting_compartment_ocid = "ocid1.compartment.oc1..development"
  target = {
    environment              = "development"
    tenancy_ocid             = "ocid1.tenancy.oc1..synthetic"
    object_storage_namespace = "syntheticnamespace"
    region                   = "us-ashburn-1"
  }
}
run "isolated_development_infrastructure" {
  command = plan
  assert {
    condition     = oci_kms_vault.application.compartment_id == var.hosting_compartment_ocid && oci_kms_key.application_software.compartment_id == var.hosting_compartment_ocid
    error_message = "Development infrastructure must use only its explicit compartment."
  }
  assert {
    condition     = oci_kms_vault.application.vault_type == "DEFAULT" && oci_kms_key.application_software.protection_mode == "SOFTWARE" && oci_kms_key.application_software.key_shape[0].algorithm == "AES" && oci_kms_key.application_software.key_shape[0].length == 32 && !oci_kms_key.application_software.is_auto_rotation_enabled
    error_message = "Use the shared Vault and software-protected AES-256 policy without unsupported automatic rotation."
  }
  assert {
    condition     = output.custody.key_ocid == oci_kms_key.application_software.id
    error_message = "Select the software-protected key for application custody."
  }
  assert {
    condition     = oci_kms_vault.application.freeform_tags["otm-environment"] == "development"
    error_message = "Development must not be labeled staging."
  }
  assert {
    condition     = alltrue([for key in concat(keys(oci_kms_vault.application.freeform_tags), keys(oci_kms_key.application_software.freeform_tags)) : can(regex("^[A-Za-z0-9-]+$", key))])
    error_message = "Vault and key tag keys must use OCI-compatible names."
  }
}
run "reject_api_key_auth" {
  command = plan
  variables { oci_auth = "APIKey" }
  expect_failures = [var.oci_auth]
}
run "reject_compartment_injection" {
  command = plan
  variables { hosting_compartment_ocid = "bad' compartment" }
  expect_failures = [var.hosting_compartment_ocid]
}
run "reject_staging_target" {
  command = plan
  variables {
    target = {
      environment              = "staging"
      tenancy_ocid             = "ocid1.tenancy.oc1..synthetic"
      object_storage_namespace = "syntheticnamespace"
      region                   = "us-ashburn-1"
    }
  }
  expect_failures = [var.target]
}

run "consolidated_local_policy_binds_exact_signer" {
  command = plan

  assert {
    condition = (
      oci_identity_policy.runtime_application.name == "otm-development-localapp" &&
      oci_identity_policy.runtime_application.compartment_id == var.target.tenancy_ocid &&
      oci_identity_policy.runtime_application.statements == tolist([
        "Allow group Default/otm-development-localapp to use groups in tenancy",
        "Allow group Default/otm-development-localapp to use users in tenancy",
        "Allow group Default/otm-development-localapp to inspect organizations-entity in tenancy",
        "Allow group Default/otm-development-localapp to inspect organizations-tenancy in tenancy",
      ])
    )
    error_message = "Development must use one root runtime policy with only the verified signer group's approved default privileges."
  }
}

run "consolidated_create_user_still_requires_opt_in" {
  command = plan
  variables { application_create_federated_users = true }

  assert {
    condition = alltrue([
      for statement in oci_identity_policy.runtime_application.statements :
      alltrue([for permission in ["KEY_EXPORT", "KEY_SIGN", "KEY_VERIFY"] : !strcontains(statement, permission)])
    ])
    error_message = "Onboarding must not add master-key export, signing or verification authority."
  }
  assert {
    condition = (
      length(oci_identity_policy.runtime_application.statements) == 5 &&
      oci_identity_policy.runtime_application.statements[2] ==
      "Allow group Default/otm-development-localapp to manage users in tenancy where all {target.resource.domain.name = 'Default', request.operation = 'CreateUser'}"
    )
    error_message = "Approved creation must preserve the exact Default domain and CreateUser operation restriction."
  }
}

run "reject_unrelated_local_application_group" {
  command = plan
  override_data {
    target = data.oci_identity_domains_groups.local_application
    values = {
      total_results = 1
      groups = [{
        id           = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        ocid         = "ocid1.group.oc1..syntheticlocalapp"
        display_name = "otm-development-localapp"
        tenancy_ocid = "ocid1.tenancy.oc1..syntheticother"
      }]
    }
  }
  expect_failures = [data.oci_identity_domains_groups.local_application]
}

# Both enabled inputs preserve the onboarding policy and exact invitation grants.
run "onboarding_matches_the_tested_development_policy" {
  command = plan
  variables {
    application_create_federated_users = true
    application_tenancy_onboarding     = true
  }
  assert {
    condition = oci_identity_policy.runtime_application.statements == tolist([
      "Allow group Default/otm-development-localapp to use groups in tenancy",
      "Allow group Default/otm-development-localapp to use users in tenancy",
      "Allow group Default/otm-development-localapp to manage users in tenancy where all {target.resource.domain.name = 'Default', request.operation = 'CreateUser'}",
      "Allow group Default/otm-development-localapp to inspect organizations-entity in tenancy",
      "Allow group Default/otm-development-localapp to manage organizations-tenancy in tenancy",
      "Allow group Default/otm-development-localapp to read organizations-sender-invitation in tenancy",
      "Allow group Default/otm-development-localapp to manage organizations-sender-invitation in tenancy where all {request.operation = 'CreateSenderInvitation', request.permission = 'ORGANIZATIONS_SENDER_INVITATION_CREATE'}",
      "Allow group Default/otm-development-localapp to inspect tenancies in tenancy",
      "Allow group Default/otm-development-localapp to use vaults in compartment otm-development where target.vault.id = '${oci_kms_vault.application.id}'",
      "Allow group Default/otm-development-localapp to use keys in compartment otm-development where all {target.key.id = '${oci_kms_key.application_software.id}', any {request.permission = 'KEY_READ', request.permission = 'KEY_ENCRYPT', request.permission = 'KEY_DECRYPT'}}",
      "Allow group Default/otm-development-localapp to manage secret-family in compartment otm-development where target.vault.id = '${oci_kms_vault.application.id}'",
    ])
    error_message = "Development onboarding must preserve its existing grants and use exact permissions for sender invitations."
  }
}
