# Preserve historical input compatibility while keeping staging policy writes in operator bootstrap.
variable "allow_runtime_policy_writes" {
  description = "Must remain false because staging bootstrap owns the database provisioning reader policy."
  type        = bool
  default     = false
  nullable    = false
  validation {
    condition     = !var.allow_runtime_policy_writes
    error_message = "Staging reader policy writes belong to the operator bootstrap."
  }
}
