import { expect, test } from "@playwright/test";

// Exercise the authenticated provider screen using synthetic observations and zero OCI writes.
test("administrator inspects organization configuration with paged regions",async({page})=>{
  const session={display_name:"Synthetic operator",workspace_id:"synthetic",expires_at:"2099-01-01T00:00:00Z"};
  const snapshot={parent_tenancy_ocid:"ocid1.tenancy.oc1..syntheticparentwithalongidentifier",organization_id:"ocid1.organization.oc1..syntheticorganization",observed_at:"2026-11-30T12:00:00Z",regions:Array.from({length:23},(_,i)=>({identifier:`synthetic-region-${i+1}`,name:`Region ${i+1}`})),tenancies:Array.from({length:23},(_,i)=>({tenancy_ocid:`ocid1.tenancy.oc1..syntheticchildwithalongidentifier${i}`,name:`Synthetic child ${i}`,lifecycle_state:"ACTIVE"}))};
  let reads=0,fail=false;
  const methods:string[]=[];
  await page.route("**/api/session",r=>r.fulfill({json:session}));
  await page.route("**/api/session/activity",r=>r.fulfill({json:session}));
  await page.route("**/api/email-policy",r=>r.fulfill({json:{redirected:false}}));
  await page.route("**/api/operations?*",r=>r.fulfill({json:{attention_count:0}}));
  await page.route("**/api/tenancies/attention",r=>r.fulfill({json:{access_issue_count:0}}));
  await page.route("**/api/configuration/drift?*",r=>r.fulfill({json:{confirmed_count:0}}));
  await page.route("**/api/organization/reviews?*",r=>r.fulfill({json:{actionable_count:0}}));
  await page.route("**/api/oci/discovery/status",r=>r.fulfill({json:{enabled:true}}));
  await page.route("**/api/oci/discovery",r=>{methods.push(r.request().method());return r.fulfill(fail?{status:503,json:{code:"OCI_DISCOVERY_UNAVAILABLE"}}:{json:snapshot});});
  await page.route("**/api/oci/discovery/*/compartments",r=>{reads++;methods.push(r.request().method());return r.fulfill({json:[{ocid:"ocid1.compartment.oc1..syntheticcompartment",name:"Synthetic compartment"}]});});
  await page.goto("/oci/discovery");
  await expect(page.getByRole("heading",{name:"Parent Tenancy Info",exact:true})).toBeVisible();
  await expect(page.getByRole("link",{name:"Parent Tenancy Info",exact:true})).toHaveAttribute("aria-current","page");
  await expect(page.getByText("Synthetic child 0",{exact:true})).toBeVisible();
  const regions=page.getByRole("region",{name:"Subscribed regions",exact:true});
  const drift=page.getByRole("region",{name:"Unregistered child tenancies",exact:true});
  await expect(page.locator(".nav-count",{hasText:"23"})).toBeVisible();
  await expect(page.getByRole("heading",{name:"Subscribed regions",exact:true})).toBeVisible();
  expect(reads).toBe(0);
  for(const width of [1280,390,320]){
    await page.setViewportSize({width,height:900});
    await expect(page.getByText(snapshot.parent_tenancy_ocid)).toBeVisible();
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
    await expect(regions.getByRole("button",{name:"Next",exact:true})).toBeVisible();
  }
  await expect(regions.getByRole("listitem")).toHaveCount(10);
  await regions.getByRole("button",{name:"Next",exact:true}).click();
  await expect(page.getByText("synthetic-region-11",{exact:true})).toBeVisible();
  await regions.getByRole("button",{name:"Next",exact:true}).click();
  await expect(regions.getByRole("listitem")).toHaveCount(3);
  await expect(regions.getByRole("button",{name:"Next",exact:true})).toHaveAttribute("aria-disabled","true");
  await expect(drift.getByRole("listitem")).toHaveCount(10);
  await drift.getByRole("button",{name:"Next",exact:true}).click();
  await expect(drift.getByText("Synthetic child 10",{exact:true})).toBeVisible();
  await drift.getByRole("button",{name:"Next",exact:true}).click();
  await expect(drift.getByRole("listitem")).toHaveCount(3);
  expect(reads).toBe(0);
  fail=true;
  await page.getByRole("button",{name:"Refresh discovery"}).click();
  await expect(page.getByRole("alert")).toContainText("OCI discovery could not be verified");
  await expect(page.getByText(snapshot.parent_tenancy_ocid)).toHaveCount(0);
  fail=false;snapshot.regions=[];snapshot.tenancies=[];
  await page.getByRole("button",{name:"Refresh discovery"}).click();
  await expect(page.getByText("No subscribed regions are ready.",{exact:true})).toBeVisible();
  await expect(page.getByText("No unregistered child tenancies found.",{exact:true})).toBeVisible();
  await expect(page.locator(".nav-count",{hasText:"23"})).toHaveCount(0);
  expect(methods.every(m=>m==="GET")).toBe(true);
});

// The settings screen identifies simulated observations without duplicating tenancy management.
test("simulated review deployment identifies synthetic OCI discovery",async({page})=>{
  const session={display_name:"Synthetic recovery administrator",workspace_id:"synthetic-review",expires_at:"2099-01-01T00:00:00Z"};
  await page.route("**/api/session",r=>r.fulfill({json:session}));
  await page.route("**/api/session/activity",r=>r.fulfill({json:session}));
  await page.route("**/api/email-policy",r=>r.fulfill({json:{redirected:false}}));
  await page.route("**/api/operations?*",r=>r.fulfill({json:{attention_count:0}}));
  await page.route("**/api/tenancies/attention",r=>r.fulfill({json:{access_issue_count:0}}));
  await page.route("**/api/configuration/drift?*",r=>r.fulfill({json:{confirmed_count:0}}));
  await page.route("**/api/organization/reviews?*",r=>r.fulfill({json:{actionable_count:0}}));
  await page.route("**/api/oci/discovery/status",r=>r.fulfill({json:{enabled:true,provider_mode:"simulated"}}));
  await page.route("**/api/oci/discovery",r=>r.fulfill({json:{parent_tenancy_ocid:"ocid1.tenancy.oc1..syntheticparent",organization_id:"ocid1.organization.oc1..synthetic",observed_at:"2026-11-30T12:00:00Z",regions:[{identifier:"us-ashburn-1",name:"Ashburn"}],tenancies:[]}}));
  await page.goto("/oci/discovery");
  await expect(page.getByRole("heading",{name:"Parent Tenancy Info",exact:true})).toBeVisible();
  await expect(page.getByText("Simulation data. Organization, region and drift observations are synthetic.",{exact:true})).toBeVisible();
  await expect(page.getByText("us-ashburn-1",{exact:true})).toBeVisible();
  await expect(page.getByText("Observed (UTC)",{exact:true})).toBeVisible();
});
