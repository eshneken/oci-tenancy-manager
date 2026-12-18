# Enable only after checking the upstream provider in Default and the deployed gateway.
# Do not reuse a staging registration. No user or secret is an input.
variable "production_login" {
  type = object({
    # Root Default domain OCID in this environment’s tenancy.
    domain_id = string
    # Enabled upstream provider SCIM ID, exactly 32 lowercase hexadecimal digits.
    corporate_idp_id = string
    # Ashburn public gateway OCID whose verified hostname supplies the callback.
    gateway_id = string
  })
  default = null
  validation {
    condition = var.production_login == null ? true : (
      can(regex("^[a-f0-9]{32}$", var.production_login.corporate_idp_id)) &&
      can(regex("^ocid1[.]apigateway[.]oc1[.]iad[.][a-z0-9]+$", var.production_login.gateway_id)) &&
      can(regex("^ocid1[.]domain[.]oc1[.][.][a-z0-9]+$", var.production_login.domain_id))
    )
    error_message = "Use the verified Default domain, upstream provider and Ashburn gateway IDs."
  }
}

data "oci_apigateway_gateway" "login" {
  count      = var.production_login == null ? 0 : 1
  gateway_id = var.production_login.gateway_id
  lifecycle {
    postcondition {
      condition = (
        self.compartment_id == oci_identity_compartment.hosting.id &&
        self.display_name == "otm-production" && self.endpoint_type == "PUBLIC" && self.state == "ACTIVE" &&
        can(regex("^[a-z0-9-]+[.]apigateway[.]us-ashburn-1[.]oci[.]customer-oci[.]com$", self.hostname))
      )
      error_message = "The callback requires the active production gateway."
    }
  }
}

data "oci_identity_domain" "login" {
  count     = var.production_login == null ? 0 : 1
  domain_id = var.production_login.domain_id
  lifecycle {
    postcondition {
      condition = (
        self.compartment_id == var.target.tenancy_ocid && self.display_name == "Default" &&
        self.state == "ACTIVE" && can(regex("^https://idcs-[a-z0-9]+[.]identity[.]oraclecloud[.]com(:443)?/?$", self.url))
      )
      error_message = "The login application requires the active Default domain at the production tenancy root."
    }
  }
}

data "oci_identity_domains_identity_provider" "login" {
  count                = var.production_login == null ? 0 : 1
  idcs_endpoint        = trimsuffix(trimsuffix(data.oci_identity_domain.login[0].url, "/"), ":443")
  identity_provider_id = var.production_login.corporate_idp_id
  attributes           = "id,enabled"
  lifecycle {
    postcondition {
      condition     = self.enabled && self.id == var.production_login.corporate_idp_id
      error_message = "The approved corporate provider must be enabled in Default."
    }
  }
}

module "production_login" {
  depends_on          = [data.oci_apigateway_gateway.login, data.oci_identity_domains_identity_provider.login]
  count               = var.production_login == null ? 0 : 1
  source              = "../../../modules/atlas-sso"
  environment         = "production"
  tenancy_ocid        = var.target.tenancy_ocid
  identity_domain_url = trimsuffix(trimsuffix(data.oci_identity_domain.login[0].url, "/"), ":443")
  corporate_idp_id    = var.production_login.corporate_idp_id
  callback_url        = "https://${data.oci_apigateway_gateway.login[0].hostname}/api/auth/sso/callback"
}
