import { expect, test } from "@playwright/test";

const childId = "11111111-1111-4111-8111-111111111111";
const memberId = "22222222-2222-4222-8222-222222222222";
const operationId = "33333333-3333-4333-8333-333333333333";
const root = "ocid1.tenancy.oc1..syntheticsharedchild";
const existing = "ocid1.compartment.oc1..syntheticworkloadscope";
const time = "2026-12-04T12:00:00Z";
const tenant = {
  id: childId, name: "Synthetic shared tenancy", tenancy_ocid: root,
  home_region: "us-ashburn-1", kind: "shared", status: "active",
  origin: "create", provider_mode: "oci", owner_name: "Synthetic owner",
  member_count: 1, cleanup_count: 0, created_at: time, verified_at: time,
};
const employee = {
  id: memberId, name: "Synthetic member", full_name: "Synthetic member",
  email: "member@example.test", directory_status: "included",
};

for (const mode of ["create", "existing"] as const) {
  test(`OCI Add member selects the exact ${mode} compartment at phone and desktop sizes`, async ({page}) => {
    test.setTimeout(20_000);
    const errors: string[] = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.setViewportSize(mode === "create" ? {width: 390, height: 844} : {width: 1280, height: 900});
    const submissions: Record<string, unknown>[] = [];
    const pickerRequests: string[] = [];
    let releasePreview!: () => void;
    const previewReady = new Promise<void>(resolve => { releasePreview = resolve; });
    await page.route("**/api/**", async route => {
      const request = route.request(), url = new URL(request.url());
      const items = {items: [], total: 0, page: 1, pages: 1, page_size: 25};
      let json: unknown = items;
      if (["/api/session", "/api/session/activity"].includes(url.pathname)) {
        json = {display_name: "Synthetic admin", workspace_id: "fixture", expires_at: "2099-01-01T00:00:00Z"};
      } else if (url.pathname === "/api/branding") {
        json = {display_name: "Synthetic Atlas", logo_url: null, icon_url: null};
      } else if (url.pathname === "/api/organization") {
        json = {...items, items: [employee], total: 1, applied_version_id: childId};
      } else if (url.pathname === `/api/tenancies/${childId}`) {
        const picker = url.searchParams.get("include_compartments") === "true";
        if (picker) pickerRequests.push(url.pathname);
        json = {
          tenancy: tenant, memberships: [], people: [], compartment_parents: picker ? [
            {ocid: root, name: "Tenancy root"}, {ocid: existing, name: "Existing workloads"},
          ] : [],
        };
      } else if (url.pathname === `/api/tenancies/${childId}/required-users`) {
        json = {tenancy_id:childId, tenancy_status:"active", provider_mode:"oci", users:[]};
      } else if (url.pathname.startsWith("/api/configuration/")) {
        await route.fulfill({status:404, json:{code:"FIXTURE_NOT_CONFIGURED"}});
        return;
      } else if (url.pathname === `/api/organization/people/${memberId}/workflow`) {
        await previewReady;
        json = {
          context: {applied_version_id: childId, proposed_version_id: childId,
            configuration_id: childId, registry_revision: 1},
          person: employee, actions: ["join_shared"], associations: [],
          provider_mode: "oci", source_present: true, directory_status: "included",
          shared_tenancies: [tenant], transfer_recipients: [], merge_partners: [],
        };
      } else if (url.pathname === "/api/organization/actions") {
        submissions.push(request.postDataJSON());
        json = {operation_id: operationId, state: "queued", provider_mode: "oci", accepted_at: time};
      } else if (url.pathname === `/api/operations/${operationId}`) {
        json = {operation: {id: operationId, kind: "organization_action", state: "queued",
          provider_mode: "oci", stage: "Waiting to add shared tenancy member",
          title: "Add to shared tenancy", accepted_at: time, updated_at: time},
          steps: [], events: [], events_limited: false};
      }
      await route.fulfill({json});
    });
    await page.goto(`/tenancies/${childId}`);
    await expect(page.locator("body")).toContainText("Synthetic shared tenancy", {timeout: 5000})
      .catch(error => { throw new Error(`${error}\nBrowser errors: ${errors.join("; ")}`); });
    await page.getByRole("button", {name: "Add member", exact: true}).click();
    await page.getByLabel("Find employee").fill("synthetic");
    await page.getByRole("combobox", {name:"Employee", exact:true}).selectOption(memberId);
    await page.getByRole("button", {name: "Continue", exact: true}).click();
    expect(pickerRequests).toHaveLength(0);
    releasePreview();
    if (mode === "create") {
      await page.getByRole("combobox",{name:/Existing parent compartment/}).selectOption(root);
      await page.getByLabel("Employee compartment name").fill("member-workloads");
    } else {
      await page.getByRole("combobox",{name:/Compartment assignment/}).selectOption("existing");
      const picker = page.getByRole("combobox", {name:"Existing compartment", exact:true});
      await expect(picker.locator(`option[value="${root}"]`)).toHaveCount(0);
      await picker.selectOption(existing);
    }
    const dialog = page.getByRole("dialog");
    await expect(dialog).toBeVisible();
    expect(await dialog.evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
    await page.getByRole("button", {name: "Add to shared tenancy", exact: true}).click();
    await expect(page.getByText("Operation accepted", {exact: true})).toBeVisible();
    expect(pickerRequests.length).toBeGreaterThan(0);
    expect(submissions).toEqual([expect.objectContaining({
      person_id: memberId, tenancy_id: childId, action: "join_shared",
      ...(mode === "create" ? {parent_compartment_ocid: root, compartment_name: "member-workloads"}
        : {existing_compartment_ocid: existing}),
    })]);
  });
}

for (const layout of ["phone", "desktop", "retained"] as const) {
  test(`OCI Remove member confirms the exact account and scope on ${layout}`, async ({ page }) => {
    await page.setViewportSize(layout !== "desktop" ? { width: 390, height: 844 } : { width: 1280, height: 900 });
    const membership = {
      id: operationId, person_id: memberId, tenancy_id: childId, tenancy_name: tenant.name,
      tenancy_kind: "shared", tenancy_status: "active", role: "member", status: "active",
      compartment_ocid: layout === "retained" ? null : existing,
      compartment_name: layout === "retained" ? "Root compartment" : "Existing workloads",
      user_ocid: "ocid1.user.oc1..syntheticmember", cleanup_required: false, actions: ["remove"],
    };
    const context = { applied_version_id: childId, proposed_version_id: childId,
      configuration_id: childId, registry_revision: 1 };
    const submitted: Record<string, unknown>[] = [];
    await page.route("**/api/**", async route => {
      const request = route.request();
      const { pathname } = new URL(request.url());
      let json: unknown = { items: [], total: 0, page: 1, pages: 1, page_size: 25 };
      if (["/api/session", "/api/session/activity"].includes(pathname)) {
        json = { display_name: "Synthetic admin", workspace_id: "fixture", expires_at: "2099-01-01T00:00:00Z" };
      } else if (pathname === "/api/branding") {
        json = { display_name: "Synthetic Atlas", logo_url: null, icon_url: null };
      } else if (pathname === `/api/tenancies/${childId}`) {
        json = { tenancy: tenant, memberships: [membership], people: [employee], compartment_parents: [] };
      } else if (pathname === `/api/tenancies/${childId}/required-users`) {
        json = { tenancy_id: childId, tenancy_status: "active", provider_mode: "oci", users: [] };
      } else if (pathname === `/api/organization/people/${memberId}/workflow`) {
        json = { context, person: employee, actions: ["remove_member"], associations: [membership],
          provider_mode: "oci", source_present: true, directory_status: "included", shared_tenancies: [],
          transfer_recipients: [], merge_partners: [] };
      } else if (pathname === "/api/organization/actions") {
        submitted.push(request.postDataJSON());
        json = { operation_id: operationId, state: "queued", provider_mode: "oci", accepted_at: time };
      } else if (pathname.startsWith("/api/configuration/")) {
        await route.fulfill({ status: 404, json: { code: "FIXTURE_NOT_CONFIGURED" } });
        return;
      }
      await route.fulfill({ json });
    });
    await page.goto(`/tenancies/${childId}`);
    await expect(page.getByRole("region", { name: "Tenancy membership" }).getByRole("table")).toBeVisible();
    const trigger = layout === "phone" ? employee.name : "Remove member";
    await page.getByRole("button", { name: trigger, exact: true }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog.getByText(layout === "retained"
      ? /including their OCI user account and administrator grants/
      : /their OCI user account and shared-policy statement/)).toBeVisible();
    await expect(dialog.getByText(/Resources and compartments remain/)).toBeVisible();
    expect(await dialog.evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
    const submit = dialog.getByRole("button", { name: "Remove shared member", exact: true });
    await expect(submit).toBeDisabled();
    await dialog.getByLabel(/I reviewed the shared tenancy impact/).check();
    await expect(submit).toBeDisabled();
    await dialog.getByLabel(/I acknowledge the consequences/).check();
    await submit.click();
    await expect(dialog.getByText("Operation accepted", { exact: true })).toBeVisible();
    expect(submitted).toEqual([expect.objectContaining({
      action: "remove_member", tenancy_id: childId, person_id: memberId,
      confirm_destructive: true, confirm_shared: true,
    })]);
  });
}

for (const disposition of ["keep_member", "remove"] as const) {
  test(`OCI Transfer owner submits the reviewed ${disposition} choice`, async ({page}) => {
    test.setTimeout(15_000);
    await page.setViewportSize(disposition === "keep_member"
      ? {width: 390, height: 844} : {width: 1280, height: 900});
    const successor = {...employee, id: "44444444-4444-4444-8444-444444444444", name: "Synthetic successor"};
    const owner = {
      id: operationId, person_id: memberId, tenancy_id: childId, tenancy_name: tenant.name,
      tenancy_kind: "shared", tenancy_status: "active", role: "owner", status: "active",
      user_ocid: "ocid1.user.oc1..syntheticowner", cleanup_required: false, actions: ["transfer"],
    };
    const submitted: Record<string, unknown>[] = [];
    await page.route("**/api/**", async route => {
      const request = route.request();
      const {pathname} = new URL(request.url());
      let json: unknown = {items: [], total: 0, page: 1, pages: 1, page_size: 25};
      if (["/api/session", "/api/session/activity"].includes(pathname)) {
        json = {display_name: "Synthetic admin", workspace_id: "fixture", expires_at: "2099-01-01T00:00:00Z"};
      } else if (pathname === "/api/branding") {
        json = {display_name: "Synthetic Atlas", logo_url: null, icon_url: null};
      } else if (pathname === `/api/tenancies/${childId}`) {
        json = {tenancy: tenant, memberships: [owner], people: [employee]};
      } else if (pathname === `/api/tenancies/${childId}/required-users`) {
        json = {tenancy_id: childId, tenancy_status: "active", provider_mode: "oci", users: []};
      } else if (pathname === `/api/organization/people/${memberId}/workflow`) {
        json = {
          context: {applied_version_id: childId, proposed_version_id: childId, configuration_id: childId,
            registry_revision: 1},
          person: employee, actions: ["transfer_owner"], associations: [owner], provider_mode: "oci",
          source_present: true, directory_status: "included", shared_tenancies: [],
          transfer_recipients: [successor], merge_partners: [],
        };
      } else if (pathname === "/api/organization/actions") {
        submitted.push(request.postDataJSON());
        json = {operation_id: operationId, provider_mode: "oci", state: "queued", accepted_at: time};
      } else if (pathname.startsWith("/api/configuration/")) {
        await route.fulfill({status: 404, json: {code: "FIXTURE_NOT_CONFIGURED"}});
        return;
      }
      await route.fulfill({json});
    });
    await page.goto(`/tenancies/${childId}`);
    await page.getByRole("button", {name: "Transfer owner", exact: true}).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog.getByText(/identity-domain administrator access/)).toBeVisible();
    await dialog.getByRole("combobox", {name: "New owner", exact: true}).selectOption(successor.id);
    await dialog.getByRole("combobox", {name: "Former owner", exact: true}).selectOption(disposition);
    const submit = dialog.getByRole("button", {name: "Transfer tenancy ownership"});
    await expect(submit).toBeDisabled();
    await dialog.getByLabel(/I reviewed the (ownership change|shared tenancy impact)/).check();
    if (disposition === "remove") {
      await expect(submit).toBeDisabled();
      await dialog.getByLabel(/I acknowledge the consequences/).check();
    } else {
      await expect(dialog.getByLabel(/I acknowledge the consequences/)).toHaveCount(0);
    }
    expect(await dialog.evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
    await submit.click();
    await expect(dialog.getByText("Operation accepted", {exact: true})).toBeVisible();
    expect(submitted).toEqual([expect.objectContaining({
      action: "transfer_owner", person_id: memberId, tenancy_id: childId,
      recipient_person_id: successor.id, former_owner_disposition: disposition, confirm_shared: true,
      ...(disposition === "remove" ? {confirm_destructive: true} : {}),
    })]);
  });
}
