# Cluster options use only the provider's region. The GitHub resource principal uses its
# hosting compartment for node-pool options and resource provisioning.
data "oci_containerengine_cluster_option" "supported" {
  cluster_option_id              = "all"
  should_list_all_patch_versions = true
  lifecycle {
    postcondition {
      condition     = contains(coalesce(self.kubernetes_versions, []), var.oke.kubernetes_version) && contains([for option in coalesce(self.cluster_pod_network_options, []) : option.cni_type], "OCI_VCN_IP_NATIVE")
      error_message = "The pinned Kubernetes patch and VCN-native CNI must be available in this region."
    }
  }
}

# An exact operator-verified staging pin uses Compute point reads in place of the regional pool catalog.
data "oci_containerengine_node_pool_option" "supported" {
  count                          = var.operator_qualified_node_image == null ? 1 : 0
  node_pool_option_id            = "all"
  compartment_id                 = var.compartment_ocid
  node_pool_k8s_version          = var.oke.kubernetes_version
  node_pool_os_arch              = "X86_64"
  should_list_all_patch_versions = true
  lifecycle {
    postcondition {
      condition     = contains(coalesce(self.shapes, []), "VM.Standard.E5.Flex") && length([for source in coalesce(self.sources, []) : source.image_id if source.source_type == "IMAGE"]) > 0
      error_message = "E5 and at least one image source must be available for the selected Kubernetes version and x86_64 architecture."
    }
  }
}

# A hosting-compartment read returns tenancy-specific AD names within the existing IAM grant.
data "oci_identity_availability_domains" "hosting" {
  compartment_id = var.compartment_ocid
  lifecycle {
    postcondition {
      condition     = alltrue([for name in var.oke.availability_domains : contains([for ad in self.availability_domains : ad.name], name)])
      error_message = "Every placement must name an availability domain in the selected hosting tenancy/region."
    }
  }
}

locals {
  name = "otm-${var.environment}"
  tags = { "otm-environment" = var.environment, "otm-component" = "oke" }
}

# Enhanced is mandatory for future workload identity. Only the control endpoint is public;
# source restrictions live in the exact attached API/deployment NSGs, with no default public rule.
resource "oci_containerengine_cluster" "app" {
  compartment_id     = var.compartment_ocid
  name               = local.name
  kubernetes_version = var.oke.kubernetes_version
  vcn_id             = var.network.vcn_id
  type               = "ENHANCED_CLUSTER"
  freeform_tags      = local.tags
  cluster_pod_network_options { cni_type = "OCI_VCN_IP_NATIVE" }
  endpoint_config {
    is_public_ip_enabled = true
    subnet_id            = var.network.subnets.api.id
    nsg_ids              = [var.network.nsg_ids.api, var.network.nsg_ids.deployment]
  }
  options {
    ip_families           = ["IPv4"]
    service_lb_subnet_ids = [var.network.subnets.flb.id]
    # Require both the dispatching workflow and the reusable protected qualification job.
    dynamic "open_id_connect_token_authentication_config" {
      for_each = var.staging_ingress_oidc[*]
      iterator = trust
      content {
        is_open_id_connect_auth_enabled = true
        # OKE combines legacy required_claims into one literal value. Keep one rule per claim.
        configuration_file = base64encode(yamlencode({
          apiVersion = "apiserver.config.k8s.io/v1"
          kind       = "AuthenticationConfiguration"
          jwt = [{
            issuer = {
              url       = "https://token.actions.githubusercontent.com"
              audiences = ["otm-staging-ingress"]
            }
            claimMappings = {
              username = { claim = "repository_id", prefix = "otm-staging-ingress:" }
            }
            claimValidationRules = [for key, value in {
              repository_id    = trust.value.repository_id
              environment      = "staging"
              ref              = "refs/heads/master"
              event_name       = "workflow_dispatch"
              workflow_ref     = "${trust.value.repository}/.github/workflows/infra-staging.yml@refs/heads/master"
              job_workflow_ref = "${trust.value.repository}/.github/workflows/qualify-staging.yml@refs/heads/master"
            } : { claim = key, requiredValue = value }]
          }]
        }))
      }
    }
    kubernetes_network_config { services_cidr = var.oke.services_cidr }
    add_ons {
      is_kubernetes_dashboard_enabled = false
      is_tiller_enabled               = false
    }
  }
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = length(local.selected_candidates) == 1 && length(local.eligible_images) == length(local.eligible_image_rows)
      error_message = "Image resolution requires exactly one newest compatible image, or the exact still-compatible staging selection."
    }
    precondition {
      condition = try(
        cidrhost("${split("/", var.oke.services_cidr)[0]}/${min(tonumber(split("/", var.oke.services_cidr)[1]), tonumber(split("/", var.network.vcn_cidr)[1]))}", 0) !=
        cidrhost("${split("/", var.network.vcn_cidr)[0]}/${min(tonumber(split("/", var.oke.services_cidr)[1]), tonumber(split("/", var.network.vcn_cidr)[1]))}", 0), false
      )
      error_message = "Kubernetes service and VCN address ranges must not overlap."
    }
  }
  # Reject unavailable pins/placements before creating the control plane, not after it exists.
  depends_on = [data.oci_containerengine_cluster_option.supported, data.oci_containerengine_node_pool_option.supported, data.oci_identity_availability_domains.hosting]
}

# No SSH key/arbitrary metadata inputs. The documented OKE metadata flag disables IMDSv1 at launch,
# rather than attempting an unsafe corrective update after a node has already been created.
resource "oci_containerengine_node_pool" "workers" {
  compartment_id     = var.compartment_ocid
  cluster_id         = oci_containerengine_cluster.app.id
  name               = "${local.name}-workers"
  kubernetes_version = var.oke.kubernetes_version
  node_shape         = "VM.Standard.E5.Flex"
  freeform_tags      = local.tags
  # Sensitive marks both script and derived base64 private in normal plans, not encrypted in state.
  node_metadata = merge({
    areLegacyImdsEndpointsDisabled = "true"
    }, var.worker_cloud_init == null ? {} : {
    user_data = base64encode(var.worker_cloud_init)
  })
  node_shape_config {
    ocpus         = var.oke.node_ocpus
    memory_in_gbs = var.oke.node_memory_gib
  }
  node_source_details {
    source_type             = "IMAGE"
    image_id                = try(local.selected_image.id, "")
    boot_volume_size_in_gbs = tostring(var.oke.boot_volume_gib)
  }
  node_config_details {
    size                                = var.oke.node_count
    nsg_ids                             = [var.network.nsg_ids.nodes]
    is_pv_encryption_in_transit_enabled = true
    node_pool_pod_network_option_details {
      cni_type          = "OCI_VCN_IP_NATIVE"
      max_pods_per_node = var.oke.max_pods_per_node
      pod_subnet_ids    = [var.network.subnets.pods.id]
      pod_nsg_ids       = [var.network.nsg_ids.pods]
    }
    dynamic "placement_configs" {
      for_each = toset(var.oke.availability_domains)
      content {
        availability_domain = placement_configs.value
        subnet_id           = var.network.subnets.nodes.id
        fault_domains       = ["FAULT-DOMAIN-1", "FAULT-DOMAIN-2", "FAULT-DOMAIN-3"]
      }
    }
  }
  node_pool_cycling_details {
    is_node_cycling_enabled = true
    cycle_modes             = ["INSTANCE_REPLACE"]
    maximum_surge           = "1"
    # OCI provider 9.15 sends cycling details only on a nested change. Express zero as
    # a percentage to request instance replacement on the A1 to E5 transition.
    maximum_unavailable = "0%"
  }
  node_eviction_node_pool_settings {
    eviction_grace_duration              = "PT30M"
    is_force_action_after_grace_duration = false
    is_force_delete_after_grace_duration = false
  }
  lifecycle {
    precondition {
      condition     = (var.oke.node_count + 1) * (var.oke.max_pods_per_node + 1) <= pow(2, 32 - tonumber(split("/", var.network.subnets.pods.cidr)[1])) - 3
      error_message = "The pod subnet must fit every node plus one surge node, including per-node reserved addressing."
    }
  }
}
