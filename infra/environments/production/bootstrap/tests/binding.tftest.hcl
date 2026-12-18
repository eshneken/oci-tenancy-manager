# Only a mocked provider runs: no OCI calls or credentials, including during plan.
mock_provider "oci" {
  override_during = plan

  mock_data "oci_identity_compartment" {
    defaults = { compartment_id = "ocid1.tenancy.oc1..syntheticproduction", name = "otm-production", state = "ACTIVE" }
  }
  mock_resource "oci_identity_compartment" {
    defaults = { id = "ocid1.compartment.oc1..syntheticproduction", state = "ACTIVE" }
  }
  mock_data "oci_identity_domain" {
    defaults = {
      compartment_id = "ocid1.tenancy.oc1..syntheticproduction"
      state          = "ACTIVE"
      display_name   = "Default"
      url            = "https://idcs-syntheticproduction.identity.oraclecloud.com"
    }
  }
  mock_resource "oci_identity_domains_app" {
    defaults = { name = "synthetic-exchange-production" }
  }
  mock_data "oci_objectstorage_namespace" {
    defaults = { namespace = "syntheticproduction" }
  }
}
override_resource {
  target          = oci_identity_compartment.hosting
  override_during = plan
  values          = { id = "ocid1.compartment.oc1..syntheticproduction", state = "ACTIVE" }
}


override_resource {
  target          = module.delivery.oci_identity_domains_app.exchange
  override_during = plan
  values          = { name = "synthetic-exchange-production" }
}

override_data {
  target          = module.delivery.data.oci_identity_domain.selected
  override_during = plan
  values = {
    compartment_id = "ocid1.tenancy.oc1..syntheticproduction"
    state          = "ACTIVE"
    display_name   = "Default"
    url            = "https://idcs-syntheticproduction.identity.oraclecloud.com"
  }
}

mock_provider "github" {}
mock_provider "external" {}
override_module {
  target = module.github_environment
}
# Exercise the mandatory Settings import without calling OCI.
override_resource {
  target          = module.delivery.oci_identity_domains_setting.signing_keys[0]
  override_during = plan
  values = {
    id                         = "Settings"
    csr_access                 = "none"
    signing_cert_public_access = true
  }
}

variables {
  github_environment = {
    reviewer_user_ids  = [1003]
    settings_file      = "synthetic.json"
    kubernetes_version = "v1.34.1"
    postgresql_version = "16"
  }
  github_delivery = {
    exchange_write_response_qualified = true
    identity_domain_ocid              = "ocid1.domain.oc1..syntheticproduction"
    repository                        = "example/tenancy-manager"
    repository_id                     = "1001"
    repository_owner_id               = "1002"
  }
  hosting_compartment_ocid = "ocid1.compartment.oc1..syntheticproduction"
  target = {
    environment              = "production"
    tenancy_ocid             = "ocid1.tenancy.oc1..syntheticproduction"
    object_storage_namespace = "syntheticproduction"
  }
}

run "fixed_environment_and_backend" {
  command = plan
  assert {
    condition     = output.environment_binding.environment == "production" && output.state_backend.bucket == "otm-production-tfstate"
    error_message = "This root must retain its own environment and bucket."
  }
  assert {
    condition     = output.state_backend.region == "us-ashburn-1" && output.state_backend.key == "infrastructure/production/terraform.tfstate"
    error_message = "Backend references must remain bound to the reviewed target."
  }
}

run "reject_other_environment_record" {
  command = plan
  variables {
    target = {
      environment              = "staging"
      tenancy_ocid             = "ocid1.tenancy.oc1..syntheticproduction"
      object_storage_namespace = "syntheticproduction"
    }
  }
  expect_failures = [var.target]
}

run "reject_api_key_fallback" {
  command = plan
  variables { oci_auth = "APIKey" }
  expect_failures = [var.oci_auth]
}

run "reject_empty_profile" {
  command = plan
  variables { oci_profile = " " }
  expect_failures = [var.oci_profile]
}

run "explicit_resource_principal" {
  command = plan
  variables { oci_auth = "ResourcePrincipal" }
  assert {
    condition     = output.environment_binding.environment == "production"
    error_message = "An explicit auth selection must not change the environment."
  }
}

run "explicit_hosting_compartment_reaches_all_resources" {
  command = plan
  assert {
    condition = (
      output.environment_binding.compartment_ocid == oci_identity_compartment.hosting.id &&
      oci_identity_compartment.hosting.name == "otm-production" &&
      oci_identity_compartment.hosting.compartment_id == var.target.tenancy_ocid &&
      !oci_identity_compartment.hosting.enable_delete
    )
    error_message = "Every resource group must use the single environment-selected hosting compartment."
  }
}
run "reject_invalid_hosting_compartment" {
  command = plan
  variables { hosting_compartment_ocid = "not-a-compartment" }
  expect_failures = [var.hosting_compartment_ocid]
}

run "connects_environment_delivery" {
  command = plan

  variables {
    github_delivery = {
      exchange_write_response_qualified = true
      identity_domain_ocid              = "ocid1.domain.oc1..syntheticproduction"
      repository                        = "example/tenancy-manager"
      repository_id                     = "1001"
      repository_owner_id               = "1002"
    }
  }

  assert {
    condition     = output.github_exchange_client_id == "synthetic-exchange-production" && output.identity_domain_url == "https://idcs-syntheticproduction.identity.oraclecloud.com"
    error_message = "Expose only the fixed environment's exchange client ID for protected handoff."
  }
}

# Reject a pinned sibling before Terraform can propose renaming it into the environment.
run "reject_unrelated_compartment_adoption" {
  command = plan
  override_data {
    target          = data.oci_identity_compartment.adoption[0]
    override_during = plan
    values          = { name = "unrelated", state = "ACTIVE" }
  }
  expect_failures = [data.oci_identity_compartment.adoption]
}

run "no_login_before_gateway" {
  command = plan
  assert {
    condition     = length(module.production_login) == 0
    error_message = "No registration without an explicitly selected production gateway."
  }
}

run "login_verified" {
  command = plan
  variables {
    production_login = {
      domain_id        = "ocid1.domain.oc1..example"
      gateway_id       = "ocid1.apigateway.oc1.iad.example"
      corporate_idp_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    }
  }
  override_module {
    target = module.production_login
  }
  override_data {
    target          = data.oci_apigateway_gateway.login[0]
    override_during = plan
    values          = { compartment_id = "ocid1.compartment.oc1..syntheticproduction", state = "ACTIVE", display_name = "otm-production", endpoint_type = "PUBLIC", hostname = "example.apigateway.us-ashburn-1.oci.customer-oci.com" }
  }
  override_data {
    target          = data.oci_identity_domain.login[0]
    override_during = plan
    values          = { compartment_id = "ocid1.tenancy.oc1..syntheticproduction", state = "ACTIVE", display_name = "Default", url = "https://idcs-example.identity.oraclecloud.com:443" }
  }
  override_data {
    target          = data.oci_identity_domains_identity_provider.login[0]
    override_during = plan
    values          = { enabled = true, id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" }
  }
}

run "login_wrong_gateway" {
  command = plan
  variables {
    production_login = {
      domain_id        = "ocid1.domain.oc1..example"
      gateway_id       = "ocid1.apigateway.oc1.iad.example"
      corporate_idp_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    }
  }
  override_module {
    target = module.production_login
  }
  override_data {
    target          = data.oci_apigateway_gateway.login[0]
    override_during = plan
    values          = { compartment_id = "ocid1.compartment.oc1..other", state = "ACTIVE", display_name = "otm-production", endpoint_type = "PUBLIC", hostname = "example.apigateway.us-ashburn-1.oci.customer-oci.com" }
  }
  override_data {
    target          = data.oci_identity_domain.login[0]
    override_during = plan
    values          = { compartment_id = "ocid1.tenancy.oc1..syntheticproduction", state = "ACTIVE", display_name = "Default", url = "https://idcs-example.identity.oraclecloud.com:443" }
  }
  override_data {
    target          = data.oci_identity_domains_identity_provider.login[0]
    override_during = plan
    values          = { enabled = true, id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" }
  }
  expect_failures = [data.oci_apigateway_gateway.login]
}

run "login_wrong_domain" {
  command = plan
  variables {
    production_login = {
      domain_id        = "ocid1.domain.oc1..example"
      gateway_id       = "ocid1.apigateway.oc1.iad.example"
      corporate_idp_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    }
  }
  override_module {
    target = module.production_login
  }
  override_data {
    target          = data.oci_apigateway_gateway.login[0]
    override_during = plan
    values          = { compartment_id = "ocid1.compartment.oc1..syntheticproduction", state = "ACTIVE", display_name = "otm-production", endpoint_type = "PUBLIC", hostname = "example.apigateway.us-ashburn-1.oci.customer-oci.com" }
  }
  override_data {
    target          = data.oci_identity_domain.login[0]
    override_during = plan
    values          = { compartment_id = "ocid1.tenancy.oc1..other", state = "ACTIVE", display_name = "Default", url = "https://idcs-example.identity.oraclecloud.com:443" }
  }
  override_data {
    target          = data.oci_identity_domains_identity_provider.login[0]
    override_during = plan
    values          = { enabled = true, id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" }
  }
  expect_failures = [data.oci_identity_domain.login]
}

run "login_disabled_provider" {
  command = plan
  variables {
    production_login = {
      domain_id        = "ocid1.domain.oc1..example"
      gateway_id       = "ocid1.apigateway.oc1.iad.example"
      corporate_idp_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    }
  }
  override_module {
    target = module.production_login
  }
  override_data {
    target          = data.oci_apigateway_gateway.login[0]
    override_during = plan
    values          = { compartment_id = "ocid1.compartment.oc1..syntheticproduction", state = "ACTIVE", display_name = "otm-production", endpoint_type = "PUBLIC", hostname = "example.apigateway.us-ashburn-1.oci.customer-oci.com" }
  }
  override_data {
    target          = data.oci_identity_domain.login[0]
    override_during = plan
    values          = { compartment_id = "ocid1.tenancy.oc1..syntheticproduction", state = "ACTIVE", display_name = "Default", url = "https://idcs-example.identity.oraclecloud.com:443" }
  }
  override_data {
    target          = data.oci_identity_domains_identity_provider.login[0]
    override_during = plan
    values          = { enabled = false, id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" }
  }
  expect_failures = [data.oci_identity_domains_identity_provider.login]
}

run "fresh_database_reader" {
  command = plan
  assert {
    condition     = oci_identity_group.database_provisioners.name == "otm-production-database-provisioners" && length(oci_identity_policy.database_reader) == 0
    error_message = "A fresh bootstrap must create the native group and wait for a Vault binding."
  }
}

# A retained exact Vault binding grants only the two intended reads.
run "bound_database_reader" {
  command = plan
  variables { database_provisioning_vault_ocid = "ocid1.vault.oc1.iad.synthetic.binding" }
  override_data {
    target = data.oci_kms_vault.database_provisioning[0]
    values = { id = "ocid1.vault.oc1.iad.synthetic.binding", compartment_id = "ocid1.compartment.oc1..syntheticproduction", display_name = "otm-production-database-provisioning", state = "ACTIVE" }
  }
  assert {
    condition = toset(oci_identity_policy.database_reader[0].statements) == toset([
      for kind in ["secret-family", "vaults"] : "Allow group Default/otm-production-database-provisioners to read ${kind} in compartment otm-production where target.vault.id = 'ocid1.vault.oc1.iad.synthetic.binding'"
    ])
    error_message = "Only the two operator reads may reference the selected database Vault."
  }
}

# Reject a Vault with an incorrect compartment before granting operator access.
run "reject_database_vault_compartment" {
  command = plan
  variables { database_provisioning_vault_ocid = "ocid1.vault.oc1.iad.synthetic.binding" }
  override_data {
    target = data.oci_kms_vault.database_provisioning[0]
    values = { id = "ocid1.vault.oc1.iad.synthetic.binding", compartment_id = "ocid1.compartment.oc1..other", display_name = "otm-production-database-provisioning", state = "ACTIVE" }
  }
  expect_failures = [data.oci_kms_vault.database_provisioning[0]]
}

# Reject a Vault with an incorrect name before granting operator access.
run "reject_database_vault_name" {
  command = plan
  variables { database_provisioning_vault_ocid = "ocid1.vault.oc1.iad.synthetic.binding" }
  override_data {
    target = data.oci_kms_vault.database_provisioning[0]
    values = { id = "ocid1.vault.oc1.iad.synthetic.binding", compartment_id = "ocid1.compartment.oc1..syntheticproduction", display_name = "otm-production-application-secrets", state = "ACTIVE" }
  }
  expect_failures = [data.oci_kms_vault.database_provisioning[0]]
}

# Reject a Vault with an incorrect state before granting operator access.
run "reject_database_vault_state" {
  command = plan
  variables { database_provisioning_vault_ocid = "ocid1.vault.oc1.iad.synthetic.binding" }
  override_data {
    target = data.oci_kms_vault.database_provisioning[0]
    values = { id = "ocid1.vault.oc1.iad.synthetic.binding", compartment_id = "ocid1.compartment.oc1..syntheticproduction", display_name = "otm-production-database-provisioning", state = "PENDING_DELETION" }
  }
  expect_failures = [data.oci_kms_vault.database_provisioning[0]]
}

run "database_routine" {
  command = plan
  variables {
    database_provisioning_vault_ocid = "ocid1.vault.oc1.iad.synthetic.binding"
    database_workloads = {
      cluster_id        = "ocid1.cluster.oc1.iad.synthetic"
      key_id            = "ocid1.key.oc1.iad.synthetic"
      administrator_id  = "ocid1.vaultsecret.oc1.iad.synthetic"
      bootstrap_enabled = false
    }
  }
  override_data {
    override_during = plan
    target          = data.oci_kms_vault.database_provisioning[0]
    values          = { id = "ocid1.vault.oc1.iad.synthetic.binding", compartment_id = "ocid1.compartment.oc1..syntheticproduction", display_name = "otm-production-database-provisioning", state = "ACTIVE" }
  }

  override_data {
    override_during = plan
    target          = data.oci_vault_secret.database_administrator[0]
    values          = { id = "ocid1.vaultsecret.oc1.iad.synthetic", secret_name = "otm-production-database-admin", state = "ACTIVE", compartment_id = "ocid1.compartment.oc1..syntheticproduction", vault_id = "ocid1.vault.oc1.iad.synthetic.binding", key_id = "ocid1.key.oc1.iad.synthetic" }
  }
  override_data {
    override_during = plan
    target          = data.oci_containerengine_cluster.database_target[0]
    values          = { name = "otm-production", state = "ACTIVE", compartment_id = "ocid1.compartment.oc1..syntheticproduction" }
  }
  override_resource {
    override_during = plan
    target          = oci_vault_secret.database_login["api"]
    values          = { id = "ocid1.vaultsecret.oc1.iad.api" }
  }
  override_resource {
    override_during = plan
    target          = oci_vault_secret.database_login["worker"]
    values          = { id = "ocid1.vaultsecret.oc1.iad.worker" }
  }
  override_resource {
    override_during = plan
    target          = oci_vault_secret.database_login["migration"]
    values          = { id = "ocid1.vaultsecret.oc1.iad.migration" }
  }

  assert {
    condition     = length(oci_identity_policy.database_workloads[0].statements) == 3 && alltrue([for role in ["api", "worker", "migration"] : length([for stmt in oci_identity_policy.database_workloads[0].statements : stmt if strcontains(stmt, "request.principal.namespace = 'otm-production', request.principal.service_account = 'otm-${role}', target.secret.id = 'ocid1.vaultsecret.oc1.iad.${role}'")]) == 1]) && length([for stmt in oci_identity_policy.database_workloads[0].statements : stmt if strcontains(stmt, "request.principal.namespace = 'otm-production-bootstrap'")]) == 0
    error_message = "Each login belongs to one workload. Only the temporary bootstrap may read all four."
  }
}

run "database_temporary" {
  command = plan
  variables {
    database_provisioning_vault_ocid = "ocid1.vault.oc1.iad.synthetic.binding"
    database_workloads = {
      cluster_id        = "ocid1.cluster.oc1.iad.synthetic"
      key_id            = "ocid1.key.oc1.iad.synthetic"
      administrator_id  = "ocid1.vaultsecret.oc1.iad.synthetic"
      bootstrap_enabled = true
    }
  }
  override_data {
    override_during = plan
    target          = data.oci_kms_vault.database_provisioning[0]
    values          = { id = "ocid1.vault.oc1.iad.synthetic.binding", compartment_id = "ocid1.compartment.oc1..syntheticproduction", display_name = "otm-production-database-provisioning", state = "ACTIVE" }
  }

  override_data {
    override_during = plan
    target          = data.oci_vault_secret.database_administrator[0]
    values          = { id = "ocid1.vaultsecret.oc1.iad.synthetic", secret_name = "otm-production-database-admin", state = "ACTIVE", compartment_id = "ocid1.compartment.oc1..syntheticproduction", vault_id = "ocid1.vault.oc1.iad.synthetic.binding", key_id = "ocid1.key.oc1.iad.synthetic" }
  }
  override_data {
    override_during = plan
    target          = data.oci_containerengine_cluster.database_target[0]
    values          = { name = "otm-production", state = "ACTIVE", compartment_id = "ocid1.compartment.oc1..syntheticproduction" }
  }
  override_resource {
    override_during = plan
    target          = oci_vault_secret.database_login["api"]
    values          = { id = "ocid1.vaultsecret.oc1.iad.api" }
  }
  override_resource {
    override_during = plan
    target          = oci_vault_secret.database_login["worker"]
    values          = { id = "ocid1.vaultsecret.oc1.iad.worker" }
  }
  override_resource {
    override_during = plan
    target          = oci_vault_secret.database_login["migration"]
    values          = { id = "ocid1.vaultsecret.oc1.iad.migration" }
  }

  assert {
    condition     = length(oci_identity_policy.database_workloads[0].statements) == 7 && alltrue([for role in ["api", "worker", "migration"] : length([for stmt in oci_identity_policy.database_workloads[0].statements : stmt if strcontains(stmt, "request.principal.namespace = 'otm-production', request.principal.service_account = 'otm-${role}', target.secret.id = 'ocid1.vaultsecret.oc1.iad.${role}'")]) == 1]) && length([for stmt in oci_identity_policy.database_workloads[0].statements : stmt if strcontains(stmt, "request.principal.namespace = 'otm-production-bootstrap'")]) == 4
    error_message = "Each login belongs to one workload. Only the temporary bootstrap may read all four."
  }
}

run "reject_foreign_database_admin" {
  command = plan
  variables {
    database_provisioning_vault_ocid = "ocid1.vault.oc1.iad.synthetic.binding"
    database_workloads = {
      cluster_id        = "ocid1.cluster.oc1.iad.synthetic"
      key_id            = "ocid1.key.oc1.iad.synthetic"
      administrator_id  = "ocid1.vaultsecret.oc1.iad.synthetic"
      bootstrap_enabled = true
    }
  }
  override_data {
    override_during = plan
    target          = data.oci_kms_vault.database_provisioning[0]
    values          = { id = "ocid1.vault.oc1.iad.synthetic.binding", compartment_id = "ocid1.compartment.oc1..syntheticproduction", display_name = "otm-production-database-provisioning", state = "ACTIVE" }
  }

  override_data {
    override_during = plan
    target          = data.oci_vault_secret.database_administrator[0]
    values          = { id = "ocid1.vaultsecret.oc1.iad.synthetic", secret_name = "foreign", state = "ACTIVE", compartment_id = "ocid1.compartment.oc1..syntheticproduction", vault_id = "ocid1.vault.oc1.iad.synthetic.binding", key_id = "ocid1.key.oc1.iad.synthetic" }
  }
  override_data {
    override_during = plan
    target          = data.oci_containerengine_cluster.database_target[0]
    values          = { name = "otm-production", state = "ACTIVE", compartment_id = "ocid1.compartment.oc1..syntheticproduction" }
  }
  override_resource {
    override_during = plan
    target          = oci_vault_secret.database_login["api"]
    values          = { id = "ocid1.vaultsecret.oc1.iad.api" }
  }
  override_resource {
    override_during = plan
    target          = oci_vault_secret.database_login["worker"]
    values          = { id = "ocid1.vaultsecret.oc1.iad.worker" }
  }
  override_resource {
    override_during = plan
    target          = oci_vault_secret.database_login["migration"]
    values          = { id = "ocid1.vaultsecret.oc1.iad.migration" }
  }

  expect_failures = [data.oci_vault_secret.database_administrator]
}

run "application_bound" {
  command = plan
  variables {
    production_login = {
      domain_id        = "ocid1.domain.oc1..example"
      gateway_id       = "ocid1.apigateway.oc1.iad.example"
      corporate_idp_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    }
    application_login = {
      vault_id  = "ocid1.vault.oc1.iad.synthetic.application"
      client_id = "ocid1.vaultsecret.oc1.iad.client"
      mfa_id    = "ocid1.vaultsecret.oc1.iad.mfa"
    }
    database_provisioning_vault_ocid = "ocid1.vault.oc1.iad.synthetic.binding"
    database_workloads = {
      cluster_id        = "ocid1.cluster.oc1.iad.synthetic"
      key_id            = "ocid1.key.oc1.iad.synthetic"
      administrator_id  = "ocid1.vaultsecret.oc1.iad.synthetic"
      bootstrap_enabled = false
    }
  }
  override_data {
    override_during = plan
    target          = data.oci_kms_vault.database_provisioning[0]
    values          = { id = "ocid1.vault.oc1.iad.synthetic.binding", compartment_id = "ocid1.compartment.oc1..syntheticproduction", display_name = "otm-production-database-provisioning", state = "ACTIVE" }
  }

  override_data {
    override_during = plan
    target          = data.oci_vault_secret.database_administrator[0]
    values          = { id = "ocid1.vaultsecret.oc1.iad.synthetic", secret_name = "otm-production-database-admin", state = "ACTIVE", compartment_id = "ocid1.compartment.oc1..syntheticproduction", vault_id = "ocid1.vault.oc1.iad.synthetic.binding", key_id = "ocid1.key.oc1.iad.synthetic" }
  }
  override_data {
    override_during = plan
    target          = data.oci_containerengine_cluster.database_target[0]
    values          = { id = "ocid1.cluster.oc1.iad.synthetic", name = "otm-production", state = "ACTIVE", compartment_id = "ocid1.compartment.oc1..syntheticproduction" }
  }
  override_resource {
    override_during = plan
    target          = oci_vault_secret.database_login["api"]
    values          = { id = "ocid1.vaultsecret.oc1.iad.api" }
  }
  override_resource {
    override_during = plan
    target          = oci_vault_secret.database_login["worker"]
    values          = { id = "ocid1.vaultsecret.oc1.iad.worker" }
  }
  override_resource {
    override_during = plan
    target          = oci_vault_secret.database_login["migration"]
    values          = { id = "ocid1.vaultsecret.oc1.iad.migration" }
  }

  override_module {
    target          = module.production_login
    override_during = plan
    outputs         = { users_group_ocid = "ocid1.group.oc1..syntheticproduction" }
  }
  override_data {
    target          = data.oci_apigateway_gateway.login[0]
    override_during = plan
    values          = { compartment_id = "ocid1.compartment.oc1..syntheticproduction", state = "ACTIVE", display_name = "otm-production", endpoint_type = "PUBLIC", hostname = "example.apigateway.us-ashburn-1.oci.customer-oci.com" }
  }
  override_data {
    target          = data.oci_identity_domain.login[0]
    override_during = plan
    values          = { compartment_id = "ocid1.tenancy.oc1..syntheticproduction", state = "ACTIVE", display_name = "Default", url = "https://idcs-example.identity.oraclecloud.com:443" }
  }
  override_data {
    target          = data.oci_identity_domains_identity_provider.login[0]
    override_during = plan
    values          = { enabled = true, id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" }
  }
  override_data {
    target          = data.oci_kms_vault.login[0]
    override_during = plan
    values          = { id = "ocid1.vault.oc1.iad.synthetic.application", compartment_id = "ocid1.compartment.oc1..syntheticproduction", display_name = "otm-production-application-secrets", state = "ACTIVE" }
  }
  override_data {
    target          = data.oci_vault_secret.login["client"]
    override_during = plan
    values          = { id = "ocid1.vaultsecret.oc1.iad.client", vault_id = "ocid1.vault.oc1.iad.synthetic.application", compartment_id = "ocid1.compartment.oc1..syntheticproduction", secret_name = "otm-production-sso-client", state = "ACTIVE" }
  }
  override_data {
    target          = data.oci_vault_secret.login["mfa"]
    override_during = plan
    values          = { id = "ocid1.vaultsecret.oc1.iad.mfa", vault_id = "ocid1.vault.oc1.iad.synthetic.application", compartment_id = "ocid1.compartment.oc1..syntheticproduction", secret_name = "otm-production-recovery-mfa", state = "ACTIVE" }
  }
}

run "reject_wrong_login_custody" {
  command = plan
  variables {
    production_login = {
      domain_id        = "ocid1.domain.oc1..example"
      gateway_id       = "ocid1.apigateway.oc1.iad.example"
      corporate_idp_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    }
    application_login = {
      vault_id  = "ocid1.vault.oc1.iad.synthetic.application"
      client_id = "ocid1.vaultsecret.oc1.iad.client"
      mfa_id    = "ocid1.vaultsecret.oc1.iad.mfa"
    }
    database_provisioning_vault_ocid = "ocid1.vault.oc1.iad.synthetic.binding"
    database_workloads = {
      cluster_id        = "ocid1.cluster.oc1.iad.synthetic"
      key_id            = "ocid1.key.oc1.iad.synthetic"
      administrator_id  = "ocid1.vaultsecret.oc1.iad.synthetic"
      bootstrap_enabled = false
    }
  }
  override_data {
    override_during = plan
    target          = data.oci_kms_vault.database_provisioning[0]
    values          = { id = "ocid1.vault.oc1.iad.synthetic.binding", compartment_id = "ocid1.compartment.oc1..syntheticproduction", display_name = "otm-production-database-provisioning", state = "ACTIVE" }
  }

  override_data {
    override_during = plan
    target          = data.oci_vault_secret.database_administrator[0]
    values          = { id = "ocid1.vaultsecret.oc1.iad.synthetic", secret_name = "otm-production-database-admin", state = "ACTIVE", compartment_id = "ocid1.compartment.oc1..syntheticproduction", vault_id = "ocid1.vault.oc1.iad.synthetic.binding", key_id = "ocid1.key.oc1.iad.synthetic" }
  }
  override_data {
    override_during = plan
    target          = data.oci_containerengine_cluster.database_target[0]
    values          = { id = "ocid1.cluster.oc1.iad.synthetic", name = "otm-production", state = "ACTIVE", compartment_id = "ocid1.compartment.oc1..syntheticproduction" }
  }
  override_resource {
    override_during = plan
    target          = oci_vault_secret.database_login["api"]
    values          = { id = "ocid1.vaultsecret.oc1.iad.api" }
  }
  override_resource {
    override_during = plan
    target          = oci_vault_secret.database_login["worker"]
    values          = { id = "ocid1.vaultsecret.oc1.iad.worker" }
  }
  override_resource {
    override_during = plan
    target          = oci_vault_secret.database_login["migration"]
    values          = { id = "ocid1.vaultsecret.oc1.iad.migration" }
  }

  override_module {
    target          = module.production_login
    override_during = plan
    outputs         = { users_group_ocid = "ocid1.group.oc1..syntheticproduction" }
  }
  override_data {
    target          = data.oci_apigateway_gateway.login[0]
    override_during = plan
    values          = { compartment_id = "ocid1.compartment.oc1..syntheticproduction", state = "ACTIVE", display_name = "otm-production", endpoint_type = "PUBLIC", hostname = "example.apigateway.us-ashburn-1.oci.customer-oci.com" }
  }
  override_data {
    target          = data.oci_identity_domain.login[0]
    override_during = plan
    values          = { compartment_id = "ocid1.tenancy.oc1..syntheticproduction", state = "ACTIVE", display_name = "Default", url = "https://idcs-example.identity.oraclecloud.com:443" }
  }
  override_data {
    target          = data.oci_identity_domains_identity_provider.login[0]
    override_during = plan
    values          = { enabled = true, id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" }
  }
  override_data {
    target          = data.oci_kms_vault.login[0]
    override_during = plan
    values          = { id = "ocid1.vault.oc1.iad.synthetic.application", compartment_id = "ocid1.compartment.oc1..syntheticproduction", display_name = "otm-production-application-secrets", state = "ACTIVE" }
  }
  override_data {
    target          = data.oci_vault_secret.login["client"]
    override_during = plan
    values          = { id = "ocid1.vaultsecret.oc1.iad.client", vault_id = "ocid1.vault.oc1.iad.synthetic.other", compartment_id = "ocid1.compartment.oc1..syntheticproduction", secret_name = "otm-production-foreign", state = "ACTIVE" }
  }
  override_data {
    target          = data.oci_vault_secret.login["mfa"]
    override_during = plan
    values          = { id = "ocid1.vaultsecret.oc1.iad.mfa", vault_id = "ocid1.vault.oc1.iad.synthetic.application", compartment_id = "ocid1.compartment.oc1..syntheticproduction", secret_name = "otm-production-recovery-mfa", state = "ACTIVE" }
  }
  expect_failures = [data.oci_vault_secret.login]
}

run "reject_privileged_bootstrap" {
  command = plan
  variables {
    production_login = {
      domain_id        = "ocid1.domain.oc1..example"
      gateway_id       = "ocid1.apigateway.oc1.iad.example"
      corporate_idp_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    }
    application_login = {
      vault_id  = "ocid1.vault.oc1.iad.synthetic.application"
      client_id = "ocid1.vaultsecret.oc1.iad.client"
      mfa_id    = "ocid1.vaultsecret.oc1.iad.mfa"
    }
    database_provisioning_vault_ocid = "ocid1.vault.oc1.iad.synthetic.binding"
    database_workloads = {
      cluster_id        = "ocid1.cluster.oc1.iad.synthetic"
      key_id            = "ocid1.key.oc1.iad.synthetic"
      administrator_id  = "ocid1.vaultsecret.oc1.iad.synthetic"
      bootstrap_enabled = true
    }
  }
  override_data {
    override_during = plan
    target          = data.oci_kms_vault.database_provisioning[0]
    values          = { id = "ocid1.vault.oc1.iad.synthetic.binding", compartment_id = "ocid1.compartment.oc1..syntheticproduction", display_name = "otm-production-database-provisioning", state = "ACTIVE" }
  }

  override_data {
    override_during = plan
    target          = data.oci_vault_secret.database_administrator[0]
    values          = { id = "ocid1.vaultsecret.oc1.iad.synthetic", secret_name = "otm-production-database-admin", state = "ACTIVE", compartment_id = "ocid1.compartment.oc1..syntheticproduction", vault_id = "ocid1.vault.oc1.iad.synthetic.binding", key_id = "ocid1.key.oc1.iad.synthetic" }
  }
  override_data {
    override_during = plan
    target          = data.oci_containerengine_cluster.database_target[0]
    values          = { id = "ocid1.cluster.oc1.iad.synthetic", name = "otm-production", state = "ACTIVE", compartment_id = "ocid1.compartment.oc1..syntheticproduction" }
  }
  override_resource {
    override_during = plan
    target          = oci_vault_secret.database_login["api"]
    values          = { id = "ocid1.vaultsecret.oc1.iad.api" }
  }
  override_resource {
    override_during = plan
    target          = oci_vault_secret.database_login["worker"]
    values          = { id = "ocid1.vaultsecret.oc1.iad.worker" }
  }
  override_resource {
    override_during = plan
    target          = oci_vault_secret.database_login["migration"]
    values          = { id = "ocid1.vaultsecret.oc1.iad.migration" }
  }

  override_module {
    target          = module.production_login
    override_during = plan
    outputs         = { users_group_ocid = "ocid1.group.oc1..syntheticproduction" }
  }
  override_data {
    target          = data.oci_apigateway_gateway.login[0]
    override_during = plan
    values          = { compartment_id = "ocid1.compartment.oc1..syntheticproduction", state = "ACTIVE", display_name = "otm-production", endpoint_type = "PUBLIC", hostname = "example.apigateway.us-ashburn-1.oci.customer-oci.com" }
  }
  override_data {
    target          = data.oci_identity_domain.login[0]
    override_during = plan
    values          = { compartment_id = "ocid1.tenancy.oc1..syntheticproduction", state = "ACTIVE", display_name = "Default", url = "https://idcs-example.identity.oraclecloud.com:443" }
  }
  override_data {
    target          = data.oci_identity_domains_identity_provider.login[0]
    override_during = plan
    values          = { enabled = true, id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" }
  }
  override_data {
    target          = data.oci_kms_vault.login[0]
    override_during = plan
    values          = { id = "ocid1.vault.oc1.iad.synthetic.application", compartment_id = "ocid1.compartment.oc1..syntheticproduction", display_name = "otm-production-application-secrets", state = "ACTIVE" }
  }
  override_data {
    target          = data.oci_vault_secret.login["client"]
    override_during = plan
    values          = { id = "ocid1.vaultsecret.oc1.iad.client", vault_id = "ocid1.vault.oc1.iad.synthetic.application", compartment_id = "ocid1.compartment.oc1..syntheticproduction", secret_name = "otm-production-sso-client", state = "ACTIVE" }
  }
  override_data {
    target          = data.oci_vault_secret.login["mfa"]
    override_during = plan
    values          = { id = "ocid1.vaultsecret.oc1.iad.mfa", vault_id = "ocid1.vault.oc1.iad.synthetic.application", compartment_id = "ocid1.compartment.oc1..syntheticproduction", secret_name = "otm-production-recovery-mfa", state = "ACTIVE" }
  }
  expect_failures = [var.application_login]
}
