# Alchemy Forge branding assets

[Instance branding settings](reference/application-settings.md#instance-branding) keep the Forge
instance identity separate from OTM package names, tables, CLI commands and OCI resource identifiers.
Existing Terraform addresses, protected deployment inputs and local API profile names are
retained for compatibility.

| App asset | Source and purpose |
| --- | --- |
| [Forge hammer](../frontend/public/branding-assets/forge-hammer.png) | User-supplied 256 × 256 PNG; configured as both `logo_url` and `icon_url`. Public logo/favicon artwork. |
| [Forge sidebar artwork](../frontend/public/branding-assets/forge-sidebar.png) | Packaged artwork used only within the Forge sidebar lockup. It is separate from the generic instance-branding settings. |

The sidebar artwork is scoped to the Forge lockup; it must not change other instances' presentation.
The configured display name supplies accessible identity and text fallback. Public image settings
continue to accept reviewed same-origin raster paths only. No private org data, contacts, credentials
or original private capture files belong in the asset directory.

The [application screenshots](screenshots/README.md) show the Forge branding in the simulator
using a disposable database and synthetic data. Deployments configured with the earlier logo and
favicon can still load those assets at their original paths.
