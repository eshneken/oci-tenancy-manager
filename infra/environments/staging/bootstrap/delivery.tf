# The operator verifies the exact environment, domain and GitHub identifiers before enabling this module.
variable "github_delivery" {
  description = "Immutable GitHub identity, exact OCI domain and rollout settings for staging workload federation."
  type = object({
    # Exact staging exchange domain at the shared tenancy root.
    identity_domain_ocid = string
    # Approved owner/repository path used in exact workflow claim checks.
    repository = string
    # Immutable repository ID from GitHub.
    repository_id = string
    # Immutable repository owner ID from GitHub.
    repository_owner_id = string
    # Enable fresh client creation only after verifying credential-free provider write responses.
    exchange_write_response_qualified = optional(bool, false)
    # Existing App SCIM GUID verified through a metadata-only read; never import App state.
    existing_exchange_app_id = optional(string)
    # Existing issuer trust SCIM GUID to adopt without replacing it.
    existing_trust_id = optional(string)
    # Enable only the exact reviewed staging issuer trust.
    trust_active = optional(bool, false)
  })
  nullable = false
  validation {
    condition = var.github_delivery.existing_exchange_app_id == null ? (
      var.github_delivery.exchange_write_response_qualified && var.github_delivery.existing_trust_id == null
      ) : (
      var.github_delivery.trust_active &&
      can(regex("^[0-9a-f]{32}$", var.github_delivery.existing_exchange_app_id)) &&
      can(regex("^[0-9a-f]{32}$", var.github_delivery.existing_trust_id))
    )
    error_message = "Choose a qualified fresh client or supply the exact active App and trust GUIDs for adoption."
  }
}

module "delivery" {
  source                            = "../../../modules/oci-delivery-foundation"
  allow_runtime_policy_writes       = var.allow_runtime_policy_writes
  environment                       = "staging"
  tenancy_ocid                      = var.target.tenancy_ocid
  identity_domain_ocid              = var.github_delivery.identity_domain_ocid
  trust_active                      = var.github_delivery.trust_active
  exchange_write_response_qualified = var.github_delivery.exchange_write_response_qualified

  # This bootstrap does not manage the domain Settings singleton.
  owns_domain_settings = false
  existing_exchange = var.github_delivery.existing_exchange_app_id == null ? null : {
    id   = var.github_delivery.existing_exchange_app_id
    name = data.external.exchange_metadata[0].result.name
  }
  github = {
    repository          = var.github_delivery.repository
    repository_id       = var.github_delivery.repository_id
    repository_owner_id = var.github_delivery.repository_owner_id
  }
  database_provisioning_vault_ocid = try(data.oci_kms_vault.database_provisioning[0].id, null)
  storage_policy = {
    compartment_ocid = oci_identity_compartment.hosting.id
    bucket_name      = nonsensitive(module.state.state_backend.bucket)
    state_key        = nonsensitive(module.state.state_backend.key)
  }
}

output "github_exchange_client_id" {
  description = "Staging GitHub exchange client ID for the protected environment."
  sensitive   = true
  value       = module.delivery.exchange_client_name
}

output "identity_domain_url" {
  description = "Verified staging identity-domain origin for the protected GitHub environment."
  sensitive   = true
  value       = module.delivery.identity_domain_url
}

output "github_exchange_app_id" {
  description = "Exact GitHub exchange App SCIM GUID for the separate operator credential handoff."
  sensitive   = true
  value       = module.delivery.exchange_app_id
}

# Adopt the existing issuer trust by immutable ID only after verifying the dedicated domain.
import {
  for_each = var.github_delivery.existing_trust_id == null ? {} : { staging = var.github_delivery.existing_trust_id }
  to       = module.delivery.oci_identity_domains_identity_propagation_trust.github[0]
  id       = "idcsEndpoint/${nonsensitive(module.delivery.identity_domain_url)}/identityPropagationTrusts/${each.value}"
}

# Keep the client secret and hash out of Terraform state by reading projected metadata only.
data "external" "exchange_metadata" {
  count = var.github_delivery.existing_exchange_app_id == null ? 0 : 1
  program = ["uv", "run", "--locked", "--project", "${path.module}/../../../modules/github-environment", "python", "-I",
  "${path.module}/../../../modules/github-environment/seal_inputs.py", "--exchange-metadata"]
  query = {
    environment = "staging"
    domain_url  = module.delivery.identity_domain_url
    app_id      = var.github_delivery.existing_exchange_app_id
    oci_profile = var.oci_profile
    oci_auth    = var.oci_auth
  }
}
