import {useEffect,useId,useRef,useState} from "react";
import {useQuery} from "@tanstack/react-query";
import {api,ApiError} from "./api";
import type {AdministratorAccessView,AutomationRecoveryPreview,UserPresenceView} from "./contracts";

// Keep dashboard alerts and repair eligibility tied to the same qualified observations.
export function automationAccessIssue(presence?:UserPresenceView, access?:AdministratorAccessView, noActiveKey=false) {
  if(!presence?.stale && presence?.state==="missing")return "Automation account missing";
  if(noActiveKey)return "Automation signing key missing";
  if(!access?.stale && [access?.group,access?.domain_role].includes("missing"))return "Automation assignments missing";
  if(!presence?.stale && presence?.checked_at && presence.state==="unknown")return "Automation access unable to verify";
  return null;
}

// Verify the OCI account replacement before requesting the dependent checks.
export function AutomationAccessRepair({tenancyId,disabled,expired,recheck}:{
  tenancyId:string;disabled:boolean;expired:()=>void;recheck:(replacementId:string)=>void;
}) {
  const title=useId();
  const dialog=useRef<HTMLDialogElement>(null);
  const heading=useRef<HTMLHeadingElement>(null);
  const request=useRef<AbortController|null>(null);
  const requestKey=useRef<string|undefined>(undefined);
  const settled=useRef<string|undefined>(undefined);
  const [preview,setPreview]=useState<AutomationRecoveryPreview>();
  const [busy,setBusy]=useState(false);
  const [confirmed,setConfirmed]=useState(false);
  const [candidate,setCandidate]=useState("");
  const [operationId,setOperationId]=useState<string>();
  const [feedback,setFeedback]=useState("");
  const progress=useQuery({
    queryKey:["operations","automation-replacement",operationId],
    enabled:Boolean(operationId),
    queryFn:({signal})=>api.operation(operationId!,signal),
    refetchInterval:query=>["queued","running","waiting"].includes(query.state.data?.operation.state??"queued")?1000:false,
    retry:false,
  });
  useEffect(()=>()=>request.current?.abort(),[]);
  useEffect(()=>{
    if(progress.error instanceof ApiError && [401,403].includes(progress.error.status))expired();
  },[progress.error,expired]);
  useEffect(()=>{
    const state=progress.data?.operation.state;
    if(!operationId || settled.current===operationId || !state || ["queued","running","waiting"].includes(state))return;
    if(state==="needs_attention"){
      setFeedback("This replacement needs review. Open its operation before trying again.");
      return;
    }
    settled.current=operationId;
    setOperationId(undefined);
    requestKey.current=undefined;
    if(state==="succeeded"){
      close();
      document.getElementById("required-users-title")?.focus();
      recheck(operationId);
    }else{
      setFeedback("Atlas could not verify the replacement. Check the new OCID, key fingerprint, and administrator assignments in OCI, then try again.");
    }
  },[operationId,progress.data,recheck]);

  // Dismiss only the local review. A queued request stays visible until it reaches a result.
  function close(){
    request.current?.abort();
    dialog.current?.close();
    setPreview(undefined);
    setBusy(false);
    setConfirmed(false);
    setCandidate("");
    setFeedback("");
    requestKey.current=undefined;
  }

  // Load the existing public key before the operator starts changing the registered account.
  async function open(){
    dialog.current?.showModal();
    heading.current?.focus();
    const controller=new AbortController();
    request.current=controller;
    setBusy(true);
    try {
      const next=await api.automationRecoveryPreview(tenancyId,controller.signal);
      if(!controller.signal.aborted && next.tenancy_id===tenancyId)setPreview(next);
    } catch(error){
      if(controller.signal.aborted)return;
      if(error instanceof ApiError && [401,403].includes(error.status)){close();expired();}
      else setFeedback("Replacement is unavailable. Check for a pending signing-key operation before changing the account.");
    } finally {
      if(!controller.signal.aborted)setBusy(false);
    }
  }

  const newUser=candidate.trim();
  const valid=Boolean(preview && newUser!==preview.user_ocid && /^ocid1\.user\.oc1\.[a-z0-9-]*\.[a-z0-9]+$/.test(newUser));
  const pending=busy||Boolean(operationId);
  // A stable request key resolves uncertain delivery without repeating a completed cutover.
  async function verify(){
    if(!preview || !confirmed || !valid || pending || disabled)return;
    const controller=new AbortController();
    request.current=controller;
    requestKey.current??=crypto.randomUUID();
    setBusy(true);
    setFeedback("");
    try {
      const result=await api.verifyAutomationRecovery(tenancyId,{
        preview_hash:preview.preview_hash,user_ocid:newUser,acknowledged:true,client_request_key:requestKey.current,
      },controller.signal);
      if(controller.signal.aborted)return;
      if(!result.operation_id)throw new Error("Replacement receipt unavailable");
      setOperationId(result.operation_id);
    } catch(error){
      if(controller.signal.aborted)return;
      if(error instanceof ApiError && [401,403].includes(error.status)){close();expired();}
      else if(error instanceof ApiError && error.status===409){
        setPreview(undefined);
        setFeedback("The recovery details changed. Close this dialog and open it again.");
      } else setFeedback("Unable to confirm the request. Try again with the same OCID.");
    } finally {
      if(!controller.signal.aborted)setBusy(false);
    }
  }

  return <>
    <button type="button" className="button secondary recovery-network-repair-launch" disabled={disabled} onClick={()=>void open()}>Replace automation account</button>
    <dialog ref={dialog} className="workflow-dialog" aria-labelledby={title} onCancel={event=>{event.preventDefault();if(!pending)close();}}>
      <h2 id={title} ref={heading} tabIndex={-1}>Replace automation account</h2>
      {busy&&!preview&&<p role="status">Loading the registered public key…</p>}
      {preview&&<>
        <p>Sign in to <strong>{preview.tenancy_name}</strong> as <code>otm-recovery</code> from an approved network and open the Default identity domain.</p>
        <ol>
          <li>If <code>{preview.user_name}</code> still exists, match its OCID to <code className="automation-recovery-ocid">{preview.user_ocid}</code>, then delete that account. Stop if its OCID differs.</li>
          <li>Create a local user. Clear <strong>Use the email address as the username</strong> and enter <code>{preview.user_name}</code> in <strong>Username</strong>. Use <strong>OTM Application Automation</strong> as the display name.</li>
          <li>After creating the user, open <strong>Edit user capabilities</strong>, leave <strong>API keys</strong> enabled, and clear the other capabilities.</li>
          <li>Add the new user to <strong>Administrators</strong> and directly assign <strong>Identity Domain Administrator</strong>. Check that the root <strong>Tenant Admin Policy</strong> grants <code>Allow group Administrators to manage all-resources in tenancy</code>.</li>
          <li>In the new account’s API keys, choose <strong>Add API key</strong>, then <strong>Paste a public key</strong>, and paste the key below. Compare the fingerprint.</li>
          <li>Enter the new user OCID and select <strong>Verify replacement</strong>. After Atlas refreshes the user checks, use <strong>Rotate key</strong> under Automation signing keys.</li>
        </ol>
        <label htmlFor={title+"-key"}>Existing public key</label>
        <textarea id={title+"-key"} className="automation-recovery-key" rows={6} readOnly value={preview.public_key}/>
        <p>Fingerprint <code className="automation-recovery-ocid">{preview.fingerprint}</code></p>
        <label htmlFor={title+"-ocid"}>New user OCID</label>
        <input id={title+"-ocid"} type="text" value={candidate} disabled={pending} onChange={event=>{setCandidate(event.target.value);setConfirmed(false);requestKey.current=undefined;}}/>
        <label className="workflow-check"><input type="checkbox" checked={confirmed} disabled={pending} onChange={event=>setConfirmed(event.target.checked)}/>I recreated the automation account and restored its OCI access.</label>
      </>}
      {operationId&&progress.data?.operation.state!=="needs_attention"&&<p role="status">Verifying the replacement account…</p>}
      {operationId&&progress.data?.operation.state==="needs_attention"&&<p><a href={`/operations/${encodeURIComponent(operationId)}`}>View operation</a></p>}
      {operationId&&progress.isError&&<p className="alert" role="alert">Unable to load verification status. <button type="button" className="text-link" onClick={()=>void progress.refetch()}>Retry status check</button></p>}
      {feedback&&<p className="alert" role="alert">{feedback}</p>}
      <div className="dialog-actions">
        <button type="button" className="button secondary" disabled={pending} onClick={close}>{preview?"Cancel":"Close"}</button>
        {preview&&<button type="button" className="button primary" disabled={!confirmed||!valid||pending||disabled} onClick={()=>void verify()}>Verify replacement</button>}
      </div>
    </dialog>
  </>;
}
