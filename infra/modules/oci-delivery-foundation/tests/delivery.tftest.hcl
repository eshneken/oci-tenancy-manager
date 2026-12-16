# No live client, signer, or IAM calls are used to verify federation and policy shape.
mock_provider "oci" {
  override_during = plan

  mock_data "oci_identity_domains_app_roles" {
    defaults = {
      total_results = 1
      app_roles = [{
        id           = "cccccccccccccccccccccccccccccccc"
        display_name = "Application Administrator"
        admin_role   = true
        app          = [{ value = "IDCSAppId" }]
      }]
    }
  }

  mock_data "oci_identity_domains_grant" {
    defaults = {
      id              = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
      schemas         = ["urn:ietf:params:scim:schemas:oracle:idcs:Grant"]
      grant_mechanism = "ADMINISTRATOR_TO_DYNAMIC_RESOURCE_GROUP"
      app             = [{ value = "IDCSAppId" }]
      grantee         = [{ type = "DynamicResourceGroup", value = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" }]
      entitlement     = [{ attribute_name = "appRoles", attribute_value = "cccccccccccccccccccccccccccccccc" }]
    }
  }

  mock_resource "oci_identity_dynamic_group" {
    defaults = {
      id    = "ocid1.dynamicgroup.oc1..synthetic"
      state = "ACTIVE"
    }
  }

  mock_resource "oci_identity_domains_grant" {
    defaults = { id = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb" }
  }

  mock_data "oci_identity_domain" {
    defaults = {
      compartment_id = "ocid1.tenancy.oc1..synthetic"
      state          = "ACTIVE"
      display_name   = "Default"
      url            = "https://idcs-synthetic.identity.oraclecloud.com:443/"
    }
  }

  mock_resource "oci_identity_domains_app" {
    defaults = { name = "synthetic-exchange-client" }
  }
}

variables {
  exchange_write_response_qualified = true
  environment                       = "development"
  tenancy_ocid                      = "ocid1.tenancy.oc1..synthetic"
  identity_domain_ocid              = "ocid1.domain.oc1..synthetic"
  github = {
    repository          = "example/tenancy-manager"
    repository_id       = "1001"
    repository_owner_id = "1002"
  }
}

run "development_binds_exact_workflow_claims" {
  command = plan

  variables {
    owns_domain_settings = true
  }

  assert {
    condition = (
      oci_identity_domains_app.exchange[0].display_name == "otm-github-development" &&
      oci_identity_domains_app.exchange[0].idcs_endpoint == "https://idcs-synthetic.identity.oraclecloud.com" &&
      !oci_identity_domains_app.exchange[0].active &&
      !oci_identity_domains_app.exchange[0].is_login_target &&
      oci_identity_domains_app.exchange[0].is_oauth_client &&
      !oci_identity_domains_app.exchange[0].is_oauth_resource &&
      oci_identity_domains_app.exchange[0].client_type == "confidential" &&
      oci_identity_domains_app.exchange[0].trust_scope == "Explicit" &&
      toset(oci_identity_domains_app.exchange[0].allowed_grants) == toset(["client_credentials"]) &&
      !strcontains(lower(oci_identity_domains_app.exchange[0].attributes), "clientsecret")
    )
    error_message = "Configure only the projected, restricted confidential exchange client."
  }

  assert {
    condition = (
      oci_identity_domains_identity_propagation_trust.github[0].issuer == "https://token.actions.githubusercontent.com" &&
      oci_identity_domains_identity_propagation_trust.github[0].public_key_endpoint == "https://token.actions.githubusercontent.com/.well-known/jwks" &&
      !oci_identity_domains_identity_propagation_trust.github[0].active &&
      oci_identity_domains_identity_propagation_trust.github[0].subject_type == "Resource" &&
      oci_identity_domains_identity_propagation_trust.github[0].impersonating_resource == "githubactions" &&
      toset(oci_identity_domains_identity_propagation_trust.github[0].oauth_clients) == toset(["synthetic-exchange-client"]) &&
      oci_identity_domains_identity_propagation_trust.github[0].client_claim_name == "aud" &&
      toset(oci_identity_domains_identity_propagation_trust.github[0].client_claim_values) == toset(["otm-infrastructure-development"]) &&
      toset(oci_identity_domains_identity_propagation_trust.github[0].claim_propagations) == toset(["ext_workflow_ref", "ext_environment"]) &&
      tomap({ for claim in oci_identity_domains_identity_propagation_trust.github[0].claim_validations : claim.name => claim.value }) == tomap({
        repository_id       = "1001"
        repository_owner_id = "1002"
        environment         = "development"
        ref                 = "refs/heads/master"
        workflow_ref        = "example/tenancy-manager/.github/workflows/infra-development.yml@refs/heads/master"
      })
    )
    error_message = "Bind exactly the approved issuer, audience, application, claims, and propagations."
  }

  assert {
    condition = (
      length(oci_identity_policy.github_identity) == 1 &&
      oci_identity_policy.github_identity[0].name == "otm-github-identity" &&
      oci_identity_policy.github_identity[0].compartment_id == var.tenancy_ocid &&
      length(oci_identity_policy.github_identity[0].statements) == 4 &&
      alltrue([for idx, statement in oci_identity_policy.github_identity[0].statements :
        strcontains(statement, "request.principal.domain.id = 'ocid1.domain.oc1..synthetic'") &&
        strcontains(statement, "target.resource.domain.name = 'Default'") &&
        strcontains(statement, "request.principal.ext_environment = '${idx < 2 ? "development" : "staging"}'") &&
        strcontains(statement, "request.principal.ext_workflow_ref = 'example/tenancy-manager/.github/workflows/infra-${idx < 2 ? "development" : "staging"}.yml@refs/heads/master'") &&
        !strcontains(statement, "manage domains") &&
        !strcontains(statement, "DeleteGroup")
      ]) &&
      strcontains(oci_identity_policy.github_identity[0].statements[0], "target.resource.domain.name = 'Default', target.group.name = 'otm-development-users'") &&
      !strcontains(oci_identity_policy.github_identity[0].statements[0], "otm-staging") &&
      !strcontains(oci_identity_policy.github_identity[0].statements[1], "target.group.name") &&
      strcontains(oci_identity_policy.github_identity[0].statements[2], "any {target.group.name = 'otm-staging-users', target.group.name = 'otm-staging-database-provisioners'}") &&
      !strcontains(oci_identity_policy.github_identity[0].statements[2], "otm-development") &&
      !strcontains(oci_identity_policy.github_identity[0].statements[3], "target.group.name")
    )
    error_message = "One non-production identity policy must bind each workflow to its own native groups and keep domain management disabled."
  }

  assert {
    condition = (
      length(oci_identity_domains_setting.signing_keys) == 1 &&
      oci_identity_domains_setting.signing_keys[0].setting_id == "Settings" &&
      oci_identity_domains_setting.signing_keys[0].signing_cert_public_access &&
      oci_identity_domains_setting.signing_keys[0].csr_access == "none" &&
      length(oci_identity_policy.workflow_storage) == 0 &&
      length(oci_identity_policy.workflow_platform) == 0
    )
    error_message = "Development owns non-production Settings and retains its existing bootstrap IAM policy."
  }
}

run "staging_owns_exact_storage_only" {
  command = plan
  override_data {
    target = data.oci_identity_domain.selected
    values = { compartment_id = "ocid1.tenancy.oc1..synthetic", state = "ACTIVE", display_name = "otm-staging-exchange", url = "https://idcs-synthetic.identity.oraclecloud.com" }
  }

  variables {
    database_provisioning_vault_ocid = "ocid1.vault.oc1.iad.synthetic"
    environment                      = "staging"
    trust_active                     = true
    storage_policy = {
      compartment_ocid = "ocid1.compartment.oc1..syntheticstaging"
      bucket_name      = "otm-staging-tfstate"
      state_key        = "infrastructure/staging/terraform.tfstate"
    }
  }

  assert {
    condition = (
      length(oci_identity_domains_setting.signing_keys) == 0 &&
      oci_identity_policy.github_identity[0].name == "otm-staging-github-identity" &&
      alltrue([for statement in oci_identity_policy.github_identity[0].statements :
        strcontains(statement, "target.resource.domain.name = 'Default'") &&
        strcontains(statement, "request.principal.ext_environment = 'staging'") &&
        !strcontains(statement, "manage domains")
      ]) &&
      oci_identity_domains_identity_propagation_trust.github[0].active &&
      one(oci_identity_domains_identity_propagation_trust.github[0].client_claim_values) == "otm-infrastructure-staging" &&
      one(oci_identity_domains_identity_propagation_trust.github[0].oauth_clients) == oci_identity_domains_app.exchange[0].name &&
      length(oci_identity_domains_identity_propagation_trust.github[0].claim_validations) == 5 &&
      oci_identity_domains_app.exchange[0].active &&
      oci_identity_domains_app.exchange[0].display_name == "otm-github-staging" &&
      oci_identity_policy.workflow_storage[0].name == "otm-staging-github-infrastructure" &&
      oci_identity_policy.workflow_storage[0].compartment_id == var.storage_policy.compartment_ocid &&
      length(oci_identity_policy.workflow_storage[0].statements) == 8 &&
      alltrue([for statement in oci_identity_policy.workflow_storage[0].statements :
        strcontains(statement, "in compartment otm-staging") &&
        strcontains(statement, "request.principal.type = 'identityfederateddomainapp'") &&
        strcontains(statement, "request.principal.domain.id = 'ocid1.domain.oc1..synthetic'") &&
        strcontains(statement, "request.principal.ext_workflow_ref = 'example/tenancy-manager/.github/workflows/infra-staging.yml@refs/heads/master'") &&
        strcontains(statement, "request.principal.ext_environment = 'staging'") &&
        strcontains(statement, "target.bucket.name = 'otm-staging-tfstate'")
      ])
    )
    error_message = "Staging owns one dedicated trust, its separate root policy and isolated state access."
  }

  assert {
    condition = (
      length([for statement in oci_identity_policy.workflow_storage[0].statements :
        statement if strcontains(statement, "request.operation = 'DeleteObject'")
      ]) == 1 &&
      alltrue([for statement in oci_identity_policy.workflow_storage[0].statements :
        strcontains(statement, "target.object.name = 'infrastructure/staging/terraform.tfstate.lock'") if strcontains(statement, "request.operation = 'DeleteObject'")
      ]) &&
      alltrue([for statement in oci_identity_policy.workflow_storage[0].statements :
        strcontains(statement, "infrastructure-plans/staging/infrastructure/") && !strcontains(statement, "OBJECT_OVERWRITE")
        if strcontains(statement, "plan.tar")
      ])
    )
    error_message = "Only the exact lock may be removed, and saved plans cannot be overwritten."
  }
  assert {
    condition = (
      alltrue([for statement in oci_identity_policy.workflow_platform[0].statements : !strcontains(statement, "manage load-balancers")]) &&
      contains(oci_identity_policy.workflow_platform[0].statements, "Allow any-user to read api-workrequests in compartment otm-staging where all {${local.workflow_subject}}") &&
      oci_identity_policy.workflow_platform[0].name == "otm-staging-github-platform" &&
      oci_identity_policy.workflow_platform[0].compartment_id == var.storage_policy.compartment_ocid &&
      length(oci_identity_policy.workflow_platform[0].statements) <= 50 &&
      alltrue([for statement in oci_identity_policy.workflow_platform[0].statements :
        strcontains(statement, "in compartment otm-staging") &&
        strcontains(statement, "request.principal.type = 'identityfederateddomainapp'") &&
        strcontains(statement, "request.principal.domain.id = 'ocid1.domain.oc1..synthetic'") &&
        strcontains(statement, "request.principal.ext_workflow_ref = 'example/tenancy-manager/.github/workflows/infra-staging.yml@refs/heads/master'") &&
        strcontains(statement, "request.principal.ext_environment = 'staging'") &&
        !strcontains(statement, " in tenancy") &&
        !strcontains(statement, "manage all-resources") &&
        !strcontains(statement, "manage policies") &&
        !strcontains(statement, "UpdatePolicy") &&
        !strcontains(statement, "CreatePolicy") &&
        !strcontains(statement, "DeletePolicy") &&
        !strcontains(statement, "terraform.tfstate") &&
        !strcontains(statement, "target.bucket.name")
      ])
    )
    error_message = "Every platform grant must stay bound to this workflow and compartment, without direct IAM mutation or unrestricted secret-bundle fetch."
  }

  assert {
    condition = (
      alltrue([for operation in ["CreateVault", "CreateKey", "CreateSecret"] :
        anytrue([for statement in oci_identity_policy.workflow_platform[0].statements : strcontains(statement, "request.operation = '${operation}'")])
      ]) &&
      alltrue([for family in ["virtual-network-family", "cluster-family", "instance-family", "bastion-family", "postgres-db-systems", "api-gateways", "api-deployments"] :
        contains(oci_identity_policy.workflow_platform[0].statements, "Allow any-user to manage ${family} in compartment otm-staging where all {${local.workflow_subject}}")
      ]) &&
      one([for statement in oci_identity_policy.workflow_platform[0].statements : statement if strcontains(statement, "read secret-bundles")]) ==
      "Allow any-user to read secret-bundles in compartment otm-staging where all {${local.workflow_subject}, target.vault.id = 'ocid1.vault.oc1.iad.synthetic', target.secret.name = 'otm-staging-database-admin', request.operation = 'GetSecretBundle'}" &&
      one([for statement in oci_identity_policy.workflow_platform[0].statements : statement if strcontains(statement, "manage secrets")]) ==
      "Allow any-user to manage secrets in compartment otm-staging where all {${local.workflow_subject}, target.secret.name = 'otm-staging-database-admin', request.operation = 'CreateSecret', request.permission = 'SECRET_CREATE'}" &&
      one([for statement in oci_identity_policy.workflow_platform[0].statements : statement if strcontains(statement, "inspect policies")]) ==
      "Allow any-user to inspect policies in compartment otm-staging where all {${local.workflow_subject}, target.compartment.id = 'ocid1.compartment.oc1..syntheticstaging', target.policy.name = 'otm-staging-database-provisioning-read', request.operation = 'GetPolicy'}"
    )
    error_message = "Permit platform creation, one initial named secret, and only exact preapproved runtime policy refreshes."
  }

}

run "production_owns_its_settings" {
  command = plan

  variables {
    environment          = "production"
    identity_domain_ocid = "ocid1.domain.oc1..syntheticproduction"
    owns_domain_settings = true
    storage_policy = {
      compartment_ocid = "ocid1.compartment.oc1..syntheticproduction"
      bucket_name      = "otm-production-tfstate"
      state_key        = "infrastructure/production/terraform.tfstate"
    }
  }

  assert {
    condition = (
      data.oci_identity_domain.selected.domain_id == var.identity_domain_ocid &&
      oci_identity_domains_app.exchange[0].display_name == "otm-github-production" &&
      length(oci_identity_domains_identity_propagation_trust.github) == 1 &&
      one(oci_identity_domains_identity_propagation_trust.github[0].client_claim_values) == "otm-infrastructure-production" &&
      alltrue([for statement in oci_identity_policy.workflow_platform[0].statements :
        !can(regex(" (api-gateways|api-deployments|api-workrequests|load-balancers) ", statement))
      ]) &&
      oci_identity_policy.workflow_platform[0].name == "otm-production-github-platform" &&
      alltrue([for statement in oci_identity_policy.workflow_platform[0].statements : strcontains(statement, "request.principal.ext_environment = 'production'") && strcontains(statement, "in compartment otm-production")]) &&
      length(oci_identity_policy.github_identity) == 1 &&
      oci_identity_policy.github_identity[0].name == "otm-github-identity" &&
      oci_identity_policy.github_identity[0].compartment_id == var.tenancy_ocid &&
      length(oci_identity_policy.github_identity[0].statements) == 2 &&
      alltrue([for statement in oci_identity_policy.github_identity[0].statements :
        strcontains(statement, "request.principal.domain.id = 'ocid1.domain.oc1..syntheticproduction'") &&
        strcontains(statement, "request.principal.ext_environment = 'production'") &&
        strcontains(statement, "/infra-production.yml@refs/heads/master") &&
        !strcontains(statement, "otm-staging") &&
        !strcontains(statement, "otm-development") &&
        !strcontains(statement, "manage domains")
      ]) &&
      strcontains(oci_identity_policy.github_identity[0].statements[0], "any {target.group.name = 'otm-production-users', target.group.name = 'otm-production-database-provisioners'}") &&
      length(oci_identity_domains_setting.signing_keys) == 1 &&
      oci_identity_domains_setting.signing_keys[0].signing_cert_public_access
    )
    error_message = "Production manages Settings in its own approved identity domain."
  }
}

run "staging_cannot_own_shared_settings" {
  command = plan
  override_data {
    target = data.oci_identity_domain.selected
    values = { compartment_id = "ocid1.tenancy.oc1..synthetic", state = "ACTIVE", display_name = "otm-staging-exchange", url = "https://idcs-synthetic.identity.oraclecloud.com" }
  }

  variables {
    environment          = "staging"
    owns_domain_settings = true
  }

  expect_failures = [var.owns_domain_settings]
}

run "reject_non_default_domain" {
  command = plan

  override_data {
    target = data.oci_identity_domain.selected
    values = {
      compartment_id = "ocid1.tenancy.oc1..synthetic"
      display_name   = "Unrelated"
      state          = "ACTIVE"
      url            = "https://idcs-synthetic.identity.oraclecloud.com"
    }
  }

  expect_failures = [data.oci_identity_domain.selected]
}

run "reject_default_domain_for_staging" {
  command = plan
  variables {
    environment  = "staging"
    trust_active = true
  }
  expect_failures = [data.oci_identity_domain.selected]
}

run "preserve_existing_working_exchange" {
  command = plan
  variables {
    existing_exchange                 = { id = "11111111111111111111111111111111", name = "synthetic-existing" }
    trust_active                      = true
    exchange_write_response_qualified = false
  }
  assert {
    condition     = length(oci_identity_domains_app.exchange) == 0 && oci_identity_domains_identity_propagation_trust.github[0].active && toset(oci_identity_domains_identity_propagation_trust.github[0].oauth_clients) == toset(["synthetic-existing"])
    error_message = "An active legacy client must have zero native App resources and preserve its trust binding."
  }
}

run "refuse_unqualified_fresh_app" {
  command = plan
  variables { exchange_write_response_qualified = false }
  expect_failures = [var.exchange_write_response_qualified]
}

run "nonproduction_domain_management_requires_exact_opt_in" {
  command = plan

  variables {
    identity_app_management_environments = ["staging"]
  }

  assert {
    condition = one([
      for statement in oci_identity_policy.github_identity[0].statements :
      statement if strcontains(statement, "manage domains")
    ]) == "Allow any-user to manage domains in tenancy where all {request.principal.type = 'identityfederateddomainapp', request.principal.domain.id = 'ocid1.domain.oc1..synthetic', request.principal.ext_workflow_ref = 'example/tenancy-manager/.github/workflows/infra-staging.yml@refs/heads/master', request.principal.ext_environment = 'staging', target.domain.name = 'Default', target.domain.id = 'ocid1.domain.oc1..synthetic'}"
    error_message = "Explicit staging approval must add exactly one domain management statement with the staging workflow and shared domain ID."
  }
}

run "production_domain_management_uses_its_own_domain" {
  command = plan

  variables {
    environment                          = "production"
    identity_domain_ocid                 = "ocid1.domain.oc1..syntheticproduction"
    identity_app_management_environments = ["production"]
  }

  assert {
    condition = one([
      for statement in oci_identity_policy.github_identity[0].statements :
      statement if strcontains(statement, "manage domains")
    ]) == "Allow any-user to manage domains in tenancy where all {request.principal.type = 'identityfederateddomainapp', request.principal.domain.id = 'ocid1.domain.oc1..syntheticproduction', request.principal.ext_workflow_ref = 'example/tenancy-manager/.github/workflows/infra-production.yml@refs/heads/master', request.principal.ext_environment = 'production', target.domain.name = 'Default', target.domain.id = 'ocid1.domain.oc1..syntheticproduction'}"
    error_message = "Explicit production approval must bind only its protected workflow and independent domain."
  }
}

run "nonproduction_cannot_grant_production_domain_management" {
  command = plan

  variables {
    identity_app_management_environments = ["production"]
  }

  expect_failures = [var.identity_app_management_environments]
}

run "production_cannot_grant_staging_domain_management" {
  command = plan

  variables {
    environment                          = "production"
    identity_app_management_environments = ["staging"]
  }

  expect_failures = [var.identity_app_management_environments]
}

run "staging_cannot_grant_domain_management" {
  command = plan
  override_data {
    target = data.oci_identity_domain.selected
    values = { compartment_id = "ocid1.tenancy.oc1..synthetic", state = "ACTIVE", display_name = "otm-staging-exchange", url = "https://idcs-synthetic.identity.oraclecloud.com" }
  }

  variables {
    environment                          = "staging"
    identity_app_management_environments = ["staging"]
  }

  expect_failures = [var.identity_app_management_environments]
}

run "canonicalize_default_https_port" {
  command = plan

  override_data {
    target = data.oci_identity_domain.selected
    values = {
      compartment_id = "ocid1.tenancy.oc1..synthetic"
      display_name   = "Default"
      state          = "ACTIVE"
      url            = "https://idcs-synthetic.identity.oraclecloud.com:443"
    }
  }

  assert {
    condition     = output.identity_domain_url == "https://idcs-synthetic.identity.oraclecloud.com"
    error_message = "Normalize OCI's explicit default HTTPS port before handing the URL to the provider and workflow."
  }
}

run "reject_nondefault_domain_port" {
  command = plan

  override_data {
    target = data.oci_identity_domain.selected
    values = {
      compartment_id = "ocid1.tenancy.oc1..synthetic"
      display_name   = "Default"
      state          = "ACTIVE"
      url            = "https://idcs-synthetic.identity.oraclecloud.com:8444/"
    }
  }

  expect_failures = [data.oci_identity_domain.selected]
}

run "development_adoption_adds_exact_native_read" {
  command = plan

  variables {
    development_group_adoption_ocid      = "ocid1.group.oc1..syntheticatlas"
    identity_app_management_environments = ["development", "staging"]
  }

  assert {
    condition = (
      length(oci_identity_policy.github_identity[0].statements) == 6 &&
      oci_identity_policy.github_identity[0].statements[1] ==
      "Allow any-user to inspect groups in tenancy where all {request.principal.type = 'identityfederateddomainapp', request.principal.domain.id = 'ocid1.domain.oc1..synthetic', request.principal.ext_workflow_ref = 'example/tenancy-manager/.github/workflows/infra-development.yml@refs/heads/master', request.principal.ext_environment = 'development', any {all {target.resource.domain.name = 'Default', request.operation = 'ListGroups'}, all {target.group.name = 'otm-development-users', target.group.id = 'ocid1.group.oc1..syntheticatlas', request.operation = 'GetGroup'}}}" &&
      alltrue([for idx, statement in oci_identity_policy.github_identity[0].statements :
        !strcontains(statement, "syntheticatlas") if idx != 1
      ])
    )
    error_message = "Successful adoption read must use one exact native name and OCID inside the existing development inspect statement."
  }
}

run "hosted_policy_cannot_use_development_adoption_pin" {
  command = plan

  variables {
    environment                     = "production"
    development_group_adoption_ocid = "ocid1.group.oc1..syntheticatlas"
  }

  expect_failures = [var.development_group_adoption_ocid]
}

run "verified_dynamic_group_changes_development_subject_only" {
  command = plan

  variables {
    development_workflow_dynamic_group = {
      principal_ocid = "ocid1.identityfederateddomainapp.oc1..synthetic"
      existing = {
        group_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        grant_id = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
      }
    }
    development_group_adoption_ocid                    = "ocid1.group.oc1..syntheticatlas"
    identity_app_management_environments               = ["development", "staging"]
    runtime_application_policy_management_environments = ["development"]
    storage_policy = {
      compartment_ocid = "ocid1.compartment.oc1..syntheticdevelopment"
      bucket_name      = "otm-development-tfstate"
      state_key        = "custody/development/terraform.tfstate"
    }
  }

  override_data {
    target = data.oci_identity_domains_dynamic_resource_group.development_workflow[0]
    values = {
      id            = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      ocid          = "ocid1.dynamicgroup.oc1..synthetic"
      display_name  = "otm-development-github-identity"
      domain_ocid   = "ocid1.domain.oc1..synthetic"
      tenancy_ocid  = "ocid1.tenancy.oc1..synthetic"
      matching_rule = "resource.id = 'ocid1.identityfederateddomainapp.oc1..synthetic'"
    }
  }

  assert {
    condition = (
      length(oci_identity_policy.github_identity[0].statements) == 8 &&
      alltrue([for idx, statement in slice(oci_identity_policy.github_identity[0].statements, 0, 6) :
        contains([0, 1, 4], idx) ? (
          startswith(statement, "Allow dynamic-group Default/otm-development-github-identity to ") &&
          !strcontains(statement, "request.principal.domain.id") &&
          strcontains(statement, "request.principal.type = 'identityfederateddomainapp'") &&
          strcontains(statement, "request.principal.ext_workflow_ref = 'example/tenancy-manager/.github/workflows/infra-development.yml@refs/heads/master'") &&
          strcontains(statement, "request.principal.ext_environment = 'development'")
          ) : (
          startswith(statement, "Allow any-user to ") &&
          strcontains(statement, "request.principal.domain.id = 'ocid1.domain.oc1..synthetic'") &&
          strcontains(statement, "request.principal.ext_environment = 'staging'")
        )
      ]) &&
      strcontains(oci_identity_policy.github_identity[0].statements[1], "target.group.name = 'otm-development-users', target.group.id = 'ocid1.group.oc1..syntheticatlas', request.operation = 'GetGroup'") &&
      strcontains(oci_identity_policy.github_identity[0].statements[4], "target.domain.name = 'Default', target.domain.id = 'ocid1.domain.oc1..synthetic'") &&
      slice(oci_identity_policy.github_identity[0].statements, 6, 8) == tolist([
        "Allow dynamic-group Default/otm-development-github-identity to inspect policies in tenancy where all {request.principal.type = 'identityfederateddomainapp', request.principal.ext_workflow_ref = 'example/tenancy-manager/.github/workflows/infra-development.yml@refs/heads/master', request.principal.ext_environment = 'development', target.compartment.id = 'ocid1.tenancy.oc1..synthetic', target.policy.name = 'otm-development-localapp', request.operation = 'GetPolicy', request.permission = 'POLICY_READ'}",
        "Allow dynamic-group Default/otm-development-github-identity to manage policies in tenancy where all {request.principal.type = 'identityfederateddomainapp', request.principal.ext_workflow_ref = 'example/tenancy-manager/.github/workflows/infra-development.yml@refs/heads/master', request.principal.ext_environment = 'development', target.compartment.id = 'ocid1.tenancy.oc1..synthetic', target.policy.name = 'otm-development-localapp', any {all {request.operation = 'CreatePolicy', request.permission = 'POLICY_CREATE'}, all {request.operation = 'UpdatePolicy', request.permission = 'POLICY_UPDATE'}}}",
      ]) &&
      length(oci_identity_policy.workflow_platform) == 0 &&
      length(oci_identity_policy.workflow_storage[0].statements) == 8 &&
      alltrue([for statement in oci_identity_policy.workflow_storage[0].statements :
        startswith(statement, "Allow dynamic-group Default/otm-development-github-identity to ") &&
        !strcontains(statement, "request.principal.domain.id") &&
        strcontains(statement, "request.principal.type = 'identityfederateddomainapp'") &&
        strcontains(statement, "request.principal.ext_workflow_ref = 'example/tenancy-manager/.github/workflows/infra-development.yml@refs/heads/master'") &&
        strcontains(statement, "request.principal.ext_environment = 'development'") &&
        strcontains(statement, "target.bucket.name = 'otm-development-tfstate'")
      ])
    )
    error_message = "The qualified group changes only the development principal. The workflow claims and exact target pins must stay in place."
  }
}

run "domain_owner_can_delegate_staging_discovery_policy_only" {
  command = plan
  variables { runtime_application_policy_management_environments = ["staging"] }

  assert {
    condition = (
      length(oci_identity_policy.github_identity[0].statements) == 6 &&
      alltrue([for statement in slice(oci_identity_policy.github_identity[0].statements, 4, 6) :
        startswith(statement, "Allow any-user to ") &&
        strcontains(statement, "request.principal.domain.id = 'ocid1.domain.oc1..synthetic'") &&
        strcontains(statement, "request.principal.ext_workflow_ref = 'example/tenancy-manager/.github/workflows/infra-staging.yml@refs/heads/master'") &&
        strcontains(statement, "request.principal.ext_environment = 'staging'") &&
        strcontains(statement, "target.compartment.id = 'ocid1.tenancy.oc1..synthetic'") &&
        strcontains(statement, "target.policy.name = 'otm-staging-application'") &&
        !strcontains(statement, "ListPolicies") &&
        !strcontains(statement, "DeletePolicy")
      ])
    )
    error_message = "The shared domain owner must delegate only the staging workflow's exact root runtime application policy when opted in."
  }
}

run "production_discovery_policy_binding_is_independent" {
  command = plan

  variables {
    environment                                        = "production"
    tenancy_ocid                                       = "ocid1.tenancy.oc1..syntheticproduction"
    identity_domain_ocid                               = "ocid1.domain.oc1..syntheticproduction"
    runtime_application_policy_management_environments = ["production"]
  }

  override_data {
    target = data.oci_identity_domain.selected
    values = {
      compartment_id = "ocid1.tenancy.oc1..syntheticproduction"
      display_name   = "Default"
      state          = "ACTIVE"
      url            = "https://idcs-syntheticproduction.identity.oraclecloud.com"
    }
  }

  assert {
    condition = (
      length(oci_identity_policy.github_identity[0].statements) == 4 &&
      alltrue([for statement in slice(oci_identity_policy.github_identity[0].statements, 2, 4) :
        startswith(statement, "Allow any-user to ") &&
        strcontains(statement, "request.principal.domain.id = 'ocid1.domain.oc1..syntheticproduction'") &&
        strcontains(statement, "request.principal.ext_workflow_ref = 'example/tenancy-manager/.github/workflows/infra-production.yml@refs/heads/master'") &&
        strcontains(statement, "request.principal.ext_environment = 'production'") &&
        strcontains(statement, "target.compartment.id = 'ocid1.tenancy.oc1..syntheticproduction'") &&
        strcontains(statement, "target.policy.name = 'otm-production-application'") &&
        !strcontains(statement, "ListPolicies") &&
        !strcontains(statement, "DeletePolicy")
      ])
    )
    error_message = "Production may delegate only its own root policy, workflow, tenancy, and identity domain."
  }
}

run "nonproduction_cannot_delegate_production_discovery_policy" {
  command = plan
  variables { runtime_application_policy_management_environments = ["production"] }
  expect_failures = [var.runtime_application_policy_management_environments]
}

run "staging_cannot_own_discovery_policy_delegation" {
  command = plan
  override_data {
    target = data.oci_identity_domain.selected
    values = { compartment_id = "ocid1.tenancy.oc1..synthetic", state = "ACTIVE", display_name = "otm-staging-exchange", url = "https://idcs-synthetic.identity.oraclecloud.com" }
  }
  variables {
    environment                                        = "staging"
    runtime_application_policy_management_environments = ["staging"]
  }
  expect_failures = [var.runtime_application_policy_management_environments]
}

run "reject_broader_development_workflow_group" {
  command = plan

  variables {
    development_workflow_dynamic_group = {
      principal_ocid = "ocid1.identityfederateddomainapp.oc1..synthetic"
      existing = {
        group_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        grant_id = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
      }
    }
  }

  override_data {
    target = data.oci_identity_domains_dynamic_resource_group.development_workflow[0]
    values = {
      id            = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      ocid          = "ocid1.dynamicgroup.oc1..synthetic"
      display_name  = "otm-development-github-identity"
      domain_ocid   = "ocid1.domain.oc1..synthetic"
      tenancy_ocid  = "ocid1.tenancy.oc1..synthetic"
      matching_rule = "ANY {resource.id = 'ocid1.identityfederateddomainapp.oc1..synthetic', resource.type = 'instance'}"
    }
  }

  expect_failures = [data.oci_identity_domains_dynamic_resource_group.development_workflow]
}

run "reject_development_workflow_group_from_another_domain" {
  command = plan

  variables {
    development_workflow_dynamic_group = {
      principal_ocid = "ocid1.identityfederateddomainapp.oc1..synthetic"
      existing = {
        group_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        grant_id = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
      }
    }
  }

  override_data {
    target = data.oci_identity_domains_dynamic_resource_group.development_workflow[0]
    values = {
      id            = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      ocid          = "ocid1.dynamicgroup.oc1..synthetic"
      display_name  = "otm-development-github-identity"
      domain_ocid   = "ocid1.domain.oc1..syntheticforeign"
      tenancy_ocid  = "ocid1.tenancy.oc1..synthetic"
      matching_rule = "resource.id = 'ocid1.identityfederateddomainapp.oc1..synthetic'"
    }
  }

  expect_failures = [data.oci_identity_domains_dynamic_resource_group.development_workflow]
}

run "reject_development_workflow_group_response_guid_mismatch" {
  command = plan

  variables {
    development_workflow_dynamic_group = {
      principal_ocid = "ocid1.identityfederateddomainapp.oc1..synthetic"
      existing = {
        group_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        grant_id = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
      }
    }
  }

  override_data {
    target = data.oci_identity_domains_dynamic_resource_group.development_workflow[0]
    values = {
      id            = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
      ocid          = "ocid1.dynamicgroup.oc1..synthetic"
      display_name  = "otm-development-github-identity"
      domain_ocid   = "ocid1.domain.oc1..synthetic"
      tenancy_ocid  = "ocid1.tenancy.oc1..synthetic"
      matching_rule = "resource.id = 'ocid1.identityfederateddomainapp.oc1..synthetic'"
    }
  }

  expect_failures = [data.oci_identity_domains_dynamic_resource_group.development_workflow]
}

run "hosted_policy_cannot_use_development_dynamic_group" {
  command = plan

  variables {
    environment = "production"
    development_workflow_dynamic_group = {
      principal_ocid = "ocid1.identityfederateddomainapp.oc1..synthetic"
      existing = {
        group_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        grant_id = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
      }
    }
  }

  expect_failures = [var.development_workflow_dynamic_group]
}

run "omitted_adoption_is_not_fresh_creation_approval" {
  command = plan

  variables {
    development_workflow_dynamic_group = {
      principal_ocid = "ocid1.identityfederateddomainapp.oc1..synthetic"
    }
  }

  expect_failures = [var.development_workflow_dynamic_group]
}

run "reject_unverified_application_administrator_role" {
  command = plan

  variables {
    development_workflow_dynamic_group = {
      principal_ocid = "ocid1.identityfederateddomainapp.oc1..synthetic"
      create_fresh   = true
    }
  }

  override_data {
    target = data.oci_identity_domains_app_roles.application_administrator[0]
    values = {
      total_results = 2
      app_roles     = []
    }
  }

  expect_failures = [data.oci_identity_domains_app_roles.application_administrator]
}

run "reject_adoption_grant_for_a_different_group" {
  command = plan

  variables {
    development_workflow_dynamic_group = {
      principal_ocid = "ocid1.identityfederateddomainapp.oc1..synthetic"
      existing = {
        group_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        grant_id = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
      }
    }
  }

  override_data {
    target = data.oci_identity_domains_dynamic_resource_group.development_workflow[0]
    values = {
      id            = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      ocid          = "ocid1.dynamicgroup.oc1..synthetic"
      display_name  = "otm-development-github-identity"
      domain_ocid   = "ocid1.domain.oc1..synthetic"
      tenancy_ocid  = "ocid1.tenancy.oc1..synthetic"
      matching_rule = "resource.id = 'ocid1.identityfederateddomainapp.oc1..synthetic'"
    }
  }

  override_data {
    target = data.oci_identity_domains_grant.development_application_administrator[0]
    values = {
      grantee = [{ type = "DynamicResourceGroup", value = "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee" }]
    }
  }

  expect_failures = [data.oci_identity_domains_grant.development_application_administrator]
}
