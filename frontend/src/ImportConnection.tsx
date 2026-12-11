import { useEffect, useRef, useState } from "react";
import { api, ApiError, WorkflowError } from "./api";
import { Select } from "./Select";
import type { ActionReceipt, ImportDestination, ImportInvitation, ImportParentObservation, PersonWorkflow } from "./contracts";

const tenancyOcid = /^ocid1\.tenancy\.[A-Za-z0-9.]{1,241}$/;
const tenancyName = /^[a-z][a-z0-9_-]{0,24}$/;
const regionName = /^[a-z][a-z0-9-]{2,63}$/;

// Pass only one shell argument even if a displayed value contains shell metacharacters.
function shellArgument(value: string) {
  return "'" + value.replaceAll("'", "'\"'\"'") + "'";
}

// Resolve the exact source organization before issuing one opt-out for the selected child.
function removeGovernanceCommand(sourceParent: string, child: string) {
  return [
    "(",
    "  set -o pipefail",
    "  organization_id=$(oci organizations organization list --compartment-id " +
      shellArgument(sourceParent) + " --all --output json |",
    "    jq -er --arg parent " + shellArgument(sourceParent) +
      " '(.data.items // .data) | map(select(.\"compartment-id\" == $parent and .\"lifecycle-state\" == \"ACTIVE\")) |",
    "      if length == 1 and (.[0].id | type == \"string\" and length > 0) then .[0].id",
    "      else error(\"Expected one active source organization\") end') &&",
    '  oci organizations governance organization-tenancy remove --organization-id "$organization_id" ' +
      "--organization-tenancy-id " + shellArgument(child) + " --no-retry",
    ")",
  ].join("\n");
}

// Keep a selectable command available when browser clipboard access is disabled.
function CopyCommand({ label, command, copyLabel = "Copy command" }: { label: string; command: string; copyLabel?: string }) {
  const [status, setStatus] = useState("");
  useEffect(() => setStatus(""), [command]);
  // Copy exactly the command displayed for this operator.
  async function copy() {
    try {
      await navigator.clipboard.writeText(command);
      setStatus("Copied.");
    } catch {
      setStatus("Select the command to copy it.");
    }
  }
  return <div className="copy-command">
    <label>
      {label}
      <textarea readOnly rows={Math.max(3, command.split("\n").length)} spellCheck={false} value={command} />
    </label>
    <button type="button" className="button secondary" onClick={() => void copy()}>{copyLabel}</button>
    {status && <span role="status"> {status}</span>}
  </div>;
}

// Prepare the operator handoff and check only the destination membership for the reviewed child.
export function ImportConnection({ destination, workflow, reviewId, expired, accepted }: {
  destination: ImportDestination;
  workflow: PersonWorkflow;
  reviewId: string | null;
  expired: () => void;
  accepted: (receipt: ActionReceipt) => void;
}) {
  const [ocid, setOcid] = useState("");
  const [name, setName] = useState("");
  const [sourceParentOcid, setSourceParentOcid] = useState("");
  const [region, setRegion] = useState("");
  const [invitation, setInvitation] = useState<ImportInvitation | null>(null);
  const [invitationError, setInvitationError] = useState("");
  const [observation, setObservation] = useState<ImportParentObservation | null>(null);
  const [failed, setFailed] = useState(false);
  const [startError, setStartError] = useState(false);
  const [kind, setKind] = useState<"individual" | "shared">("individual");
  const requestKey = useRef(crypto.randomUUID());
  const previousTenancyOcid = useRef("");
  const [activeRequest, setActiveRequest] = useState<"invitation" | "connection" | "start" | null>(null);
  const busy = activeRequest !== null;
  const pending = useRef<AbortController | null>(null);
  const child = ocid.trim();
  const invitationName = name.trim();
  const invalidName = invitationName !== "" && !tenancyName.test(invitationName);
  const sourceParent = sourceParentOcid.trim();
  const ready = tenancyOcid.test(child) && child !== destination.parent_tenancy_ocid &&
    regionName.test(region.trim());
  const sourceParentValid = tenancyOcid.test(sourceParent) &&
    sourceParent !== child && sourceParent !== destination.parent_tenancy_ocid;
  const sourceParentInvalid = sourceParent !== "" && !sourceParentValid;

  useEffect(() => () => pending.current?.abort(), []);

  // Expire displayed proof when either target input changes.
  function resetCheck() {
    setObservation(null);
    setFailed(false);
    setStartError(false);
    requestKey.current = crypto.randomUUID();
  }

  // Editing the target invalidates the invitation and membership evidence together.
  function editTarget() {
    resetCheck();
    setInvitation(null);
    setInvitationError("");
  }

  // A refresh never sends an invitation, including after the previously observed one expires.
  async function requestInvitation(observeOnly: boolean) {
    if (!ready || pending.current || (!observeOnly && invalidName)) return;
    const controller = new AbortController();
    pending.current = controller;
    setActiveRequest("invitation");
    setInvitationError("");
    try {
      const result = await api.importInvitation(workflow.person.id, {
        context: workflow.context, tenancy_ocid: child, observe_only: observeOnly,
        ...(!observeOnly && invitationName ? { tenancy_name: invitationName } : {}),
        ...(reviewId ? { review_id: reviewId } : {}),
      }, controller.signal);
      if (!controller.signal.aborted) setInvitation(result);
    } catch (failure) {
      if (controller.signal.aborted) return;
      if (failure instanceof ApiError && [401, 403].includes(failure.status)) expired();
      else if (failure instanceof WorkflowError && failure.code === "OCI_IMPORT_INVITATION_ACCESS_REQUIRED")
        setInvitationError("The application lacks access to sender invitations in the destination parent.");
      else if (failure instanceof WorkflowError && failure.code === "OCI_IMPORT_INVITATION_NAME_REQUIRED")
        setInvitationError("Enter the tenancy name as it appears in OCI to send an invitation.");
      else setInvitationError("Could not verify the invitation. Try again.");
    } finally {
      pending.current = null;
      if (!controller.signal.aborted) setActiveRequest(null);
    }
  }

  // Keep the request scoped to this form and discard results when the preview is replaced.
  async function check() {
    if (!ready || pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    resetCheck();
    setActiveRequest("connection");
    try {
      const result = await api.checkImportConnection(workflow.person.id, {
        context: workflow.context, tenancy_ocid: child, ...(reviewId ? { review_id: reviewId } : {}),
      }, controller.signal);
      if (!controller.signal.aborted) setObservation(result);
    } catch (failure) {
      if (controller.signal.aborted) return;
      if (failure instanceof ApiError && [401, 403].includes(failure.status)) expired();
      else setFailed(true);
    } finally {
      pending.current = null;
      if (!controller.signal.aborted) setActiveRequest(null);
    }
  }

  // Reuse the request key until the operator edits their inputs or obtains an admission receipt.
  async function start() {
    if (!observation || pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    setActiveRequest("start");
    setStartError(false);
    try {
      const receipt = await api.organizationAction({
        action: "import_tenancy", client_request_key: requestKey.current,
        person_id: workflow.person.id, context: workflow.context,
        import_ocid: child, home_region: region.trim(), tenancy_kind: kind,
        ...(reviewId ? { review_id: reviewId } : {}),
      }, controller.signal);
      if (!controller.signal.aborted) accepted(receipt);
    } catch (failure) {
      if (controller.signal.aborted) return;
      if (failure instanceof ApiError && [401, 403].includes(failure.status)) expired();
      else setStartError(true);
    } finally {
      pending.current = null;
      if (!controller.signal.aborted) setActiveRequest(null);
    }
  }

  const target = shellArgument(child);
  const childRegion = shellArgument(region.trim());
  return <section className="import-connection" aria-label="OCI tenancy import">
    <p>Connect the tenancy to the destination parent, then start setup for {workflow.person.name}.</p>
    <div className="workflow-fields">
      <label>
        Tenancy name
        <input maxLength={25} value={name} disabled={busy} spellCheck={false}
          aria-invalid={invalidName || undefined}
          aria-describedby={invalidName ? "import-tenancy-name-error" : undefined}
          onChange={(event) => { setName(event.target.value); setInvitationError(""); }} />
      </label>
      <label>
        Tenancy OCID
        <input maxLength={256} value={ocid} disabled={busy}
          onBlur={() => { previousTenancyOcid.current = tenancyOcid.test(child) ? child : ""; }}
          onChange={(event) => {
            if (previousTenancyOcid.current && event.target.value.trim() !== previousTenancyOcid.current)
              setName("");
            setOcid(event.target.value);
            editTarget();
          }} />
      </label>
      {invalidName && <p className="full-field" id="import-tenancy-name-error">
        Enter the tenancy name as it appears in OCI.
      </p>}
      <label className="full-field">
        Source parent tenancy OCID
        <input maxLength={256} value={sourceParentOcid} disabled={busy} spellCheck={false}
          aria-invalid={sourceParentInvalid || undefined}
          aria-describedby={sourceParentInvalid ? "import-source-parent-error" : undefined}
          onChange={(event) => setSourceParentOcid(event.target.value)} />
      </label>
      {sourceParentInvalid && <p className="full-field" id="import-source-parent-error">
        Enter a valid source parent tenancy OCID distinct from the child and destination parent.
      </p>}
      <label>
        Home region
        <input maxLength={64} placeholder="us-phoenix-1" value={region} disabled={busy}
          onChange={(event) => { setRegion(event.target.value); editTarget(); }} />
      </label>
      <label>
        Tenancy type
        <Select value={kind} disabled={busy} onChange={(event) => {
          setKind(event.target.value as "individual" | "shared");
          setStartError(false);
          requestKey.current = crypto.randomUUID();
        }}>
          <option value="individual">Individual</option>
          <option value="shared">Shared</option>
        </Select>
      </label>
    </div>
    {ready && <details>
      <summary>Operator instructions</summary>
      <ol>
      <li>
        <h3>Source-parent operator</h3>
        {sourceParentValid ? <>
          <p>Sign in to the source parent and open Cloud Shell in the source parent’s home region.</p>
          <ol>
            <li>
              <p>If the child has joined organization governance, run this command to remove it.</p>
              <CopyCommand label="Remove governance command" copyLabel="Copy opt-out command"
                command={removeGovernanceCommand(sourceParent, child)} />
            </li>
            <li>
              <p>When the child shows <strong>Not joined</strong> under <strong>Organization Management → Tenancies</strong>,
                run this command to approve the transfer.</p>
              <CopyCommand label="Approve command" command={
                "oci organizations organization-tenancy approve-organization-tenancy-for-transfer --compartment-id " +
                shellArgument(sourceParent) + " --organization-tenancy-id " + target +
                " --region " + childRegion + " --no-retry"
              } />
            </li>
          </ol>
        </> : <p>Enter the source parent tenancy OCID above to generate both commands.</p>}
      </li>
      <li className="import-invitation">
        <h3>Send the invitation</h3>
        <p>After source-parent approval, select Send invitation.</p>
        <button type="button" className="button secondary"
          disabled={busy || Boolean(observation) || (invalidName && (!invitation || invitation.state === "needs_attention"))}
          onClick={() => void requestInvitation(Boolean(invitation && invitation.state !== "needs_attention"))}>
          {activeRequest === "invitation" ? "Checking invitation…" :
            invitation && invitation.state !== "needs_attention" ? "Refresh invitation" : "Send invitation"}
        </button>
        {invitation?.state === "pending" && <p role="status">Waiting for OCI to confirm the invitation.</p>}
        {invitation?.state === "sent" && <p role="status">Invitation verified. The tenancy operator can accept it.</p>}
        {invitation?.state === "accepted" && <p role="status">Invitation accepted. Check the connection below.</p>}
        {invitation?.state === "needs_attention" && <p role="alert">OCI could not deliver the invitation. Check the source transfer approval before sending again.</p>}
        {invitationError && <p className="alert" role="alert">{invitationError}</p>}
      </li>
      <li>
        <h3>Tenancy operator</h3>
        <p>In the child tenancy’s OCI Console, open <strong>Governance &amp; Administration</strong>,
          then go to <strong>Organization Management → Invitations</strong> and open the received invitation.</p>
        <p>Verify that the sender tenancy OCID matches this destination parent tenancy OCID
          {" "}<code className="technical-id">{destination.parent_tenancy_ocid}</code>.
          Open <strong>Actions</strong>, choose <strong>Accept</strong>, and confirm.</p>
      </li>
      </ol>
    </details>}
    <button type="button" className="button secondary" disabled={!ready || busy} onClick={() => void check()}>
      {activeRequest === "connection" ? "Checking connection…" : "Check connection"}
    </button>
    {observation && <>
      <p className="import-connection-status" role="status">
        {observation.observed_name} is connected to the destination parent.
      </p>
      <button type="button" className="button primary" disabled={busy} onClick={() => void start()}>
        Start import
      </button>
    </>}
    {startError && <p className="alert" role="alert">Unable to confirm the import request. Retry with the same details or reopen the preview.</p>}
    {failed && <p className="alert" role="alert">Unable to verify the connection. Check the tenancy OCID and invitation status, then try again.</p>}
  </section>;
}
