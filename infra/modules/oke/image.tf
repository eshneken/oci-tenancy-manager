# OKE supplies the version/architecture allowlist. Compute GetImage provides authoritative
# metadata for those exact IDs, including OKE images omitted by the generic Compute catalog.
data "oci_core_image" "node" {
  for_each = local.requested_image_ids
  image_id = each.key

  lifecycle {
    postcondition {
      condition     = self.id == each.key
      error_message = "Compute must return the exact OKE image ID."
    }
  }
}

# A compatible-shapes list lets us exclude an incompatible candidate without treating the
# absence of one shape as a failed lookup. Read only images in the requested OS family.
data "oci_core_image_shapes" "node" {
  for_each = local.available_os_images
  image_id = each.key
}

locals {
  oke_image_ids = toset([for source in coalesce(data.oci_containerengine_node_pool_option.supported.sources, []) : source.image_id if source.source_type == "IMAGE"])
  requested_image_ids = var.qualified_node_image == null ? local.oke_image_ids : setintersection(
    local.oke_image_ids, toset([var.qualified_node_image.image_ocid])
  )
  # The provider serializes Compute timestamps using Go time.Time.String().
  go_image_timestamp = "/^([0-9]{4}-[0-9]{2}-[0-9]{2}) ([0-9:.]+) ([+-][0-9]{2})([0-9]{2}) [A-Za-z0-9_+:-]+$/"
  available_os_images = {
    for id, image in data.oci_core_image.node : id => image
    if image.operating_system == "Oracle Linux" && image.operating_system_version == var.oke.node_os_major && image.state == "AVAILABLE"
  }
  eligible_image_rows = [
    for id, image in local.available_os_images : {
      id           = id
      time_created = replace(image.time_created, local.go_image_timestamp, "$${1}T$${2}$${3}:$${4}")
    }
    if contains([for entry in data.oci_core_image_shapes.node[id].image_shape_compatibilities : entry.shape if entry.image_id == id], "VM.Standard.A1.Flex")
  ]
  eligible_images = [
    for image in local.eligible_image_rows : image if can(timecmp(image.time_created, image.time_created))
  ]
  newest_images = [for image in local.eligible_images : image if alltrue([
    for other in local.eligible_images : timecmp(image.time_created, other.time_created) >= 0
  ])]
  selected_candidates = var.qualified_node_image == null ? local.newest_images : [
    for image in local.eligible_images : image if image.id == var.qualified_node_image.image_ocid
  ]
  selected_image = try(one(local.selected_candidates), null)
}
