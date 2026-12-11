import { expect, test } from "@playwright/test";

const id = "11111111-1111-4111-8111-111111111111";
const time = "2026-12-07T12:00:00Z";
const baseTenancy = {
  id, name: "Synthetic managed child", tenancy_ocid: "ocid1.tenancy.oc1..syntheticchild",
  parent_tenancy_ocid: "ocid1.tenancy.oc1..syntheticparent", home_region: "us-phoenix-1",
  kind: "individual", status: "active", provider_mode: "oci",
  owner_name: "Synthetic owner", member_count: 1, cleanup_count: 0,
  created_at: time, verified_at: time,
};

for (const origin of ["create", "import"] as const) {
  test(`OCI termination confirms all-user consent for ${origin} in the responsive modal`, async ({ page }) => {
    const tenancy = { ...baseTenancy, origin };
    const submissions: Record<string, unknown>[] = [];
    await page.route("**/api/**", async route => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      let json: unknown = { items: [], total: 0, page: 1, pages: 1, page_size: 25 };
      if (["/api/session", "/api/session/activity"].includes(path)) {
        json = { display_name: "Synthetic admin", workspace_id: "fixture", expires_at: "2099-01-01T00:00:00Z" };
      } else if (path === "/api/branding") {
        json = { display_name: "Synthetic Atlas", logo_url: null, icon_url: null };
      } else if (path === `/api/tenancies/${id}`) {
        json = { tenancy, memberships: [], people: [], compartment_parents: [] };
      } else if (path === `/api/tenancies/${id}/required-users`) {
        json = { tenancy_id: id, tenancy_status: "active", provider_mode: "oci", users: [] };
      } else if (path === `/api/tenancies/${id}/deletion-preview`) {
        json = {
          tenancy, context: {
            applied_version_id: id, proposed_version_id: id, configuration_id: id, registry_revision: 1,
          }, people: [{
            person_id: id, name: "Synthetic owner", email: "owner@example.test", role: "owner",
            is_manager: false, other_tenancy_count: 0, leaves_directory: false,
          }], shared_warning: false, manager_warning: false,
        };
      } else if (path === "/api/tenancy-deletions") {
        submissions.push(request.postDataJSON());
        json = { operation_id: id, state: "queued", provider_mode: "oci", accepted_at: time };
      } else if (path.startsWith("/api/configuration/")) {
        await route.fulfill({ status: 404, json: { code: "FIXTURE_NOT_CONFIGURED" } });
        return;
      }
      await route.fulfill({ json });
    });

    await page.goto(`/tenancies/${id}`);
    await page.getByRole("button", { name: "Delete tenancy", exact: true }).click();
    const modal = page.getByRole("dialog", { name: "Delete tenancy" });
    const submit = modal.getByRole("button", { name: "Initiate termination" });
    await expect(submit).toBeDisabled();
    for (const width of [1280, 390, 320]) {
      await page.setViewportSize({ width, height: 850 });
      await expect(modal.getByText(/including unregistered users/)).toContainText(
        "The automation and recovery accounts are retained.",
      );
      const fits = await modal.evaluate(node => node.scrollWidth <= node.clientWidth);
      expect(fits).toBe(true);
      await expect(submit).toBeDisabled();
    }
    expect(submissions).toHaveLength(0);
    await modal.getByRole("checkbox").check();
    await submit.click();
    await expect(modal.getByText("Termination requested", { exact: true })).toBeVisible();
    expect(submissions).toHaveLength(1);
    expect(submissions[0]).toMatchObject({ tenancy_id: id, confirm_deletion: true, confirm_oci_user_purge: true });
  });
}
