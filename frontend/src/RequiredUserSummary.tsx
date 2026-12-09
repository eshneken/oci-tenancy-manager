import type { RequiredUsersSummary, TenancyView } from "./contracts";
import { automationAccessIssue } from "./AutomationAccessRepair";
import { followLink } from "./navigation";

const names = {not_checked:"Not checked",present:"2/2 present",missing:"Missing",unavailable:"Unable to verify",stale:"Check out of date"};
const individual = {not_checked:"Not checked",present:"Present",missing:"Missing",unknown:"Unable to verify"};
const keyWarnings = {stale:"Signing keys: Check out of date",unavailable:"Signing keys: Unable to verify",no_active:"Signing keys: No active key",overdue:"Signing keys: Overdue"};

// One compact link exposes existence results without implying permission or credential health.
export function RequiredUserSummary({id,name,status,summary,providerMode,navigate}:{
  id:string;name:string;status:string;summary?:RequiredUsersSummary;providerMode?:TenancyView["provider_mode"];navigate:(path:string)=>void;
}) {
  if(status!=="active")return null;
  // Missing wire facts cannot render a positive label, even from an older incompatible response.
  const supplied=summary?.state??"not_checked";
  const fresh=[summary?.automation,summary?.recovery].filter(user=>user&&!user.stale&&user.checked_at&&user.operation_id);
  const state=(supplied==="present"&&(fresh.length!==2||fresh.some(user=>user?.state!=="present"))) ||
    (supplied==="missing"&&!fresh.some(user=>user?.state==="missing"))?"unavailable":supplied;
  const tenancyHref="/tenancies/"+encodeURIComponent(id);
  const href=tenancyHref+"#required-users", keysHref=tenancyHref+"#automation-keys";
  const descriptionId="required-users-summary-"+id;
  const facts=(["automation","recovery"] as const).map(purpose=>{
    const user=summary?.[purpose];
    const label=user?.stale?"Check out of date (last result: "+individual[user.state??"not_checked"]+")":individual[user?.state??"not_checked"];
    const at=user?.checked_at?" · "+new Date(user.checked_at).toLocaleString("en-US",{timeZone:"UTC",timeZoneName:"short"}):"";
    return (purpose==="automation"?"Automation":"Recovery")+": "+label+at;
  });
  const live=providerMode==="oci";
  const source=live?"OCI user presence does not establish permissions.":"Presence is simulated locally and does not establish permissions.";
  const description=[...facts,...(state==="unavailable"?["A current qualified result is unavailable."]:[]),source+" Review administrator assignments on the tenancy page.",...(summary?.checking?["A new check is running; previous results retain their original dates."]:[])].join("\n");
  const policy=summary?.recovery_console;
  const policyStatus=policy?.state==="drift"?"drift":policy?.state==="stale"?"out of date":
    live&&policy?.state==="unknown"&&policy.checked_at&&policy.operation_id?"unable to verify":null;
  const keyIssue=summary?.automation_key_issue;
  const accessIssue=live&&automationAccessIssue(summary?.automation,summary?.administrator_access,keyIssue==="no_active");
  return <span className="required-users-inventory">
    <a className={"badge required-users-inventory-link "+(state==="present"?"active":state==="missing"?"presence-missing":state==="stale"?"review-open":"required-user-state")}
      href={href} title={description} aria-label={`Users: ${names[state]} for ${name}`}
      aria-describedby={descriptionId} onClick={event=>followLink(event,href,navigate)}>Users: {names[state]}</a>
    {accessIssue&&<a className="badge presence-missing" href={href} aria-label={`${accessIssue} for ${name}`} onClick={event=>followLink(event,href,navigate)}>{accessIssue}</a>}
    {policyStatus&&<a className={"badge " + (policyStatus==="drift"?"presence-missing":"review-open")} href={href}
        aria-label={`Recovery policy ${policyStatus} for ${name}`}
        onClick={event=>followLink(event,href,navigate)}>Recovery policy {policyStatus}</a>}
    {(["automation","recovery"] as const).map(purpose=>{
      if(purpose==="automation"&&accessIssue==="Automation assignments missing")return null;
      const access=purpose==="automation"?summary?.administrator_access:summary?.recovery_administrator_access;
      const label=purpose==="automation"?"Automation":"Recovery";
      const assignments=[access?.group,access?.domain_role];
      const assignmentStatus=access?.stale?"out of date":assignments.includes("missing")?"missing":
        live&&access?.checked_at&&access.operation_id&&assignments.includes("unknown")?"unable to verify":null;
      return assignmentStatus?<a key={purpose} className={"badge "+(assignmentStatus==="missing"?"presence-missing":"review-open")} href={href} aria-label={`${label} assignments ${assignmentStatus} for ${name}`} onClick={event=>followLink(event,href,navigate)}>{label} assignments {assignmentStatus}</a>:null;
    })}
    {keyIssue&&accessIssue!=="Automation signing key missing"&&<a className={"badge "+(["no_active","overdue"].includes(keyIssue)?"presence-missing":"review-open")}
      href={keysHref} aria-label={`${keyWarnings[keyIssue]} for ${name}`}
      onClick={event=>followLink(event,keysHref,navigate)}>{keyWarnings[keyIssue]}</a>}
    {summary?.checking&&<span className="muted">Checking…</span>}
    <span className="sr-only" id={descriptionId}>{description}</span>
  </span>;
}
