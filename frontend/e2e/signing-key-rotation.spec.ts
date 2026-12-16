import { captureLocalScreenshot } from "./browser-screenshots";
import {test,expect} from "@playwright/test";
import {layoutSnapshot} from "./layout";
import {createHmac} from "node:crypto";
import {resolve} from "node:path";

// Hold fixture factors only in memory; no live enrollment, browser storage, URLs or traces.
function authenticatorCode() {
  const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
  const bits = [...process.env.OTM_E2E_SEED!]
    .map((character) =>
      alphabet.indexOf(character).toString(2).padStart(5, "0"),
    )
    .join("");
  const key = Buffer.from(
    bits.match(/.{8}/g)!.map((byte) => parseInt(byte, 2)),
  );
  const counter = Buffer.alloc(8);
  counter.writeBigUInt64BE(BigInt(Math.floor(Date.now() / 30000)));
  const digest = createHmac("sha1", key).update(counter).digest();
  const offset = digest[19] & 15;
  return ((digest.readUInt32BE(offset) & 0x7fffffff) % 1000000)
    .toString()
    .padStart(6, "0");
}

// Real admission and native-worker progress prove the persisted phases across page reloads.
test("rotate a managed signing key through the independent native worker",async({page})=>{
  // Allow the deliberate 300-second first-proof pause plus native worker and browser overhead.
  test.setTimeout(360_000);
  const errors:string[]=[];page.on("pageerror",error=>errors.push(error.name));
  await page.goto("/login");
  await page.getByLabel("Password",{exact:true}).fill(process.env.OTM_E2E_PASSWORD!);
  await page.getByLabel("Authenticator code",{exact:true}).fill(authenticatorCode());
  await page.getByRole("button",{name:"Sign in",exact:true}).click();
  await expect(page.getByRole("heading",{name:"Tenancies",exact:true})).toBeVisible();
  // Both daily directories center shortcuts against search and preserve their narrow stacked layout.
  for(const path of ["tenancies","organization"]){
    await page.goto("/"+path);
    const toolbar=page.locator(".directory-toolbar");
    await expect(toolbar.getByRole("searchbox")).toBeVisible();
    for(const width of [1280,900,390,320]){
      await page.setViewportSize({width,height:900});
      expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
      await toolbar.scrollIntoViewIfNeeded();
      if(width===1280){
        // Named targets preserve each control's meaning without depending on DOM order.
        const layout=await layoutSnapshot(page,{search:toolbar.getByRole("searchbox"),checkbox:toolbar.locator(".directory-filter"),link:toolbar.getByRole("link")});
        expect(Object.keys(layout.boxes)).toHaveLength(3);
        const {search,checkbox,link}=layout.boxes;
        expect(Math.abs(search.y+search.height/2-link.y-link.height/2),JSON.stringify(layout)).toBeLessThan(2);
        expect(Math.abs(search.y+search.height/2-checkbox.y-checkbox.height/2),JSON.stringify(layout)).toBeLessThan(2);
      }
      await captureLocalScreenshot(page, {path:resolve(".local-dev/browser",`directory-${path}-${width}.png`),fullPage:true});
    }
  }
  await page.setViewportSize({width:1280,height:900});
  const id=process.env.OTM_E2E_TENANCY_ID!;
  await page.goto("/tenancies/"+id);
  const region=page.getByRole("region",{name:"Automatic key rotation"});
  await expect(region.getByText("Next rotation scheduled",{exact:true})).toBeVisible();
  await expect(region.getByText(/Current key: generation 1/)).toBeVisible();
  await region.getByRole("link",{name:"View scheduled rotation",exact:true}).click();
  await expect(page.getByText(/Scheduled start \(UTC\):/)).toBeVisible();
  await expect(page.getByText(/not paused while it waits/)).toBeVisible();
  for(const width of [1280,320]){
    await page.setViewportSize({width,height:900});
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
    await captureLocalScreenshot(page, {path:resolve(".local-dev/browser",`signing-scheduled-operation-${width}.png`),fullPage:true});
  }
  await page.getByRole("link",{name:"← Back to tenancy",exact:true}).click();
  for(const width of [1280,900,390,320]){
    await page.setViewportSize({width,height:900});
    await region.scrollIntoViewIfNeeded();
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
    await captureLocalScreenshot(page, {path:resolve(".local-dev/browser",`signing-key-panel-${width}.png`),fullPage:true});
    await region.getByRole("button",{name:"Rotate key",exact:true}).click();
    const dialog=page.getByRole("dialog");
    await expect(dialog.getByRole("checkbox")).not.toBeChecked();
    await expect(dialog.getByRole("button",{name:"Rotate now",exact:true})).toBeDisabled();
    await captureLocalScreenshot(page, {path:resolve(".local-dev/browser",`signing-key-dialog-${width}.png`)});
    await dialog.getByRole("button",{name:"Cancel",exact:true}).scrollIntoViewIfNeeded();
    await captureLocalScreenshot(page, {path:resolve(".local-dev/browser",`signing-key-actions-${width}.png`)});
    await dialog.getByRole("button",{name:"Cancel",exact:true}).click();
  }
  await page.setViewportSize({width:1280,height:900});
  await region.getByRole("button",{name:"Rotate key",exact:true}).click();
  const dialog=page.getByRole("dialog");
  await dialog.getByRole("checkbox").check();
  const accepted=page.waitForResponse(response=>response.url().endsWith("/signing-key-rotation")&&response.request().method()==="POST");
  await dialog.getByRole("button",{name:"Rotate now",exact:true}).click();
  const response=await accepted;expect(response.status()).toBe(202);const receipt=await response.json();
  await expect.poll(async()=>{
    const result=await page.request.get("/api/operations/"+receipt.operation_id);
    expect(result.ok()).toBe(true);return(await result.json()).operation.state;
  },{timeout:330000}).toBe("succeeded");
  await expect(region.getByText(/Current key: generation 2/)).toBeVisible({timeout:10000});
  await page.reload();await expect(region.getByText(/Current key: generation 2/)).toBeVisible();
  await region.getByRole("link",{name:"View last completed key rotation"}).click();
  await expect(page.getByText(/Signing credential operation verified in local simulation/)).toBeVisible();
  await expect(page.getByText(/Inspection completed successfully/)).toHaveCount(0);
  await page.getByText("History",{exact:true}).click();
  await expect(page.getByRole("heading",{name:"Replacement signer verified",exact:true}).first()).toBeVisible();
  await expect(page.getByRole("heading",{name:"Key rotation completed",exact:true})).toBeVisible();
  await expect(page.getByRole("heading",{name:"Signing-key maintenance",exact:true})).toHaveCount(0);
  for(const width of [1280,320]){
    await page.setViewportSize({width,height:900});
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
    await page.getByText("History",{exact:true}).scrollIntoViewIfNeeded();
    await captureLocalScreenshot(page, {path:resolve(".local-dev/browser",`signing-history-${width}.png`),fullPage:true});
  }
  await page.setViewportSize({width:1280,height:900});
  await page.getByRole("link",{name:"← Back to tenancy",exact:true}).click();
  await expect(region.getByText(/Current key: generation 2/)).toBeVisible();
  await captureLocalScreenshot(page, {path:resolve(".local-dev/browser","signing-key-completed-1280.png"),fullPage:true});
  // Actual API filtering isolates recurring work without changing the workspace-wide action badge.
  await page.getByRole("link",{name:"Operations",exact:true}).click();
  await page.getByLabel("Operation type",{exact:true}).selectOption("configuration_check");
  await expect(page.getByRole("heading",{name:"No operations match your filters"})).toBeVisible();
  await page.getByRole("button",{name:"Clear filters",exact:true}).click();
  await expect(page.getByLabel("Operation type",{exact:true})).toHaveValue("");
  await page.getByLabel("Operation type",{exact:true}).selectOption("signing_key");
  await page.getByLabel("State",{exact:true}).selectOption("waiting");
  const operations=page.getByRole("region",{name:"Operations directory"});
  await expect(operations.locator("tbody tr")).toHaveCount(1);
  for(const width of [1280,900,390,320]){
    await page.setViewportSize({width,height:900});
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
    const searchBounds=await page.getByRole("searchbox",{name:"Search operations"}).boundingBox();
    expect(searchBounds!.width).toBeGreaterThan(200);
    await captureLocalScreenshot(page, {path:resolve(".local-dev/browser",`operation-type-filter-${width}.png`),fullPage:true});
    await page.getByLabel("Operation type",{exact:true}).click();
    await page.getByRole("option",{name:"Tenancy & organization workflows",exact:true}).scrollIntoViewIfNeeded();
    await expect(page.getByRole("option",{name:"Tenancy & organization workflows",exact:true})).toBeVisible();
    await captureLocalScreenshot(page, {path:resolve(".local-dev/browser",`operation-type-menu-${width}.png`)});
    await page.keyboard.press("Escape");
    await expect(page.getByLabel("Operation type",{exact:true})).toBeFocused();
    await page.getByLabel("State",{exact:true}).click();
    await expect(page.getByRole("option",{name:"Needs attention",exact:true})).toBeVisible();
    await captureLocalScreenshot(page, {path:resolve(".local-dev/browser",`operation-state-menu-${width}.png`)});
    await page.keyboard.press("Escape");
    await expect(page.getByLabel("State",{exact:true})).toBeFocused();
  }
  await page.setViewportSize({width:1280,height:900});
  await operations.locator("tbody tr").getByRole("link").first().click();
  await expect(page.getByText(/Scheduled start \(UTC\):/)).toBeVisible();
  await page.getByRole("link",{name:"← Back to operations",exact:true}).click();
  await expect(page.getByLabel("Operation type",{exact:true})).toHaveValue("signing_key");
  await expect(page.getByLabel("State",{exact:true})).toHaveValue("waiting");
  await page.goto("/tenancies/"+id);
  // Browser-only response fixtures inspect rare presentation states without adding app controls.
  const endpoint="**/api/tenancies/"+id+"/signing-key-rotation";
  const current=await(await page.request.get("/api/tenancies/"+id+"/signing-key-rotation")).json();
  let simulatedState="attention";
  await page.route(endpoint,async route=>{
    if(route.request().method()==="POST"){await route.fulfill({status:503,json:{code:"TEST_RESPONSE_LOST"}});return;}
    await route.fulfill({json:{...current,state:simulatedState,available:simulatedState==="attention",preview_hash:simulatedState==="attention"?current.preview_hash:null}});
  });
  await page.reload();await expect(region.getByText("Rotation needs attention",{exact:true})).toBeVisible();
  await captureLocalScreenshot(page, {path:resolve(".local-dev/browser","signing-key-attention-1280.png"),fullPage:true});
  await region.getByRole("button",{name:"Resume rotation",exact:true}).click();
  await page.getByRole("dialog").getByRole("checkbox").check();
  await page.getByRole("dialog").getByRole("button",{name:"Resume rotation",exact:true}).click();
  await expect(page.getByText(/request may have been accepted/)).toBeVisible();
  await page.getByRole("dialog").getByRole("button",{name:"Cancel",exact:true}).click();
  simulatedState="rotating";
  await region.getByRole("button",{name:"Recover request",exact:true}).click();
  await expect(page.getByRole("dialog").getByRole("checkbox")).not.toBeChecked();
  await expect(page.getByRole("dialog").getByRole("button",{name:"Retry same request",exact:true})).toBeVisible();
  for(const width of [1280,320]){
    await page.setViewportSize({width,height:900});
    await page.getByRole("dialog").getByRole("button",{name:"Retry same request",exact:true}).scrollIntoViewIfNeeded();
    await captureLocalScreenshot(page, {path:resolve(".local-dev/browser",`signing-key-uncertain-${width}.png`)});
  }
  await page.unroute(endpoint);
  // A browser-only response fixture covers the accepted OCI resume contract while the PostgreSQL
  // regression independently exercises the real queued-head projection and provider-read gate.
  let resumeAccepted=false,resumeComplete=false,resumePosts=0;
  await page.route(endpoint,async route=>{
    if(route.request().method()==="POST"){
      expect(route.request().postDataJSON().action).toBe("resume");
      resumePosts+=1;resumeAccepted=true;
      await route.fulfill({status:202,json:{operation_id:current.operation_id,state:"queued",provider_mode:"oci",accepted_at:"2026-12-03T12:00:00Z"}});
      return;
    }
    const state=!resumeAccepted?"attention":resumeComplete?"scheduled":"rotating";
    await route.fulfill({json:{...current,provider_mode:"oci",state,available:state!=="rotating",generation:current.generation+(resumeComplete?1:0)}});
  });
  await page.reload();
  await expect(region.getByText("Rotation needs attention",{exact:true})).toBeVisible();
  await region.getByRole("button",{name:"Resume rotation",exact:true}).click();
  await page.getByRole("dialog").getByRole("checkbox").check();
  await page.getByRole("dialog").getByRole("button",{name:"Resume rotation",exact:true}).click();
  await expect(region.getByText("Rotation in progress",{exact:true})).toBeVisible();
  await expect(region.getByRole("button",{name:"Resume rotation",exact:true})).toHaveCount(0);
  for(const width of [1280,390,320]){
    await page.setViewportSize({width,height:900});
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
    await captureLocalScreenshot(page, {path:resolve(".local-dev/browser",`signing-resume-progress-${width}.png`),fullPage:true});
  }
  resumeComplete=true;
  await expect(region.getByText(new RegExp(`Current key: generation ${current.generation+1}`))).toBeVisible({timeout:10000});
  await expect(region.getByText("Next rotation scheduled",{exact:true})).toBeVisible();
  await expect(region.getByText("Rotation needs attention",{exact:true})).toHaveCount(0);
  expect(resumePosts).toBe(1);
  await page.unroute(endpoint);
  expect(errors).toEqual([]);
});

// Scrolling between independent reads must not create false alignment failures or hide genuine offsets.
test("layout comparisons use one viewport snapshot",async({page})=>{
  await page.setContent('<main style="height:3000px;padding-top:1000px"><div style="display:grid;grid-template-columns:1fr 1fr"><div data-fact>Identity record</div><div data-fact>Presence</div></div></main>');
  const facts=page.locator("[data-fact]");
  const before=await facts.nth(0).boundingBox();
  await page.evaluate(()=>scrollTo(0,800));
  const after=await facts.nth(1).boundingBox();
  expect(Math.abs(before!.y-after!.y)).toBeGreaterThan(100);
  const aligned=await layoutSnapshot(page,{identity:facts.nth(0),presence:facts.nth(1)});
  expect(Object.keys(aligned.boxes)).toHaveLength(2);
  expect(Math.abs(aligned.boxes.identity.y-aligned.boxes.presence.y)).toBeLessThan(2);
  expect(aligned.scrollY).toBe(800);
  await facts.nth(1).evaluate(element=>{(element as HTMLElement).style.transform="translateY(4px)";});
  const misaligned=await layoutSnapshot(page,{identity:facts.nth(0),presence:facts.nth(1)});
  expect(Math.abs(misaligned.boxes.identity.y-misaligned.boxes.presence.y)).toBe(4);
  // A reordered DOM must not swap the semantic identities attached to the numeric rectangles.
  await facts.nth(1).evaluate(element=>element.parentElement!.prepend(element));
  const reordered=await layoutSnapshot(page,{presence:page.getByText("Presence",{exact:true}),identity:page.getByText("Identity record",{exact:true})});
  expect(reordered.boxes.presence.y-reordered.boxes.identity.y).toBe(4);
  await expect(layoutSnapshot(page,{ambiguous:facts})).rejects.toThrow(/strict mode violation/);
  await facts.evaluateAll(elements=>elements.forEach(element=>{(element as HTMLElement).style.display="none";}));
  await expect(layoutSnapshot(page,{identity:facts.nth(0),presence:facts.nth(1)})).rejects.toThrow("Layout target is not rendered");
});
