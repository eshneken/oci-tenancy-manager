import { captureLocalScreenshot } from "./browser-screenshots";
import {expect, test} from "./oci-fixture";
import {resolve} from "node:path";
import type {OnboardingView} from "../src/contracts";

const id="11111111-1111-4111-8111-111111111111";
const op="22222222-2222-4222-8222-222222222222";
const time="2026-11-30T12:00:00Z";
const child="ocid1.tenancy.oc1..syntheticchildwithalongidentifierfortheocionboardingfixture";
const parent="ocid1.tenancy.oc1..syntheticparentwithalongidentifierfortheocionboardingfixture";

// Exercise the OCI dashboard links at desktop and phone widths without submitting any writes.
test("OCI dashboard opens the existing baseline and override controls", async ({page})=>{
  const baselineId="33333333-3333-4333-8333-333333333333";
  const latestId="44444444-4444-4444-8444-444444444444";
  const baseline={id:baselineId,version_number:1,publication_mode:"oci",content:{
    policy_statements:["Allow group Example to read all-resources in tenancy"],
    quota_statements:["set example quota example-count to 1 in tenancy"],
    monthly_budget_amount:"150",budget_currency:"USD",
  }};
  const tenant={id,name:"Synthetic OCI child",tenancy_ocid:child,parent_tenancy_ocid:parent,
    home_region:"us-ashburn-1",kind:"individual",status:"active",origin:"create",
    provider_mode:"oci",baseline_version_id:baselineId,baseline_version_number:1,
    override_categories:["budget"],member_count:1,verified_at:time,created_at:time,cleanup_count:0};
  const writes:string[]=[];
  await page.route("**/api/**", async route=>{
    const request=route.request(),path=new URL(request.url()).pathname;
    if(path==="/api/session" || path==="/api/session/activity"){
      return route.fulfill({json:{display_name:"Synthetic operator",workspace_id:"synthetic",expires_at:"2099-01-01T00:00:00Z"}});
    }
    if(request.method()!=="GET") writes.push(path);
    if(path==="/api/tenancies") return route.fulfill({json:{provider_mode:"oci",items:[tenant],
      total:1,page:1,pages:1,page_size:10,total_tenancies:1,individual_count:1,shared_count:0,
      pending_count:0,issue_count:0,latest_baseline_id:latestId,latest_baseline_version_number:2}});
    if(path==="/api/tenancies/"+id) return route.fulfill({json:{tenancy:tenant,memberships:[],people:[],compartment_parents:[]}});
    if(path==="/api/configuration/updates/preview") return route.fulfill({json:{baseline:{...baseline,id:latestId,version_number:2},blockers:[],ready_count:1}});
    if(path==="/api/configuration/overrides/"+id) return route.fulfill({json:{tenancy_id:id,
      tenancy_name:tenant.name,tenancy_revision:1,baseline,configuration:null,can_edit:true,
      values:{policy_override_statements:null,quota_override_statements:null,monthly_budget_override_amount:"200"}}});
    return route.fulfill({status:404,json:{code:"NOT_FOUND"}});
  });
  for(const width of [1280,390]){
    await page.setViewportSize({width,height:900});
    await page.goto("/tenancies");
    await page.getByRole("link",{name:"Synthetic OCI child",exact:true}).click();
    await expect(page).toHaveURL(new RegExp(`/tenancies/${id}$`));
    await expect(page.getByRole("heading",{name:"Synthetic OCI child",level:1})).toBeInViewport();
    await page.goBack();
    await page.getByRole("link",{name:"Update Synthetic OCI child to baseline v2"}).click();
    await expect(page).toHaveURL(/#baseline-updates$/);
    const heading=page.getByRole("heading",{name:"Baseline updates",exact:true});
    await expect(heading).toBeFocused();
    await expect(heading).toBeInViewport();
    const update=page.getByRole("button",{name:"Update to baseline v2"});
    await expect(update).toBeEnabled();
    await expect(update).toBeInViewport();
    await page.reload();
    await expect(heading).toBeFocused();
    await page.goBack();
    await page.getByRole("link",{name:"Override",exact:true}).click();
    const editor=page.getByRole("dialog",{name:"Tenancy overrides"});
    await expect(editor.getByRole("textbox",{name:"Monthly budget override (USD)"})).toHaveValue("200");
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  }
  expect(writes).toEqual([]);
});

// Browser-route fixtures exercise real rendered controls without a live API, DB or OCI identity.
test("OCI handoff preserves drafts and scoped retry at desktop and phone widths",async({page})=>{
  const errors:string[]=[],unhandled:string[]=[],commands:Record<string,unknown>[]=[];
  page.on("pageerror",error=>errors.push(error.name));
  const session={display_name:"Synthetic operator",workspace_id:"synthetic",expires_at:"2099-01-01T00:00:00Z"};
  let retiredAuthentication=false;
  let view:OnboardingView={operation_id:op,tenancy_id:id,revision:1,state:"waiting",phase:"handoff",
    provider_mode:"oci",created_tenancy_ocid:child,origin:"create",expected_parent_tenancy_ocid:parent,
    owner_name:"Synthetic owner with a long display name for the isolated browser fixture",
    administrator_name:"Synthetic operator",administrator_email:"operator@example.test",
    oracle_account_contact:"pilot@example.com",suggested_handoff:null,submitted_handoff:null,discovery:null,
    requested_name:"synthetic-child",requested_home_region:"us-ashburn-1",bootstrap_username:"otm-bootstrap-synthetic",
    public_key:"-----BEGIN PUBLIC KEY-----\nSYNTHETICPUBLICKEYFORISOLATEDLAYOUTTESTONLY\n-----END PUBLIC KEY-----",
    checks:[{key:"oci:verify_handoff",label:"Verify actual child and bootstrap access",state:"pending",verified_at:null}],
    issue_code:null,available_actions:["verify_handoff"]};
  const tenant={id,name:"Synthetic OCI child",tenancy_ocid:child,parent_tenancy_ocid:parent,
    home_region:"us-ashburn-1",kind:"individual",status:"pending",origin:"create",provider_mode:"oci",
    owner_person_id:id,owner_name:view.owner_name,owner_email:"owner@example.test",manager_name:null,
    leader_name:null,lob_name:null,member_count:1,operation_id:op,operation_state:"waiting",
    verified_at:null,created_at:time,cleanup_count:0};
  const presenceOperation="55555555-5555-4555-8555-555555555555";
  const inventory={state:"known",checked_at:time,age_as_of:time,operation_id:presenceOperation,
    keys:[{provider_key_id:"synthetic-key",fingerprint:"ab:".repeat(15)+"ab",created_at:time,age_state:"within_limit"}]};
  let presenceSubmitted=false, presenceCompleted=false, accessReads=0;
  await page.route("**/api/**",async route=>{
    const request=route.request(),path=new URL(request.url()).pathname;
    let json:unknown;
    if(path==="/api/session"||path==="/api/session/activity")json=session;
    else if(path==="/api/branding")json={display_name:"Synthetic Atlas fixture",logo_url:null,icon_url:null};
    else if(path==="/api/auth/sso/status")json={enabled:true};
    else if(path==="/api/configuration/baselines")json={configured:true,publication_mode:"oci",publication_available:true,
      draft:{id:"33333333-3333-4333-8333-333333333333",version_number:1,edit_revision:1,created_by:"synthetic-operator",created_at:time,content_hash:"a".repeat(64),
        content:{policy_statements:["Allow group Example to read all-resources in tenancy"],quota_statements:["set example quota example-count to 1 in tenancy"],monthly_budget_amount:"200",budget_currency:"USD",budget_period:"MONTHLY",tag_namespace:"OTM",tag_defaults:[{key:"Owner",value:"${iam.principal.name}"},{key:"PrincipalType",value:"${iam.principal.type}"},{key:"Created",value:"${oci.datetime}"}]}},
      latest:null,selected:null,items:[],total:0,page:1,pages:1,page_size:10};
    else if(path==="/api/email-policy")json={environment:"local",redirected:true,effective_test_email:"capture@example.test"};
    else if(path==="/api/tenancies/attention")json={access_issue_count:0};
    else if(path==="/api/configuration/drift")json={confirmed_count:0};
    else if(path==="/api/configuration/updates/preview")json={baseline:null,blockers:[],ready_count:0};
    else if(path==="/api/operations")json={items:[],total:0,page:1,pages:1,page_size:10,attention_count:view.issue_code==="OCI_CREATION_PREFLIGHT_BLOCKED"||view.available_actions.includes("finalize_setup")?1:0};
    else if(path==="/api/operations/"+presenceOperation)json={operation:{id:presenceOperation,kind:"required_user_check",state:"succeeded",stage:"Required-user presence check complete",
      provider_mode:"oci",title:"Check required users",accepted_at:time,updated_at:time,completed_at:time,initiated_by:"Synthetic operator",
      target_tenancy_ocid:child},steps:[],events:[{kind:"required_user_check_outcome",at:time,automation_keys:inventory}],events_limited:false};
    else if(path==="/api/operations/"+op)json={operation:{id:op,kind:"organization_action",state:"needs_attention",
      stage:view.issue_code==="OCI_CREATION_PREFLIGHT_BLOCKED"?"OCI creation preflight needs attention":view.available_actions.includes("finalize_setup")?"Review finalization and retire temporary access":"Verify child recovery before retiring temporary access",provider_mode:"oci",guided_onboarding:true,
      result_tenancy_id:view.issue_code==="OCI_CREATION_PREFLIGHT_BLOCKED"?null:id,title:"Create child tenancy",target_label:"synthetic-child",target_tenancy_ocid:child,
      accepted_at:time,updated_at:time,completed_at:null,initiated_by:"Synthetic operator"},steps:[{step_key:"oci:verify_recovery",state:"needs_attention",attempt_number:1,verified_at:null,safe_code:retiredAuthentication?"OCI_SETUP_NOT_REQUIRED":"OCI_SETUP_UNCERTAIN"}],events:[],events_limited:false};
    else if(path==="/api/organization/reviews")json={items:[],total:0,page:1,pages:1,page_size:10,actionable_count:0};
    else if(path==="/api/oci/discovery/status")json={enabled:true,provider_mode:"oci"};
    else if(path==="/api/oci/discovery")json={parent_tenancy_ocid:parent,organization_id:"synthetic-org",observed_at:time,regions:[],tenancies:[]};
    else if(path==="/api/tenancies/"+id)json={tenancy:tenant,memberships:[],people:[],compartment_parents:[],onboarding_operation_id:tenant.status==="active"?null:op};
    else if(path==="/api/tenancies/"+id+"/required-users/check"&&request.method()==="POST"){
      presenceSubmitted=true;
      json={operation_id:presenceOperation,state:"queued",provider_mode:"oci",accepted_at:time};
    }
    else if(path==="/api/tenancies/"+id+"/required-users"&&request.method()==="GET"&&tenant.status==="active")
      json={tenancy_id:id,tenancy_status:"active",provider_mode:"oci",check_available:true,signing_rotation_available:true,
        pending_operation_id:presenceSubmitted&&!presenceCompleted ? presenceOperation : null,
        recovery_console:presenceCompleted ? {state:"verified",mfa_exemption:"verified",network_boundary:"verified",checked_at:time,operation_id:presenceOperation} : undefined,
        automation_keys:presenceCompleted ? inventory : undefined,
        users:["automation","recovery"].map(purpose=>({purpose,identity_state:"recorded",
          administrator_access:presenceCompleted ? {group:"verified",domain_role:"verified",checked_at:time,operation_id:presenceOperation,stale:false} : undefined,
          presence:presenceCompleted ? {state:"present",checked_at:time,operation_id:presenceOperation,stale:false} : {state:"not_checked",stale:false},identity:{
          user_name:"otm-"+purpose,user_ocid:"ocid1.user.oc1..synthetic"+purpose,
          domain_ocid:"ocid1.domain.oc1..synthetic",scim_resource_id:"synthetic-"+purpose,
          recorded_at:time,retired_at:null,source_operation_id:op,
        }}))};
    else if(path==="/api/tenancies/"+id+"/signing-key-rotation"&&request.method()==="GET")
      json={tenancy_id:id,tenancy_name:tenant.name,provider_mode:"oci",state:"scheduled",available:false,
        generation:1,operation_id:presenceOperation,starts_at:time,retire_at:time};
    else if(path==="/api/tenancies/"+id+"/administrator-access"&&request.method()==="GET"){
      accessReads++;
      json={tenancy_id:id,tenancy_name:tenant.name,provider_mode:"oci",state:"unavailable",available:false,
        user_name:"otm-recovery"};
    }
    else if(path==="/api/tenancy-onboarding/"+op){
      if(request.method()==="POST"){
        const command=request.postDataJSON();commands.push(command);
        if(command.action==="verify_handoff")view={...view,revision:view.revision+1,phase:"review",
          checks:view.checks.map(check=>({...check,state:"verified",verified_at:time})),
          submitted_handoff:command.handoff,discovery:{...command.handoff,name:"synthetic-child",
            home_region:"us-ashburn-1",parent_tenancy_ocid:parent,organization_id:"synthetic-org",
            domain_ocid:"ocid1.domain.oc1..syntheticdomain",bootstrap_scim_id:"a".repeat(32),activation_scim_id:"b".repeat(32)},
          available_actions:["start_setup"]};
        else if(command.action==="start_setup")view={...view,revision:view.revision+1,phase:"blocked",
          state:"needs_attention",issue_code:"OCI_SETUP_RECEIPTED",available_actions:["retry_oci"]};
        json={operation_id:op,state:view.state,provider_mode:"oci",accepted_at:time};
      }else json=view;
    }else{
      unhandled.push(request.method()+" "+path);
      await route.fulfill({status:503,json:{code:"UNEXPECTED_FIXTURE_REQUEST"}});return;
    }
    await route.fulfill({json});
  });
  const readyHandoff=view;
  view={...readyHandoff,machine_wait:true,available_actions:[]};
  await page.goto("/tenancies/"+id);
  await expect(page.getByRole("heading",{name:"Waiting for OCI",exact:true})).toBeVisible();
  await expect(page.getByRole("button",{name:"Verify handoff",exact:true})).toHaveCount(0);
  view=readyHandoff;
  await expect(page.getByRole("heading",{name:"Administrator action required"})).toBeVisible();
  await expect(page.getByRole("button",{name:"Use simulated handoff"})).toHaveCount(0);
  await expect(page.getByLabel("Tenancy OCID",{exact:true})).toHaveValue(child);
  await expect(page.getByLabel("Tenancy OCID",{exact:true})).toHaveAttribute("readonly","");
  const bootstrap="ocid1.user.oc1..syntheticbootstrap",activation="ocid1.user.oc1..syntheticactivation";
  await page.getByLabel("Bootstrap user OCID",{exact:true}).fill(bootstrap);
  await page.getByLabel("Activation administrator user OCID",{exact:true}).fill(activation);
  view={...view,revision:2};
  await page.getByRole("button",{name:"Refresh setup",exact:true}).click();
  await expect(page.getByLabel("Bootstrap user OCID",{exact:true})).toHaveValue(bootstrap);
  await expect(page.getByLabel("Activation administrator user OCID",{exact:true})).toHaveValue(activation);
  await page.getByText("OCI administrator checklist",{exact:true}).click();
  for(const width of [1280,390,320]){
    await page.setViewportSize({width,height:900});
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
    const target=page.getByLabel("Tenancy OCID",{exact:true});
    await expect(page.locator("code").filter({hasText:child})).toHaveCount(0);
    expect(await target.evaluate(el=>el.scrollHeight<=el.clientHeight+1)).toBe(true);
    await page.getByRole("button",{name:"Verify handoff",exact:true}).scrollIntoViewIfNeeded();
    await expect(page.getByRole("button",{name:"Verify handoff",exact:true})).toBeVisible();
    await captureLocalScreenshot(page, {path:resolve(".local-dev/browser",`oci-handoff-fixture-${width}.png`),fullPage:true});
  }
  await page.getByRole("button",{name:"Verify handoff",exact:true}).click();
  await expect(page.getByRole("heading",{name:"Ready for your review"})).toBeVisible();
  expect(commands[0]).toMatchObject({action:"verify_handoff",revision:2,
    handoff:{tenancy_ocid:child,bootstrap_user_ocid:bootstrap,activation_user_ocid:activation}});
  const reviewed=view;
  view={...view,issue_code:"OCI_SETUP_QUALIFICATION_REQUIRED",available_actions:[]};
  await page.getByRole("button",{name:"Refresh setup",exact:true}).click();
  await expect(page.getByRole("heading",{name:"Setup paused",exact:true})).toBeVisible();
  await expect(page.getByRole("button",{name:"Start setup",exact:true})).toHaveCount(0);
  for(const width of [1280,390,320]){
    await page.setViewportSize({width,height:900});
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
    await captureLocalScreenshot(page, {path:resolve(".local-dev/browser",`oci-qualification-fixture-${width}.png`),fullPage:true});
  }
  view=reviewed;
  await page.getByRole("button",{name:"Refresh setup",exact:true}).click();
  const facts=page.locator(".onboarding-review-facts");
  await expect(facts.locator("dt")).toHaveText(["Tenancy name","Tenancy OCID","Home region"]);
  await expect(facts).not.toContainText(parent);
  await expect(page.locator(".onboarding-targets strong")).toHaveText(["Bootstrap user","Activation administrator"]);
  const confirm=page.getByRole("checkbox",{name:/I confirm the exact temporary accounts/});
  await expect(page.getByRole("button",{name:"Start setup",exact:true})).toBeDisabled();
  await confirm.check();
  view={...reviewed,revision:reviewed.revision+1,can_act:false,available_actions:[]};
  await expect(page.getByRole("button",{name:"Start setup",exact:true})).toHaveCount(0,{timeout:7000});
  await expect(confirm).toHaveCount(0);
  await expect(page.getByText("The responsible administrator must complete the next setup action.")).toBeFocused();
  view={...reviewed,revision:reviewed.revision+2,can_act:true};
  await expect(page.getByRole("button",{name:"Start setup",exact:true})).toBeDisabled({timeout:7000});
  await confirm.check();
  for(const width of [1280,390,320]){
    await page.setViewportSize({width,height:900});
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
    if(width===1280){
      const tops=await facts.locator("dt").evaluateAll(elements=>elements.map(el=>el.getBoundingClientRect().top));
      expect(Math.max(...tops)-Math.min(...tops)).toBeLessThan(2);
    }
    await captureLocalScreenshot(page, {path:resolve(".local-dev/browser",`oci-review-fixture-${width}.png`),fullPage:true});
  }
  await page.getByRole("button",{name:"Start setup",exact:true}).click();
  await expect(page.getByRole("heading",{name:"Setup needs attention"})).toBeVisible();
  // Wait for the retry request to reach the fixture before inspecting its command history.
  const retryResponse = page.waitForResponse(
    (response) =>
      response.url().endsWith("/api/tenancy-onboarding/"+op) &&
      response.request().method()==="POST" &&
      response.request().postDataJSON().action==="retry_oci",
  );
  await page.getByRole("button",{name:"Retry current step",exact:true}).click();
  expect((await retryResponse).ok()).toBe(true);
  expect(commands[1]).toMatchObject({action:"start_setup",confirm_cleanup:true});
  expect(commands[1]).not.toHaveProperty("confirm_setup");
  expect(commands.map(c=>c.action)).toEqual(["verify_handoff","start_setup","retry_oci"]);
  await page.goto("/operations/"+op);
  await expect(page.getByText("OCI provider.",{exact:true})).toHaveCount(0);
  await expect(page.getByText("Simulated provider.",{exact:true})).toHaveCount(0);
  await expect(page.getByRole("heading",{name:"Authenticate recovery password",exact:true})).toBeVisible();
  await expect(page.getByText("Simulation issue",{exact:true})).toHaveCount(0);
  for(const width of [1280,390,320]){
    await page.setViewportSize({width,height:900});
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
    await captureLocalScreenshot(page, {path:resolve(".local-dev/browser",`oci-operation-fixture-${width}.png`),fullPage:true});
  }
  retiredAuthentication=true;
  view={...view,issue_code:"OCI_RECOVERY_PILOT_REQUIRED",available_actions:[]};
  await page.reload();
  await expect(page.getByRole("heading",{name:"Awaiting finalization",exact:true})).toBeVisible();
  await expect(page.getByText("Finalization pending",{exact:true})).toBeVisible();
  await expect(page.getByRole("button",{name:"Retry current step",exact:true})).toHaveCount(0);
  const historySteps=page.getByRole("region",{name:"Steps and verification"});
  await expect(historySteps.getByText("Not required",{exact:true})).toBeVisible();
  await expect(historySteps.getByText("Needs attention",{exact:true})).toHaveCount(0);
  await expect(historySteps.getByText(/^Verified:/)).toHaveCount(0);
  for(const width of [1280,390,320]){
    await page.setViewportSize({width,height:900});
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
    await captureLocalScreenshot(page, {path:resolve(".local-dev/browser",`oci-not-required-fixture-${width}.png`),fullPage:true});
  }
  view={...view,revision:view.revision+1,phase:"review",issue_code:"OCI_FINALIZATION_REVIEW_REQUIRED",available_actions:["finalize_setup"]};
  await page.reload();
  const finalize=page.getByRole("button",{name:"Finalize setup",exact:true});
  await expect(finalize).toBeDisabled();
  await expect(finalize).toHaveClass(/danger/);
  await page.getByRole("checkbox",{name:/I confirm the exact temporary accounts/}).check();
  for(const width of [1280,390,320]){
    await page.setViewportSize({width,height:900});
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
    await captureLocalScreenshot(page, {path:resolve(".local-dev/browser",`oci-finalization-review-fixture-${width}.png`),fullPage:true});
  }
  await finalize.click();
  await expect.poll(()=>commands.at(-1)?.action).toBe("finalize_setup");
  expect(commands.at(-1)).toMatchObject({confirm_cleanup:true,revision:view.revision});
  view={...view,revision:view.revision+1,phase:"blocked",state:"needs_attention",discovery:null,
    created_tenancy_ocid:null,public_key:null,issue_code:"OCI_CREATION_PREFLIGHT_BLOCKED",available_actions:["retry_creation"],
    checks:view.checks.map(check=>({...check,state:"pending",verified_at:null}))};
  await page.goto("/operations/"+op);
  await expect(page.getByRole("button",{name:"Retry creation",exact:true})).toBeVisible();
  await expect(page.getByText("Creation stopped before preparing a Vault credential",{exact:false})).toBeVisible();
  await expect(page.getByText("OCI administrator checklist",{exact:true})).toHaveCount(0);
  await expect(page.getByText("Requested home region",{exact:true})).toBeVisible();
  for(const width of [1280,390,320]){
    await page.setViewportSize({width,height:900});
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
    await captureLocalScreenshot(page, {path:resolve(".local-dev/browser",`oci-preflight-fixture-${width}.png`),fullPage:true});
  }
  await page.getByRole("button",{name:"Retry creation",exact:true}).click();
  await expect.poll(()=>commands.at(-1)?.action).toBe("retry_creation");
  expect(commands.at(-1)).toMatchObject({action:"retry_creation",revision:view.revision});
  await page.goto("/configuration");
  await page.getByRole("button",{name:"Edit draft",exact:true}).click();
  await expect(page.getByLabel("Value 1",{exact:true})).toHaveValue("${iam.principal.name}");
  for(const width of [1280,390,320]){
    await page.setViewportSize({width,height:900});
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
    await captureLocalScreenshot(page, {path:resolve(".local-dev/browser",`oci-tag-variables-fixture-${width}.png`),fullPage:true});
  }
  await page.route("**/api/operations/"+op,route=>route.fulfill({status:503,json:{code:"UNAVAILABLE"}}));
  await page.goto("/operations/"+op);
  await expect(page.getByRole("alert")).toContainText("Unable to load this operation");
  await expect(page.getByRole("heading",{name:"Operation",exact:true})).toBeVisible();
  await expect(page.getByRole("heading",{name:"Import inspection",exact:true})).toHaveCount(0);
  tenant.status="active";
  await page.goto("/tenancies/"+id);
  const users=page.getByRole("region",{name:"Required users",exact:true});
  await expect(users.getByText("otm-automation",{exact:true})).toBeVisible();
  await expect(users.getByText("otm-recovery",{exact:true})).toBeVisible();
  await expect(users.getByText(/simulated data/i)).toHaveCount(0);
  await expect(users.getByRole("button",{name:"Request password"})).toBeEnabled();
  const readsBeforeRefresh=accessReads;
  await users.getByRole("button",{name:"Refresh user data"}).click();
  await expect(users.getByRole("button",{name:"Refreshing user data…"})).toBeDisabled();
  presenceCompleted=true;
  await expect(users.getByText("Present",{exact:true})).toHaveCount(2);
  await expect(users.getByText("Verified in OCI",{exact:true})).toHaveCount(6);
  const keyInventory=page.getByRole("region",{name:"Automation signing keys"});
  await expect(keyInventory.getByText("OCI inventory")).toBeVisible();
  await expect(keyInventory.getByText("Next rotation scheduled")).toBeVisible();
  await expect(keyInventory.getByRole("button",{name:"Rotate key"})).toHaveCount(0);
  await expect(users.getByRole("button",{name:"Request password"})).toBeEnabled();
  await expect.poll(()=>accessReads).toBeGreaterThan(readsBeforeRefresh);
  await users.getByRole("button",{name:"Request password"}).click();
  const recoveryDialog=page.getByRole("dialog",{name:"Administrator access"});
  await expect(recoveryDialog.getByRole("button",{name:"Get password"})).toBeDisabled();
  await expect(recoveryDialog.getByText(/local simulation/i)).toHaveCount(0);
  await recoveryDialog.getByRole("button",{name:"Close",exact:true}).click();
  await expect(keyInventory.getByText("ab:".repeat(15)+"ab",{exact:true})).toBeVisible();
  await expect(users.getByRole("link",{name:/View presence check/}).first())
    .toHaveAttribute("href",new RegExp("/operations/"+presenceOperation));
  for(const width of [1280,390,320]){
    await page.setViewportSize({width,height:900});
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  }
  await users.getByText("Identity details",{exact:true}).first().click();
  await expect(users.getByRole("link",{name:"View setup operation"}).first())
    .toHaveAttribute("href","/operations/"+op+"?returnTo="+encodeURIComponent("/tenancies/"+id));
  await keyInventory.getByRole("link",{name:/View automation signing-key inventory check/}).click();
  await expect(page).toHaveURL(new RegExp("/operations/"+presenceOperation));
  await expect(page.getByRole("region",{name:"Automation signing keys"}).getByText("OCI inventory")).toBeVisible();
  expect(unhandled).toEqual([]);expect(errors).toEqual([]);
});

// A rejected attempt must leave the last successful directory visible at every width.
test("Organization import warning identifies the failed receipt", async ({page}) => {
  await page.route("**/api/**", async route => {
    const path = new URL(route.request().url()).pathname;
    const fixtures: Record<string, unknown> = {
      "/api/session": {administrator:{id,identity_kind:"local_recovery",display_name:"Recovery administrator"},absolute_expires_at:"2099-01-01T00:00:00Z",idle_expires_at:"2099-01-01T00:00:00Z"},
      "/api/branding": {display_name:"Synthetic fixture",logo_url:null,icon_url:null},
      "/api/auth/sso/status": {enabled:true},
      "/api/email-policy": {environment:"local",redirected:true,effective_test_email:"capture@example.test"},
      "/api/organization": {
        configured:true, items:[], total:0, pages:1, page:1, page_size:10, employee_count:0,
        absence_count:0, findings:[], upload_enabled:true, source_as_of:time, applied_at:time,
        server_time:"2026-11-30T13:00:00Z", latest_received_at:"2026-11-30T12:35:00Z",
        latest:{snapshot_id:id,state:"rejected",diagnostics:[{code:"BASELINE_INVALID",fatal:true}]},
      },
    };
    await route.fulfill({json:fixtures[path] ?? {items:[],total:0}});
  });
  await page.goto("/organization");
  const warning = page.getByRole("button",{name:"Latest organization import failed"});
  for (const width of [1280,390,320]) {
    await page.setViewportSize({width,height:800});
    await expect(page.locator(".feed-current")).toContainText("Current");
    await expect(page.locator(".feed-freshness time")).toHaveAttribute("datetime",time);
    await warning.click();
    expect(await warning.evaluate(e => e.offsetWidth >= 44 && e.offsetHeight >= 44)).toBe(true);
    const tip = page.getByRole("tooltip");
    await expect(tip).toContainText("12:35:00 PM UTC");
    await expect(tip).toContainText("BASELINE INVALID");
    await expect(page.locator(".intake-diagnostics")).toHaveCount(0);
    expect(await tip.evaluate(e => e.getBoundingClientRect().left >= 0 && e.getBoundingClientRect().right <= innerWidth)).toBe(true);
    await warning.press("Escape");
    await expect(tip).toHaveCount(0);
  }
});

// Real responsive controls preserve choices after a confirmed provider rejection; no live OCI call occurs.
test("OCI duplicate Close dismisses the error and preserves the creation form",async({page})=>{
 const commands:Record<string,unknown>[]=[],unhandled:string[]=[];
 let rejected=false, quickRejected=false;
 const next="44444444-4444-4444-8444-444444444444";
 const person={id,name:"Synthetic employee",email:"employee@example.test"};
 const preview={current_baseline:{id,version_number:1,publication_mode:"oci"},creation_regions:[{identifier:"us-phoenix-1",name:"Phoenix"}],context:{applied_version_id:id,proposed_version_id:id,configuration_id:id,registry_revision:1},person,review:null,source_present:true,is_manager:false,directory_status:"included",pending_operation_id:null,provider_mode:"oci",actions:["create_tenancy"],associations:[],shared_tenancies:[],transfer_recipients:[],merge_partners:[]};
 await page.route("**/api/**",async route=>{
  const path=new URL(route.request().url()).pathname;let json:unknown;
  if(path==="/api/session"||path==="/api/session/activity")json={administrator:{id,identity_kind:"local_recovery",display_name:"Recovery administrator"},absolute_expires_at:"2099-01-01T00:00:00Z",idle_expires_at:"2099-01-01T00:00:00Z"};
  else if(path==="/api/branding")json={display_name:"Synthetic Atlas fixture",logo_url:null,icon_url:null};
  else if(path==="/api/auth/sso/status")json={enabled:true};
  else if(path==="/api/email-policy")json={environment:"local",redirected:true,effective_test_email:"capture@example.test"};
  else if(path==="/api/tenancies/attention")json={access_issue_count:0};
  else if(path==="/api/configuration/drift")json={confirmed_count:0};
  else if(path==="/api/oci/discovery/status")json={enabled:true,provider_mode:"oci"};
  else if(path==="/api/oci/discovery")json={parent_tenancy_ocid:parent,organization_id:"synthetic-org",observed_at:time,regions:[],tenancies:[]};
  else if(path==="/api/organization/reviews")json={items:[],total:0,page:1,pages:1,page_size:10,actionable_count:0};
  else if(path==="/api/operations")json={items:[],total:0,page:1,pages:1,page_size:10,attention_count:0};
  else if(path==="/api/organization")json={items:[{...person,full_name:person.name,tenancy_count:0,directory_status:"included"}],total:1,page:1,pages:1,page_size:10,employee_count:1,absence_count:0,actionable_count:0,workflows_enabled:true,upload_enabled:false,findings:[],pending_workflows:0};
  else if(path==="/api/organization/people/"+id+"/workflow")json={...preview,context:{...preview.context,registry_revision:commands.length+1}};
  else if(path==="/api/organization/actions"){
   if(!quickRejected){quickRejected=true;await route.fulfill({status:409,json:{code:"DISTINCT_TENANCY_NAME_REQUIRED"}});return;}
   commands.push(route.request().postDataJSON());json={operation_id:commands.length===1?op:next,state:"queued",provider_mode:"oci",accepted_at:time,name_availability_checked:true};
  }else if(path==="/api/operations/"+next)json={operation:{id:next,kind:"organization_action",state:"waiting",stage:"Observe OCI creation",provider_mode:"oci",accepted_at:time,updated_at:time,completed_at:null,initiated_by:"Synthetic administrator",target_tenancy_ocid:null},steps:[{step_key:"oci:create_child",state:"verified",safe_code:"OCI_CREATE_ACCEPTED",attempt_number:1,verified_at:time}],events:[],events_limited:false};
  else if(path==="/api/operations/"+op)json={creation_correction:rejected&&commands.length===1?{person_id:id,name:"takenchild",home_region:"us-phoenix-1",tenancy_kind:"shared"}:null,operation:{id:op,kind:"organization_action",state:rejected?"failed":"queued",stage:"Create OCI tenancy",provider_mode:"oci",accepted_at:time,updated_at:time,completed_at:time,initiated_by:"Synthetic administrator",target_tenancy_ocid:null},steps:[{step_key:"oci:create_child",state:"needs_attention",safe_code:"OCI_CREATE_NAME_TAKEN",attempt_number:1,verified_at:null}],events:[],events_limited:false};
  else {unhandled.push(route.request().method()+" "+path);await route.fulfill({status:503,json:{code:"UNEXPECTED_FIXTURE_REQUEST"}});return;}
  await route.fulfill({json});
 });
 await page.goto("/organization");await page.getByRole("button",{name:person.name,exact:true}).click();
 const modal=page.getByRole("dialog");await modal.getByRole("combobox",{name:"Action",exact:true}).selectOption("create_tenancy");
 const name=modal.getByLabel("Requested tenancy name",{exact:true});await name.fill("unavailablechild");
 await modal.getByRole("combobox",{name:"Home region",exact:true}).selectOption("us-phoenix-1");
 await modal.getByRole("combobox",{name:"Tenancy type",exact:true}).selectOption("shared");
 await modal.getByRole("button",{name:"Create tenancy",exact:true}).click();
 await expect(modal.getByRole("alert")).toContainText("That tenancy name is taken");
 expect(commands).toHaveLength(0);
 await modal.getByRole("button",{name:"Close",exact:true}).click();
 await name.fill("takenchild");
 await modal.getByRole("button",{name:"Create tenancy",exact:true}).click();
 await expect(modal.getByRole("heading",{name:"Operation accepted",exact:true})).toBeVisible();
 await expect(modal.getByRole("link",{name:"View operation",exact:true})).toHaveAttribute("href","/operations/"+op+"?returnTo=%2Forganization");
 rejected=true;
 await expect(modal.getByRole("alert")).toContainText("That tenancy name is taken");
 await expect(name).toBeFocused();await expect(name).toHaveValue("takenchild");
 await expect(modal.getByRole("combobox",{name:"Home region",exact:true})).toHaveValue("us-phoenix-1");
 await expect(modal.getByRole("combobox",{name:"Tenancy type",exact:true})).toHaveValue("shared");
 await expect(modal.getByRole("button",{name:"Create tenancy",exact:true})).toBeDisabled();
 for(const width of [1280,390,320]){
  await page.setViewportSize({width,height:900});await modal.getByRole("button",{name:"Close",exact:true}).scrollIntoViewIfNeeded();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  await captureLocalScreenshot(page, {path:resolve(".local-dev/browser",`oci-name-conflict-${width}.png`)});
 }
 await modal.getByRole("button",{name:"Close",exact:true}).click();await expect(modal).toBeVisible();
 await expect(modal.getByRole("alert")).toHaveCount(0);await expect(name).toBeFocused();
 await expect(name).toHaveValue("takenchild");
 await expect(modal.getByRole("combobox",{name:"Home region",exact:true})).toHaveValue("us-phoenix-1");
 await expect(modal.getByRole("combobox",{name:"Tenancy type",exact:true})).toHaveValue("shared");
 await expect(modal.getByRole("button",{name:"Create tenancy",exact:true})).toBeDisabled();
 await name.fill("differentchild");await expect(modal.getByRole("button",{name:"Create tenancy",exact:true})).toBeEnabled();
 expect(commands).toHaveLength(1);
 await modal.getByRole("button",{name:"Cancel",exact:true}).click();
 await page.goto("/operations/"+op);
 for(const width of [1280,390,320]){
  await page.setViewportSize({width,height:900});
  await page.getByRole("button",{name:"Change tenancy name",exact:true}).scrollIntoViewIfNeeded();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  await captureLocalScreenshot(page, {path:resolve(".local-dev/browser",`oci-name-correction-operation-${width}.png`)});
 }
 await page.getByRole("button",{name:"Change tenancy name",exact:true}).click();
 await expect(name).toHaveValue("takenchild");
 await expect(modal.getByRole("combobox",{name:"Home region",exact:true})).toHaveValue("us-phoenix-1");
 await expect(modal.getByRole("combobox",{name:"Tenancy type",exact:true})).toHaveValue("shared");
 await expect(modal.getByRole("button",{name:"Create tenancy",exact:true})).toBeDisabled();
 for(const width of [1280,390,320]){
  await page.setViewportSize({width,height:900});
  await modal.getByRole("button",{name:"Close",exact:true}).scrollIntoViewIfNeeded();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  await captureLocalScreenshot(page, {path:resolve(".local-dev/browser",`oci-name-correction-modal-${width}.png`)});
 }
 await name.fill("differentchild");
 await modal.getByRole("button",{name:"Create tenancy",exact:true}).click();
 await expect(modal.getByRole("heading",{name:"Operation accepted",exact:true})).toBeVisible();
 await expect(modal.getByRole("link",{name:"View operation",exact:true})).toHaveAttribute("href","/operations/"+next);
 expect(commands).toHaveLength(2);
 expect(commands[1].client_request_key).not.toBe(commands[0].client_request_key);
 expect(commands[1]).toMatchObject({name:"differentchild",home_region:"us-phoenix-1",tenancy_kind:"shared"});
 expect(unhandled).toEqual([]);
});

test("OCI import review keeps identifiers in the account disclosure at desktop and phone widths", async ({page}) => {
  const userOcid = "ocid1.user.oc1..syntheticexistinguserwithalongidentifier";
  const view: OnboardingView = {
    operation_id: op, tenancy_id: id, revision: 1, state: "waiting", phase: "review",
    provider_mode: "oci", origin: "import", created_tenancy_ocid: child,
    expected_parent_tenancy_ocid: parent, requested_name: "synthetic-child",
    owner_name: "Synthetic owner", administrator_name: "Synthetic operator",
    administrator_email: "operator@example.test",
    available_actions: ["start_setup", "refresh_import_inventory"], checks: [],
    discovery: {
      tenancy_ocid: child, parent_tenancy_ocid: parent, organization_id: "synthetic-org",
      name: "synthetic-child", home_region: "us-ashburn-1", domain_ocid: "synthetic-domain",
      bootstrap_user_ocid: "ocid1.user.oc1..syntheticbootstrap", bootstrap_scim_id: "synthetic-bootstrap",
    },
    import_review: {
      account_names: {[userOcid]: "Synthetic Existing"},
      inventory_hash: "a".repeat(64), owner_person_id: id,
      people: [{id, name: "Synthetic owner", email: "owner@example.test"}],
      inventory: {
        tenancy_ocid: child, domain_ocid: "synthetic-domain", complete: true,
        users: [{
          user_ocid: userOcid, scim_id: "hidden-synthetic-scim-id", user_name: "synthetic-owner",
          email: "existing@example.test", administrator: true, policy_hash: "b".repeat(64),
          scopes: [{ocid: child, name: "Synthetic child", kind: "root"}],
        }],
      },
    },
  };
  await page.route("**/api/**", async route => {
    const path = new URL(route.request().url()).pathname;
    let json: unknown = {items: [], total: 0, page: 1, pages: 1};
    if (path === "/api/session" || path === "/api/session/activity") {
      json = {display_name: "Synthetic operator", workspace_id: "fixture", expires_at: "2099-01-01T00:00:00Z"};
    } else if (path === "/api/branding") {
      json = {display_name: "Synthetic application", logo_url: null, icon_url: null};
    } else if (path === "/api/tenancies/" + id) {
      json = {
        tenancy: {
          id, name: "Synthetic child", status: "pending", provider_mode: "oci",
          origin: "import", kind: "shared", tenancy_ocid: child, created_at: time,
        },
        memberships: [], people: [], compartment_parents: [], onboarding_operation_id: op,
      };
    } else if (path === "/api/tenancy-onboarding/" + op) {
      json = view;
    }
    await route.fulfill({json});
  });
  await page.goto("/tenancies/" + id);
  const row = page.getByRole("row").filter({hasText: "Synthetic Existing"});
  for (const width of [1280, 390, 320]) {
    await page.setViewportSize({width, height: 850});
    await expect(row.getByText("synthetic-owner", {exact: true})).toBeVisible();
    await expect(row.getByText("existing@example.test")).toBeHidden();
    await row.getByText("Identity identifiers").click();
    await expect(row.getByText("existing@example.test")).toBeVisible();
    await expect(row.getByText(userOcid)).toBeVisible();
    await expect(row.getByText("hidden-synthetic-scim-id")).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await row.getByText("Identity identifiers").click();
  }
});
