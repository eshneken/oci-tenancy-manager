import {expect,test} from "@playwright/test";

const id="11111111-1111-4111-8111-111111111111";
const replacement="22222222-2222-4222-8222-222222222222";
const configuration="33333333-3333-4333-8333-333333333333";
const presence="44444444-4444-4444-8444-444444444444";
const time="2026-12-08T12:00:00Z";
const originalUser="ocid1.user.oc1..syntheticautomation";
const replacementUser="ocid1.user.oc1..syntheticreplacement";
const tenantPath="/api/tenancies/"+id;
const accepted={state:"queued",provider_mode:"oci",accepted_at:time};

// Exercise the native dialog and its two scoped commands without contacting a real OCI workspace.
test("automation replacement closes the dialog and starts both read-only checks",async({page})=>{
  const requests:{path:string; body:unknown}[]=[];
  const pageErrors:string[]=[];
  page.on("pageerror",error=>pageErrors.push(error.message));
  let replacementVerified=false;
  let allowCompletion=false;
  let userChecked=false;
  let configurationRead=false;
  await page.route("**/api/**",async route=>{
    const request=route.request(),path=new URL(request.url()).pathname;
    if(request.method()==="POST"&&path!=="/api/session/activity"){
      requests.push({path,body:request.postDataJSON()});
      if(path===tenantPath+"/automation-recovery")return route.fulfill({status:202,json:{...accepted,operation_id:replacement}});
      if(path===tenantPath+"/required-users/check"){
        userChecked=true;
        return route.fulfill({status:202,json:{...accepted,operation_id:presence}});
      }
      if(path==="/api/configuration/checks")return route.fulfill({status:202,json:{...accepted,operation_id:configuration}});
      return route.fulfill({status:404,json:{}});
    }
    let json:unknown={items:[],total:0,page:1,pages:1,page_size:10};
    if(path==="/api/session"||path==="/api/session/activity")json={display_name:"Synthetic operator",workspace_id:"synthetic",expires_at:"2099-01-01T00:00:00Z"};
    else if(path==="/api/branding")json={display_name:"Synthetic Atlas",logo_url:null,icon_url:null};
    else if(path==="/api/email-policy")json={environment:"local",redirected:false};
    else if(path==="/api/configuration/updates/preview")json={baseline:null,blockers:[],ready_count:0};
    else if(path===tenantPath)json={tenancy:{id,name:"Synthetic OCI child",created_at:time,
      tenancy_ocid:"ocid1.tenancy.oc1..synthetic",home_region:"us-ashburn-1",provider_mode:"oci",
      status:"active",kind:"individual",origin:"create",member_count:0,cleanup_count:0},memberships:[],people:[],compartment_parents:[]};
    else if(path===tenantPath+"/required-users")json={tenancy_id:id,tenancy_status:"active",provider_mode:"oci",check_available:true,
      users:["automation","recovery"].map(purpose=>({purpose,identity_state:"recorded",identity:{
        user_name:"otm-"+purpose,user_ocid:purpose==="automation"?(userChecked?replacementUser:originalUser):"ocid1.user.oc1..syntheticrecovery",
        domain_ocid:"ocid1.domain.oc1..synthetic",scim_resource_id:"synthetic-"+purpose,recorded_at:time,source_operation_id:id,
      },presence:{state:purpose==="automation"&&!userChecked?"missing":"present"}}))};
    else if(path===tenantPath+"/automation-recovery")json={tenancy_id:id,tenancy_name:"Synthetic OCI child",
      user_name:"otm-automation",user_ocid:originalUser,public_key:"TEST PUBLIC KEY",fingerprint:"synthetic",preview_hash:"a".repeat(64)};
    else if(path==="/api/operations/"+replacement){
      replacementVerified=allowCompletion;
      json={operation:{state:replacementVerified?"succeeded":"running"},steps:[],events:[]};
    }
    else if(path==="/api/operations/"+configuration){
      configurationRead=true;
      json={operation:{state:"succeeded"},steps:[],events:[]};
    }
    return route.fulfill({json});
  });
  await page.goto("/tenancies/"+id);
  await expect(page.getByRole("heading",{name:"Required users"})).toBeVisible();
  await page.getByRole("button",{name:"Replace automation account"}).click();
  const dialog=page.getByRole("dialog",{name:"Replace automation account"});
  await dialog.getByLabel("New user OCID").fill(replacementUser);
  await dialog.getByRole("checkbox").check();
  await dialog.getByRole("button",{name:"Verify replacement"}).click();
  await expect(dialog.getByText("Verifying the replacement account…")).toBeVisible();
  expect(requests.map(record=>record.path)).toEqual([tenantPath+"/automation-recovery"]);
  allowCompletion=true;
  await expect(dialog).toBeHidden();
  await expect(page.getByRole("heading",{name:"Required users"})).toBeFocused();
  await expect.poll(()=>configurationRead).toBe(true);
  expect(replacementVerified).toBe(true);
  expect(requests.filter(record=>record.path===tenantPath+"/required-users/check")).toHaveLength(1);
  expect(requests.filter(record=>record.path==="/api/configuration/checks")).toEqual([
    {path:"/api/configuration/checks",body:{tenancy_id:id,client_request_key:replacement}},
  ]);
  expect(pageErrors).toEqual([]);
});
