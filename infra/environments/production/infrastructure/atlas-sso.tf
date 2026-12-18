# Hosted sign-in is operator-owned after Gateway provisioning. Do not import an
# existing registration into both roots. Retain any previous binding for explicit handoff.
removed {
  from = module.atlas_sso
  lifecycle { destroy = false }
}
