# Enable only after explicit approval of the workflow's ability to set policy statements.
variable "allow_runtime_policy_writes" {
  description = "Authorize the hosted workflow to create and update its database-provisioning reader policy in the exact hosting compartment."
  type        = bool
  default     = false
  nullable    = false
}
