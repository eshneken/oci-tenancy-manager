data "oci_identity_domain" "local_app_domain" {
  count     = var.local_app_iam == null ? 0 : 1
  domain_id = var.local_app_iam.domain_ocid

  lifecycle {
    postcondition {
      condition     = self.compartment_id == var.target.tenancy_ocid && self.display_name == "Default" && self.state == "ACTIVE"
      error_message = "Expected the active Default identity domain at the selected tenancy root."
    }
  }
}

# Own the service identity and signer group in the verified Default domain.
resource "oci_identity_user" "local_app" {
  count          = var.local_app_iam == null ? 0 : 1
  compartment_id = var.target.tenancy_ocid
  name           = "otm-development-localapp"
  description    = "Identity for development administrator enrollment"
  depends_on     = [data.oci_identity_domain.local_app_domain]

  lifecycle {
    prevent_destroy = true
    # The adopted account's description is unset. New accounts receive the description above.
    ignore_changes = [description]
  }
}

resource "oci_identity_group" "local_app_writer" {
  count          = var.local_app_iam == null ? 0 : 1
  compartment_id = var.target.tenancy_ocid
  name           = "otm-development-localapp"
  description    = "Group mapped to OTM permissions for local laptop development & testing"
  depends_on     = [data.oci_identity_domain.local_app_domain]

  lifecycle {
    prevent_destroy = true
  }
}

# The service identity gains only its dedicated writer group from this bootstrap.
resource "oci_identity_user_group_membership" "local_app" {
  count    = var.local_app_iam == null ? 0 : 1
  user_id  = oci_identity_user.local_app[0].id
  group_id = oci_identity_group.local_app_writer[0].id

  lifecycle {
    prevent_destroy = true
  }
}

# OCI stores the uploaded public key; the private key is never an input or resource.
resource "oci_identity_api_key" "local_app" {
  count     = var.local_app_iam == null ? 0 : 1
  user_id   = oci_identity_user.local_app[0].id
  key_value = "${trimspace(var.local_app_iam.signing_public_key_pem)}\n"

  lifecycle {
    prevent_destroy = true
  }
}

# The development infrastructure state adopts the same native root policy, keeping its OCI ID.
removed {
  from = oci_identity_policy.local_app
  lifecycle { destroy = false }
}
