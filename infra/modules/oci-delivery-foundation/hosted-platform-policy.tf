# The operator must explicitly authorize a hosted policy writer in bootstrap.
variable "allow_runtime_policy_writes" {
  description = "Allow this hosted workflow to create and update only its named database-provisioning reader policy. OCI cannot enforce the contents of the submitted statements."
  type        = bool
  default     = false
  nullable    = false

  validation {
    condition = !var.allow_runtime_policy_writes || (
      contains(["staging", "production"], var.environment) && var.storage_policy != null
    )
    error_message = "Runtime policy writes require a hosted environment with an approved hosting compartment."
  }
}

# Enable direct bundle reads only after the operator binds the database provisioning Vault.
variable "database_provisioning_vault_ocid" {
  description = "Exact hosting database Vault OCID, or null to withhold the bundle grant."
  type        = string
  default     = null
  validation {
    condition     = var.database_provisioning_vault_ocid == null || can(regex("^ocid1[.]vault[.]", var.database_provisioning_vault_ocid))
    error_message = "The database provisioning binding must identify an OCI Vault."
  }
}

locals {
  # Authorize the protected environment workflow independently of its backend and domain grants.
  hosted_scope          = "in compartment otm-${var.environment} where all {${local.workflow_subject}"
  database_admin_secret = "target.secret.name = 'otm-${var.environment}-database-admin'"
  # OCI name-based location includes descendants. Pin the exact compartment for IAM operations.
  database_policy_scope = var.storage_policy == null ? null : "${local.hosted_scope}, target.compartment.id = '${var.storage_policy.compartment_ocid}', target.policy.name = 'otm-${var.environment}-database-provisioning-read'"

  # Hosted provisioning spans service APIs. Keep authority bound to the workflow and its compartment.
  # Staging qualifies the managed edge first. Production requires separate authorization.
  gateway_statements = var.environment == "staging" ? [
    "Allow ${local.workflow_grantee} to manage load-balancers ${local.hosted_scope}}",
    "Allow ${local.workflow_grantee} to manage api-gateways ${local.hosted_scope}}",
    "Allow ${local.workflow_grantee} to manage api-deployments ${local.hosted_scope}}",
    "Allow ${local.workflow_grantee} to read api-workrequests ${local.hosted_scope}}",
  ] : []
  hosted_provisioning_statements = [
    for family in ["virtual-network-family", "cluster-family", "instance-family", "bastion-family", "postgres-db-systems"] :
    "Allow ${local.workflow_grantee} to manage ${family} ${local.hosted_scope}}"
  ]
}

# Refresh the database-provisioning reader policy by default. Opting into writes lets the
# workflow set its statement bodies, including privileges within the compartment.
resource "oci_identity_policy" "workflow_platform" {
  count          = var.environment == "development" || var.storage_policy == null ? 0 : 1
  compartment_id = var.storage_policy.compartment_ocid
  name           = "otm-${var.environment}-github-platform"
  description    = "Provision environment infrastructure from the protected GitHub workflow"

  statements = concat(local.hosted_provisioning_statements, local.gateway_statements, [
    "Allow ${local.workflow_grantee} to inspect compartments ${local.hosted_scope}}",

    # PostgreSQL exposes individual resource types. Configuration discovery and work requests only need reads.
    "Allow ${local.workflow_grantee} to read postgres-configurations ${local.hosted_scope}}",
    "Allow ${local.workflow_grantee} to read postgres-work-requests ${local.hosted_scope}}",
    "Allow ${local.workflow_grantee} to read work-requests ${local.hosted_scope}}",

    "Allow ${local.workflow_grantee} to read vaults ${local.hosted_scope}, request.operation = 'GetVault'}",
    "Allow ${local.workflow_grantee} to manage vaults ${local.hosted_scope}, all {request.operation = 'CreateVault', request.permission = 'VAULT_CREATE'}}",
    "Allow ${local.workflow_grantee} to read keys ${local.hosted_scope}, request.operation = 'GetKey'}",
    "Allow ${local.workflow_grantee} to use vaults ${local.hosted_scope}, all {request.operation = 'CreateKey', request.permission = 'VAULT_CREATE_KEY'}}",
    "Allow ${local.workflow_grantee} to manage keys ${local.hosted_scope}, all {request.operation = 'CreateKey', request.permission = 'KEY_CREATE'}}",

    # CreateSecret requires encrypt and decrypt authorization on the key. Bind them to the
    # control-plane CreateSecret request so they cannot be used for standalone cryptography.
    "Allow ${local.workflow_grantee} to use vaults ${local.hosted_scope}, all {request.operation = 'CreateSecret', request.permission = 'VAULT_CREATE_SECRET'}}",
    "Allow ${local.workflow_grantee} to use keys ${local.hosted_scope}, request.operation = 'CreateSecret', any {request.permission = 'KEY_ENCRYPT', request.permission = 'KEY_DECRYPT'}}",
    "Allow ${local.workflow_grantee} to manage secrets ${local.hosted_scope}, ${local.database_admin_secret}, request.operation = 'CreateSecret', request.permission = 'SECRET_CREATE'}",
    "Allow ${local.workflow_grantee} to read secrets ${local.hosted_scope}, ${local.database_admin_secret}, request.operation = 'GetSecret'}",
    "Allow ${local.workflow_grantee} to inspect policies ${local.database_policy_scope}, request.operation = 'GetPolicy'}",
    ], var.database_provisioning_vault_ocid == null ? [] : [
    "Allow ${local.workflow_grantee} to read secret-bundles ${local.hosted_scope}, target.vault.id = '${var.database_provisioning_vault_ocid}', ${local.database_admin_secret}, request.operation = 'GetSecretBundle'}",
    ], var.allow_runtime_policy_writes ? [
    "Allow ${local.workflow_grantee} to manage policies ${local.database_policy_scope}, request.operation = 'CreatePolicy', request.permission = 'POLICY_CREATE'}",
    "Allow ${local.workflow_grantee} to manage policies ${local.database_policy_scope}, request.operation = 'UpdatePolicy', request.permission = 'POLICY_UPDATE'}",
  ] : [])

  lifecycle {
    prevent_destroy = true
  }
}
