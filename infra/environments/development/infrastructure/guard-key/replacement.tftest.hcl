# Exercise lifecycle replacement rejection with mocked OCI only.
mock_provider "oci" {
  override_during = apply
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
  mock_resource "oci_kms_vault" {
    defaults = { management_endpoint = "https://management.example.test" }
  }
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
run "seed_mock_key" { command = apply }
run "reject_key_replacement" {
  command = plan
  plan_options { replace = [oci_kms_key.application_software] }
}
