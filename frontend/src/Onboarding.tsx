import {BootstrapHandoff} from "./BootstrapHandoff";
import {adoptionChoice,ImportMembers} from "./ImportMembers";
import { EmailContactSummary } from "./EmailContacts";
import { useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, ApiError } from "./api";
import { refreshOrganization } from "./PersonActions";
import { baselineHref } from "./baselineNavigation";
import { followLink } from "./navigation";
import type { OnboardingCommand, OnboardingHandoff } from "./contracts";

const phaseLabels = {
  preparing: "Preparing setup",
  handoff: "Administrator action required",
  review: "Ready for your review",
  configuring: "Setting up access",
  complete: "Local setup verified",
  blocked: "Setup needs attention",
  cancelled: "Setup cancelled",
};

// Keep onboarding's current action near the tenancy while Operations retains its durable history.
export function Onboarding({
  operationId,
  expired,
  navigate,
  showTenancyLink = true,
}: {
  showTenancyLink?: boolean;
  operationId: string;
  expired: () => void;
  navigate: (path: string) => void;
}) {
  const client = useQueryClient();
  const result = useQuery({
    queryKey: ["onboarding", operationId],
    queryFn: ({ signal }) => api.onboarding(operationId, signal),
    retry: false,
    // Observe active work quickly and keep paused OCI controls current across administrator sessions.
    refetchInterval: ({state:{data:view}}) => {
      if(!view)return false;
      if(["queued","running"].includes(view.state) || view.state==="waiting" && (view.phase==="configuring" || view.machine_wait))return 1500;
      if(view.provider_mode==="oci" && (view.state==="needs_attention" || view.state==="waiting" && ["handoff","review"].includes(view.phase)))return 5000;
      return false;
    },
  });
  const data = result.data;
  const [handoff, setHandoff] = useState<OnboardingHandoff>({
    tenancy_ocid: "",
    bootstrap_user_ocid: "",
    activation_user_ocid: null,
  });
  const [confirmed, setConfirmed] = useState(false);
  const [importMembers,setImportMembers]=useState<Record<string,string>>({});
  const [importConfirmed,setImportConfirmed]=useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const key = useRef(crypto.randomUUID());
  const controller = useRef<AbortController | null>(null);
  const retryCommand = useRef<OnboardingCommand | null>(null);
  const authorityNotice = useRef<HTMLParagraphElement>(null);
  const lastSetupFocus = useRef<HTMLElement | null>(null);
  useEffect(() => { setBusy(false); return () => controller.current?.abort(); }, [operationId]);
  // Restore keyboard focus only when an authority change removed the focused control.
  useEffect(() => {
    if(data?.can_act===false && lastSetupFocus.current && !lastSetupFocus.current.isConnected && document.activeElement===document.body)
      authorityNotice.current?.focus();
  },[data?.can_act]);
  useEffect(() => {
    if (
      result.error instanceof ApiError &&
      [401, 403].includes(result.error.status)
    )
      expired();
  }, [result.error, expired]);
  useEffect(() => {
    if (!data) return;
    setHandoff(
      data.submitted_handoff ?? {
        tenancy_ocid: data.origin === "import" ? data.created_tenancy_ocid ?? data.suggested_handoff?.tenancy_ocid ?? "" : data.created_tenancy_ocid ?? "",
        bootstrap_user_ocid: "",
        activation_user_ocid: null,
      },
    );
    setConfirmed(false);
    setImportMembers({});setImportConfirmed(false);
    key.current = crypto.randomUUID();
    retryCommand.current = null;
  }, [operationId, Boolean(data), data?.created_tenancy_ocid,
      data?.suggested_handoff?.tenancy_ocid, data?.submitted_handoff?.tenancy_ocid,
      data?.submitted_handoff?.bootstrap_user_ocid, data?.submitted_handoff?.activation_user_ocid]);

  // A changed review target requires fresh consent; ordinary polling preserves unsent handoff IDs.
  useEffect(() => {
    setConfirmed(false); setImportConfirmed(false); setImportMembers({});
  }, [operationId, data?.phase, data?.baseline?.id, data?.discovery?.tenancy_ocid,
      data?.discovery?.bootstrap_user_ocid, data?.discovery?.activation_user_ocid,
      data?.import_review?.inventory_hash, data?.provider_mode,
      data?.available_actions.includes("start_setup"), data?.available_actions.includes("finalize_setup")]);

  // Refresh operation controls when eligibility changes without a state or phase transition.
  useEffect(() => {
    if (!data) return;
    void client.invalidateQueries({
      queryKey: ["operations", "detail", operationId],
    });
    if (data.phase === "complete") void refreshOrganization(client);
    else void client.invalidateQueries({ queryKey: ["operations", "list"] });
  }, [client, operationId, data?.state, data?.phase, data?.machine_wait, data?.can_act]);

  // A changed form starts a new command; an unchanged transport retry reuses its request key.
  function edited() {
    key.current = crypto.randomUUID();
    retryCommand.current = null;
    setError("");
  }

  // Server revision and available actions guard double clicks and stale handoff/cleanup previews.
  async function submit(action: OnboardingCommand["action"]) {
    if (!data) return;
    if(["start_setup","finalize_setup"].includes(action) && (!confirmed || data.import_review && !adoptionChoice(data.import_review,importMembers,importConfirmed))) return;
    setBusy(true);
    setError("");
    controller.current = new AbortController();
    const signal = controller.current.signal;
    try {
      if (retryCommand.current && retryCommand.current.action !== action) {
        key.current = crypto.randomUUID(); retryCommand.current = null;
      }
      const command: OnboardingCommand = retryCommand.current ?? {
          client_request_key: key.current,
          revision: data.revision,
          action,
          ...(action === "verify_handoff"
            ? { handoff: data.origin === "import"
                ? { ...handoff, tenancy_ocid: data.created_tenancy_ocid ?? data.suggested_handoff?.tenancy_ocid ?? "", activation_user_ocid: null }
                : handoff }
            : ["start_setup","finalize_setup"].includes(action) ? {confirm_cleanup: confirmed,
                ...(data.import_review?{import_adoption:adoptionChoice(data.import_review,importMembers,importConfirmed)!}:{})
              } : {}),
        };
      retryCommand.current = command;
      await api.onboardingAction(operationId, command, signal);
      if (signal.aborted) return;
      retryCommand.current = null; key.current = crypto.randomUUID();
      await result.refetch();
      await refreshOrganization(client);
    } catch (failure) {
      if (signal.aborted) return;
      if (failure instanceof ApiError && failure.status === 409) {
        retryCommand.current = null; key.current = crypto.randomUUID();
        setError(data.import_review ? "Setup changed. If existing access changed, choose Refresh existing users, then review the mappings and both confirmations again." : "Setup changed. Refresh setup, review the current details, then retry. Your entered user OCIDs are preserved.");
      } else if (failure instanceof ApiError && [401, 403].includes(failure.status))
        expired();
      else
        setError(
          data.import_review
            ? "Setup could not be confirmed. Retry unchanged inputs to recover this request. If existing access changed, choose Refresh existing users, then review the mappings and both confirmations again."
            : "Setup could not be confirmed. Retry unchanged inputs to recover this request, or refresh the setup before making a new choice.",
        );
    } finally {
      if (!signal.aborted) setBusy(false);
    }
  }

  if (result.isPending) return <p role="status">Loading tenancy setup…</p>;
  if (!data || result.isError)
    return (
      <section className="operation-panel">
        <p role="alert">Unable to load tenancy setup.</p>
        <button
          className="button secondary"
          onClick={() => { edited(); void result.refetch(); }}
        >
          Refresh setup
        </button>
      </section>
    );
  const simulated = data.provider_mode !== "oci";
  const targetTenancy = data.origin === "import" ? data.created_tenancy_ocid ?? data.suggested_handoff?.tenancy_ocid ?? ""
    : !simulated ? data.created_tenancy_ocid ?? "" : handoff.tenancy_ocid;
  const fixedTenancy = data.origin === "import" || !simulated;
  const verifying = data.available_actions.includes("verify_handoff");
  const finalizing = data.available_actions.includes("finalize_setup");
  const reviewing = data.available_actions.includes("start_setup") || finalizing;
  const preflightHeld = !simulated && data.issue_code === "OCI_CREATION_PREFLIGHT_BLOCKED";
  const finalizationPending = !simulated && data.issue_code === "OCI_RECOVERY_PILOT_REQUIRED"
    && data.available_actions.length === 0;
  const finalizationReview = !simulated && data.issue_code === "OCI_FINALIZATION_REVIEW_REQUIRED";
  const requestedFacts = <dl className="operation-facts">
    <div><dt>Requested tenancy name</dt><dd>{data.requested_name ?? "Not recorded"}</dd></div>
    <div><dt>Requested home region</dt><dd>{data.requested_home_region ?? "Not recorded"}</dd></div>
  </dl>;
  return (
    <section
      className="operation-panel onboarding-panel"
      aria-labelledby="onboarding-title"
      onFocusCapture={event=>{lastSetupFocus.current=event.target;}}
    >
      <div className="page-heading">
        <div>
          <span className="eyebrow">
            {data.origin === "create" ? "NEW TENANCY" : "IMPORT TENANCY"}
          </span>
          <h2 id="onboarding-title" aria-live="polite" aria-atomic="true">
            {!simulated && data.machine_wait ? "Waiting for OCI" : preflightHeld ? "Creation needs attention" : finalizing ? "Ready to finalize setup" : finalizationPending || finalizationReview ? "Awaiting finalization" : data.issue_code === "OCI_SETUP_QUALIFICATION_REQUIRED" ? "Setup paused" : !simulated && data.phase === "complete" ? "Setup verified" : phaseLabels[data.phase]}
          </h2>
          <p>
            Owner: {data.owner_name} · Initiated by:{" "}
            {data.administrator_name}
          </p>
        </div>
        <button
          className="button secondary"
          disabled={busy || result.isFetching}
          onClick={() => { edited(); void result.refetch(); }}
        >
          Refresh setup
        </button>
      </div>
      <p className="notice">{data.baseline ? <>Selected baseline: <a href={baselineHref(data.baseline.id,location.pathname+(location.pathname.startsWith("/operations/")?location.search:""))} onClick={event=>followLink(event,baselineHref(data.baseline!.id,location.pathname+(location.pathname.startsWith("/operations/")?location.search:"")),navigate)}>Version {data.baseline.version_number}</a> · {simulated ? "simulated" : "OCI baseline"}. Retained through activation and retries.</> : "This older operation has no selected baseline. No version has been attached retroactively."}</p>
      {simulated && <p className="notice"><strong>Local simulation.</strong> Bootstrap keys are prepared locally. OCI activation,
        accounts and configuration changes are simulated. Use simulated handoff for this local review.</p>}
      {data.machine_wait && <p role="status">Waiting for OCI tenancy setup and registration. This page refreshes automatically. Do not submit another creation request.</p>}
      {!preflightHeld && data.available_actions.includes("retry_oci") && <button className="button secondary" disabled={busy}
        onClick={() => void submit("retry_oci")}>{busy ? "Submitting…" : "Retry current step"}</button>}
      <details className="operator-instructions onboarding-contacts">
        <summary>Delivery and administrator contacts</summary>
        <div className="operator-instructions-body">
          <dl className="operation-facts">
            <div><dt>{data.origin === "create" ? "Activation delivery" : "Bootstrap contact"}</dt><dd>{data.email_contacts?.activation.effective_email ?? data.administrator_email ?? "Not configured"}</dd></div>
            <div><dt>Original administrator contact</dt><dd>{data.administrator_email ?? "Not configured"}</dd></div>
          </dl>
          {!simulated && <dl className="operation-facts"><div><dt>OCI account contact</dt><dd>{data.oracle_account_contact ?? "Not configured"}</dd></div></dl>}
          <EmailContactSummary contacts={data.email_contacts} activation={data.origin==="create"}/>
        </div>
      </details>
      {data.can_act === false && data.issue_code !== "OCI_SETUP_QUALIFICATION_REQUIRED" && !finalizationPending && (
        <p ref={authorityNotice} className="notice" role="status" tabIndex={-1}>
          The responsible administrator must complete the next setup action.
        </p>
      )}
      {data.issue_code && data.issue_code !== "OCI_SETUP_QUALIFICATION_REQUIRED" && (
        <p className={data.issue_code === "OCI_SETUP_QUALIFICATION_REQUIRED" || finalizationPending || finalizationReview || finalizing ? "notice" : "alert"} role={data.issue_code === "OCI_SETUP_QUALIFICATION_REQUIRED" || finalizationPending || finalizationReview || finalizing ? "status" : "alert"}>
          {finalizing ? <>Review the exact temporary accounts below and finalize setup.</> : finalizationReview ? <>The responsible administrator must review finalization before temporary access can be retired.</> : data.issue_code === "OCI_CREATION_PREFLIGHT_BLOCKED" ? <>Creation stopped before preparing a Vault credential or sending a tenancy request. Retry creation resumes this same request using its saved name, home region and baseline, and can create real OCI resources.</> : data.issue_code === "OCI_RECOVERY_PILOT_REQUIRED" ? <>Setup is paused before finalization. No action is available on this page yet. Temporary access is preserved. This tenancy remains pending.</> : data.issue_code === "OCI_HANDOFF_BLOCKED" ? <>Bootstrap access could not be verified. In this child’s Default domain, check the user OCIDs, the app-provided public key, Administrators membership and the Identity Domain Administrator role. Correct the setup, then verify this same handoff again. No new tenancy will be created.</> : simulated ? <>A required check did not pass. Temporary-account cleanup is not verified. Review the failed check below; previous verified steps are preserved.</>
            : <>A required check needs attention. Previous verified steps are preserved. Retrying the current step does not submit another child creation request.</>}
        </p>
      )}
      {preflightHeld && <>
        <p>Configured parent <code className="technical-id">{data.expected_parent_tenancy_ocid}</code></p>
        {requestedFacts}
        {data.available_actions.includes("retry_creation") && <button className="button primary" disabled={busy}
          onClick={() => void submit("retry_creation")}>{busy ? "Submitting…" : "Retry creation"}</button>}
      </>}
      {data.issue_code !== "OCI_CREATION_PREFLIGHT_BLOCKED" && (verifying || !simulated && !data.discovery && ["preparing", "handoff", "blocked"].includes(data.phase)) && (
        <>
          <p>
            Configured parent{" "}
            <code className="technical-id">
              {data.expected_parent_tenancy_ocid}
            </code>
          </p>
          {data.origin === "create" && requestedFacts}
          <BootstrapHandoff username={data.bootstrap_username} publicKey={data.public_key ?? null}
            canGenerate={data.can_act !== false && data.available_actions.includes("prepare_bootstrap_key")}
            busy={busy} generate={() => void submit("prepare_bootstrap_key")}/>
          <details className="operator-instructions">
            <summary>OCI administrator checklist</summary>
            <div className="operator-instructions-body">
              <p className="muted">
                {simulated ? <>For this local simulation, select “Use simulated handoff” below. The checklist describes the OCI handoff for the live integration.</>
                  : <>Once OCI has activated the child, complete these steps in the exact child tenancy shown here. Keep the temporary accounts until replacement access is verified and cleanup is confirmed.</>}
              </p>
              <ol className="onboarding-instructions">
                <li>
                  {data.origin === "create" ? (
                    <>
                      <strong>Activate the requested child.</strong> Open the OCI
                      email sent to the {data.email_contacts?"activation delivery address":"activation mailbox"} in Delivery and administrator contacts. Follow its
                      activation link, set your password and enroll MFA, then sign
                      in to the child tenancy. The name and home region were
                      supplied with this request; do not create another tenancy.{" "}
                      <a href="https://docs.oracle.com/en-us/iaas/Content/General/organization/child-tenancy-create.htm" target="_blank" rel="noopener noreferrer">Oracle activation guide</a>.
                    </>
                  ) : !simulated ? <strong>Sign in to the connected tenancy.</strong> : (
                    <>
                      <strong>Confirm the manual transfer is complete.</strong>{" "}
                      In the configured parent, open Governance &amp; Administration
                      → Organization Management → Tenancies and confirm this
                      tenancy is listed as a child. A tenancy created under another
                      parent needs transfer approval; an invited tenancy has a
                      different removal procedure. Follow the applicable Oracle
                      procedure before continuing.
                      <details>
                        <summary>Oracle transfer procedures</summary>
                        <ul>
                          <li><a href="https://docs.oracle.com/en-us/iaas/Content/General/organization/approve-createdchildtenancy-for-transfer.htm" target="_blank" rel="noopener noreferrer">Transfer a created child (approval uses the CLI)</a></li>
                          <li><a href="https://docs.oracle.com/en-us/iaas/Content/General/organization/link-delete.htm" target="_blank" rel="noopener noreferrer">Remove an invited child from its previous organization</a></li>
                          <li><a href="https://docs.oracle.com/en-us/iaas/Content/General/organization/sender-invitation-create.htm" target="_blank" rel="noopener noreferrer">Invite the tenancy from the new parent</a></li>
                          <li><a href="https://docs.oracle.com/en-us/iaas/Content/General/organization/recipient-invitation-accept.htm" target="_blank" rel="noopener noreferrer">Accept the invitation in the child</a></li>
                        </ul>
                      </details>
                    </>
                  )}
                </li>
                <li>
                  <strong>{!simulated ? "Compare the exact child tenancy OCID." : data.origin === "import" ? "Confirm the selected child tenancy." : "Copy the child tenancy OCID."}</strong> In the child's
                  profile menu, select Tenancy, then copy the OCID under Tenancy
                  Information. A work-request ID is not a tenancy OCID.{" "}
                  <a href="https://docs.oracle.com/en-us/iaas/Content/GSG/Tasks/contactingsupport_topic-Locating_Oracle_Cloud_Infrastructure_IDs.htm" target="_blank" rel="noopener noreferrer">Find the tenancy OCID</a>.
                  {data.origin === "create" && (
                    <> Also open the activation administrator's User settings and
                      copy that user's OCID for the separate field below.</>
                  )}
                </li>
                <li>
                  <strong>Create the temporary bootstrap user in the child.</strong>{" "}
                  Open Identity &amp; Security → Domains → Default → Users → Create
                  user. Turn off Use the email address as the username, enter the
                  bootstrap username shown in Enter in OCI, {data.email_contacts?.activation.effective_email ? <>complete the required name fields using your administrator details and use the recorded bootstrap contact <strong className="email-address">{data.email_contacts.activation.effective_email}</strong> for the email field</> : <>complete the required name/email fields using your administrator contact details</>}, and assign the
                  Administrators group. Copy the new user's OCID from its details.{" "}
                  <a href="https://docs.oracle.com/en-us/iaas/Content/GSG/Tasks/addingusers.htm" target="_blank" rel="noopener noreferrer">Create an administrator user</a>.
                </li>
                <li>
                  <strong>Grant identity-domain administration.</strong> In the
                  Default domain, open Administrators (or Security → Administrators),
                  find Identity domain administrator and add the bootstrap user.
                  Domain roles and the OCI Administrators group are separate grants.{" "}
                  <a href="https://docs.oracle.com/en-us/iaas/Content/Identity/users/assign-users-roles.htm" target="_blank" rel="noopener noreferrer">Assign the domain role</a>.
                </li>
                <li>
                  <strong>Attach the app-provided public key.</strong> Open the
                  bootstrap user's details → API keys → Add API Key. Choose Paste
                  a public key, paste the public PEM supplied by the app, and add
                  it. Do not generate a different key pair or upload a private key.{" "}
                  <a href="https://docs.oracle.com/en-us/iaas/Content/API/Concepts/apisigningkey.htm" target="_blank" rel="noopener noreferrer">Upload an API public key</a>.{" "}
                </li>
                <li>
                  <strong>Return here and verify.</strong> Paste the matching OCIDs
                  below and select Verify handoff. {!simulated && data.origin === "create" && <>The child tenancy is fixed by this request; paste only the two user OCIDs. </>}
                  Keep the temporary accounts until
                  setup verifies replacement access and presents the cleanup review.
                  Do not paste passwords, MFA codes or private keys into this form.
                </li>
              </ol>
            </div>
          </details>
          {!simulated && !verifying && targetTenancy && <p>Verified child <code className="technical-id">{targetTenancy}</code></p>}
          {verifying && <>
          {simulated && data.suggested_handoff && <button
            className="button secondary"
            disabled={busy}
            onClick={() => {
              if (data.suggested_handoff) setHandoff(data.suggested_handoff);
              edited();
            }}
          >
            Use simulated handoff
          </button>}
          <form
            onSubmit={(event) => {
              event.preventDefault();
              void submit("verify_handoff");
            }}
          >
            <div className="workflow-fields">
              <label className="full-field">
                Tenancy OCID
                {!simulated ? <textarea
                  className="verified-tenancy-ocid"
                  aria-label="Tenancy OCID"
                  value={targetTenancy}
                  readOnly
                  rows={1}
                  aria-describedby="fixed-target-help"
                /> : <input
                  required
                  value={targetTenancy}
                  readOnly={fixedTenancy}
                  aria-describedby={fixedTenancy ? "fixed-target-help" : undefined}
                  maxLength={256}
                  disabled={busy}
                  onChange={(event) => {
                    setHandoff({
                      ...handoff,
                      tenancy_ocid: event.target.value,
                    });
                    edited();
                  }}
                />}
              </label>
              {fixedTenancy && <p id="fixed-target-help" className="muted full-field">
                {data.origin === "import" ? "Selected when this import started. Only the bootstrap user OCID is needed below."
                  : "Verified from this creation request. Enter only the matching child-local user OCIDs below."}
              </p>}
              <label className="full-field">
                Bootstrap user OCID
                <input
                  required
                  value={handoff.bootstrap_user_ocid}
                  maxLength={256}
                  disabled={busy}
                  onChange={(event) => {
                    setHandoff({
                      ...handoff,
                      bootstrap_user_ocid: event.target.value,
                    });
                    edited();
                  }}
                />
              </label>
              {data.origin === "create" && (
                <label className="full-field">
                  Activation administrator user OCID
                  <input
                    required
                    value={handoff.activation_user_ocid ?? ""}
                    maxLength={256}
                    disabled={busy}
                    onChange={(event) => {
                      setHandoff({
                        ...handoff,
                        activation_user_ocid: event.target.value,
                      });
                      edited();
                    }}
                  />
                </label>
              )}
            </div>
            <button className="button primary" disabled={busy}>
              {busy ? "Submitting…" : "Verify handoff"}
            </button>
          </form>
          </>}
        </>
      )}
      {reviewing && data.discovery && (
        <>
          <dl className="operation-facts onboarding-review-facts">
            <div>
              <dt>Tenancy name</dt>
              <dd>{data.discovery.name}</dd>
            </div>
            <div>
              <dt>Tenancy OCID</dt>
              <dd className="technical-id">{data.discovery.tenancy_ocid}</dd>
            </div>
            <div>
              <dt>Home region</dt>
              <dd>{data.discovery.home_region}</dd>
            </div>
          </dl>
          <h3>Temporary access to retire</h3>
          <p>
            After permanent automation and owner/recovery access are verified,
            setup will remove these accounts as the final step:
          </p>
          <ul className="onboarding-targets">
            <li>
              <strong>Bootstrap user</strong>{" "}<code>{data.discovery.bootstrap_user_ocid}</code>
            </li>
            {data.origin === "create" && (
              <li>
                <strong>Activation administrator</strong>{" "}
                <code>{data.discovery.activation_user_ocid}</code>
              </li>
            )}
          </ul>
          {data.origin === "import" && (
            <p>Existing human administrators are preserved.</p>
          )}
          {data.import_review&&<ImportMembers review={data.import_review} selected={importMembers} confirmed={importConfirmed} busy={busy} change={value=>{setImportMembers(value);setImportConfirmed(false);edited();}} confirm={value=>{setImportConfirmed(value);edited();}} refresh={()=>void submit("refresh_import_inventory")}/>}
          <label className="workflow-check">
            <input
              type="checkbox"
              checked={confirmed}
              disabled={busy}
              onChange={(event) => {
                setConfirmed(event.target.checked);
                edited();
              }}
            />
            <span>
              I confirm the exact temporary accounts above may be removed after
              replacement access is verified.
            </span>
          </label>
          <button
            className={finalizing ? "button danger" : "button primary"}
            disabled={!confirmed || busy || Boolean(data.import_review&&!adoptionChoice(data.import_review,importMembers,importConfirmed))}
            onClick={() => void submit(finalizing ? "finalize_setup" : "start_setup")}
          >
            {busy
              ? "Submitting…"
              : finalizing ? "Finalize setup" : data.phase === "blocked"
                ? "Retry setup"
                : "Start setup"}
          </button>
        </>
      )}
      {["preparing", "configuring"].includes(data.phase) && (
        <p role="status">
          The worker is processing this setup. You can leave this page and
          return later.
        </p>
      )}
      {data.phase === "complete" && (
        <p role="status">
          {simulated ? "All local setup and temporary-account cleanup checks passed." : "All recorded OCI setup and temporary-account cleanup checks passed."} Owner first sign-in remains unconfirmed.{" "}
          {showTenancyLink && (
            <a
              href={"/tenancies/" + data.tenancy_id}
              onClick={(event) =>
                followLink(event, "/tenancies/" + data.tenancy_id, navigate)
              }
            >
              Open tenancy
            </a>
          )}
        </p>
      )}
      {data.phase === "cancelled" && (
        <p>{simulated ? "This local setup was cancelled. No OCI resources were changed." : "This setup was cancelled. Review the OCI resources and operation history before taking further action."}</p>
      )}
      {error && (
        <p className="alert" role="alert">
          {error}
        </p>
      )}
      <h3>Setup checks{simulated ? " · simulated" : " · OCI"}</h3>
      <ol className="onboarding-checks">
        {data.checks.map((check) => (
          <li key={check.key}>
            <span>{check.label}</span>
            <span
              className={
                "badge " + (check.state === "verified" ? "succeeded" : "")
              }
            >
              {check.state === "verified"
                ? "Verified"
                : check.state === "needs_attention"
                  ? "Needs attention"
                  : "Pending"}
            </span>
          </li>
        ))}
      </ol>
    </section>
  );
}
