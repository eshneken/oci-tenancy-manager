import {expect, test} from "@playwright/test";

const tenancyId = "11111111-1111-4111-8111-111111111111";
const operationId = "22222222-2222-4222-8222-222222222222";
const checkedAt = "2026-12-08T12:00:00Z";
const previewHash = "a".repeat(64);
const domainOcid = `ocid1.domain.oc1..${"a".repeat(65)}`;
const userOcid = `ocid1.user.oc1..${"b".repeat(65)}`;

for (const width of [390, 1280, 1920]) {
  test(`OCI recovery replacement requires scoped consent at ${width}px`, async ({page}) => {
    test.setTimeout(20_000);
    await page.setViewportSize({width, height: 844});
    const submissions: Record<string, unknown>[] = [];
    const errors: string[] = [];
    page.on("pageerror", error => errors.push(error.message));
    const child = `/api/tenancies/${tenancyId}`;
    await page.route("**/api/**", async route => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      let json: unknown = {items: [], total: 0, page: 1, pages: 1, page_size: 25};
      if (["/api/session", "/api/session/activity"].includes(path)) {
        json = {display_name: "Synthetic admin", workspace_id: "fixture", expires_at: "2099-01-01T00:00:00Z"};
      } else if (path === "/api/branding") {
        json = {display_name: "Synthetic Atlas", logo_url: null, icon_url: null};
      } else if (path === child) {
        json = {tenancy: {id: tenancyId, name: "Synthetic child", provider_mode: "oci", origin: "create",
          tenancy_ocid: "ocid1.tenancy.oc1..syntheticchild", status: "active", home_region: "us-ashburn-1",
          kind: "individual", created_at: checkedAt, verified_at: checkedAt, member_count: 0, cleanup_count: 0},
          memberships: [], people: []};
      } else if (path === `${child}/required-users`) {
        json = {tenancy_id: tenancyId, tenancy_status: "active", provider_mode: "oci",
          signing_rotation_available: true,
          check_available: submissions.length === 0, check_unavailable_reason: submissions.length ? "tenancy_busy" : null,
          users: ["automation", "recovery"].map(purpose => ({purpose, identity_state: "recorded", identity: {
            user_name: `otm-${purpose}`, domain_ocid: domainOcid, user_ocid: userOcid,
            scim_resource_id: "f".repeat(32), recorded_at: checkedAt, source_operation_id: operationId,
          }, presence: {
            state: purpose === "recovery" ? "missing" : "present", checked_at: checkedAt,
            operation_id: operationId, stale: false,
          }}))};
      } else if (path === `${child}/administrator-access`) {
        json = {tenancy_id: tenancyId, tenancy_name: "Synthetic child", provider_mode: "oci",
          state: "exposed", available: true, rotation_due_at: new Date(Date.now() + 3_600_000).toISOString()};
      } else if (path === `${child}/recovery-network-preview`) {
        json = {tenancy_id: tenancyId, tenancy_name: "Synthetic child", preview_hash: previewHash,
          desired_fingerprint: "b".repeat(64), observed_fingerprint: "c".repeat(64),
          current_network_count: null, desired_network_count: 1, full_replacement: true,
          expires_at: "2099-01-01T00:00:00Z", provider_mode: "oci"};
      } else if (path === `${child}/recovery-network-repair`) {
        submissions.push(request.postDataJSON());
        json = {operation_id: operationId, state: "queued", provider_mode: "oci", accepted_at: checkedAt};
      } else if (path === `/api/operations/${operationId}`) {
        json = {operation: {id: operationId, state: "queued", kind: "recovery_network_repair", provider_mode: "oci"},
          steps: [], events: [], events_limited: false};
      } else if (path.startsWith(`${child}/`) || path.startsWith("/api/configuration/")) {
        await route.fulfill({status:404, json:{code:"FIXTURE_NOT_CONFIGURED"}});
        return;
      }
      await route.fulfill({json});
    });
    await page.goto(`/tenancies/${tenancyId}`);
    const launch = page.getByRole("button", {name: "Repair recovery access", exact: true});
    await expect(launch).toHaveCount(1).catch(error => {
      throw new Error(`${error}\nBrowser errors: ${errors.join(", ")}`);
    });
    const access = page.getByRole("region", {name: "Administrator access"});
    await expect(access.getByText("Access window open")).toBeVisible();
    await expect(access.getByText("Password rotation due", {exact: false})).toBeVisible();
    const accessLayout = await access.evaluate(card => {
      const rect = card.getBoundingClientRect();
      const heading = card.querySelector(".recovery-user-heading")!.getBoundingClientRect();
      const badge = card.querySelector(".recovery-access-summary .badge")!.getBoundingClientRect();
      const due = card.querySelector(".recovery-access-summary p")!.getBoundingClientRect();
      const style = getComputedStyle(card);
      return {headingGap: badge.top - heading.bottom, dateGap: due.top - badge.bottom,
        leftOffsets: [heading.left, badge.left, due.left],
        bottomInset: rect.bottom - due.bottom - parseFloat(style.borderBottomWidth),
        paddingBottom: parseFloat(style.paddingBottom)};
    });
    expect(accessLayout.headingGap).toBeGreaterThan(0);
    expect(accessLayout.dateGap).toBeCloseTo(accessLayout.headingGap);
    expect(accessLayout.leftOffsets).toEqual(Array(3).fill(accessLayout.leftOffsets[0]));
    expect(accessLayout.bottomInset).toBeCloseTo(accessLayout.paddingBottom);
    await access.getByRole("button", {name: "Request password"}).click();
    const accessDialog = page.getByRole("dialog", {name: "Administrator access"});
    const instructions = accessDialog.locator("details.operator-instructions");
    await instructions.getByText("Access and cleanup instructions").click();
    const inset = await instructions.evaluate(element => {
      const frame = element.getBoundingClientRect();
      const text = element.querySelector("p")!.getBoundingClientRect();
      return {left: text.left - frame.left, right: frame.right - text.right};
    });
    expect(inset.left).toBeGreaterThan(1);
    expect(inset.left).toBeCloseTo(inset.right);
    await accessDialog.getByRole("button", {name: "Close", exact: true}).click();
    // Long identifiers remain readable in both cards, wrapping only when space requires it.
    const details = page.getByText("Identity details", {exact: true});
    await expect(details).toHaveCount(2);
    for (const summary of await details.all()) await summary.click();
    const ocids = page.locator(".required-user-details dd.technical-id").filter({hasText: /^ocid1\./});
    await expect(ocids).toHaveCount(4);
    for (const identifier of await ocids.all()) {
      await expect(identifier).toBeVisible();
      const layout = await identifier.evaluate(element => {
        const range = document.createRange();
        range.selectNodeContents(element);
        return {lines: range.getClientRects().length, fits: element.scrollWidth <= element.clientWidth + 1};
      });
      expect(layout.fits).toBe(true);
      if (width === 1920) expect(layout.lines).toBe(1);
      if (width === 390) expect(layout.lines).toBeGreaterThan(1);
    }
    await launch.click();
    const dialog = page.getByRole("dialog", {name: "Repair recovery access"});
    const confirmation = dialog.getByRole("button", {name: "Confirm recovery repair"});
    await expect(dialog.getByText(/current recovery password/)).toBeVisible();
    await expect(dialog.getByText(/Recovery sign-in will be briefly interrupted/)).toBeVisible();
    expect(await dialog.evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
    await expect(confirmation).toBeDisabled();
    await dialog.getByRole("checkbox").check();
    await confirmation.click();
    await expect(page.getByText(/Recovery repair queued or running/)).toBeVisible();
    const status = page.getByRole("status").filter({hasText: "Recovery repair queued or running"});
    const spacing = await status.evaluate(element => {
      const style = getComputedStyle(element);
      return {before: parseFloat(style.marginBlockStart), after: parseFloat(style.marginBlockEnd)};
    });
    expect(spacing.before).toBeGreaterThan(0);
    expect(spacing.before).toBe(spacing.after);
    const unavailable = page.locator("#required-users-unavailable");
    await expect(unavailable).toContainText("A tenancy operation is in progress");
    const unavailableSpacing = await unavailable.evaluate(element => {
      const style = getComputedStyle(element);
      const paragraph = getComputedStyle(element.querySelector("p")!);
      return {
        before: parseFloat(style.marginBlockStart), after: parseFloat(style.marginBlockEnd),
        top: parseFloat(style.paddingBlockStart) + parseFloat(paragraph.marginBlockStart),
        bottom: parseFloat(style.paddingBlockEnd) + parseFloat(paragraph.marginBlockEnd),
      };
    });
    const {top, bottom, ...margins} = unavailableSpacing;
    expect(margins).toEqual(spacing);
    expect(top).toBe(bottom);
    expect(submissions).toEqual([expect.objectContaining({preview_hash:previewHash,
      acknowledged: true, acknowledge_replacement: true})]);
  });
}
