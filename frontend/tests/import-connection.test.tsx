import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { api } from "../src/api";
import type { PersonWorkflow } from "../src/contracts";
import { ImportConnection } from "../src/ImportConnection";

const destination = {
  parent_tenancy_ocid: "ocid1.tenancy.oc1..syntheticparent",
  region: "us-ashburn-1",
};
const workflow = {
  person: { id: "synthetic-owner" },
  context: { registry_revision: 1 },
} as PersonWorkflow;
const child = "ocid1.tenancy.oc1..syntheticexternal";
const sourceParent = "ocid1.tenancy.oc1..syntheticsource";

// Verify the role handoff expands the correct scope and a read result clears when the target changes.
it("copies the source approval command and checks the exact child without registering it", async () => {
  const user = userEvent.setup();
  const inspect = vi.spyOn(api, "checkImportConnection").mockResolvedValue({
    ...destination,
    tenancy_ocid: child,
    organization_id: "synthetic-org",
    observed_name: "External",
    observed_at: "2026-12-09T17:00:00Z",
  });
  render(<ImportConnection destination={destination} workflow={workflow} reviewId={null} expired={vi.fn()} accepted={vi.fn()} />);
  const check = screen.getByRole("button", { name: "Check connection" });
  const ocid = screen.getByLabelText("Tenancy OCID");
  const region = screen.getByLabelText("Home region");
  expect(check).toBeDisabled();
  fireEvent.change(ocid, { target: { value: child } });
  fireEvent.change(region, { target: { value: "us-phoenix-1" } });
  await user.click(screen.getByText("Operator instructions"));
  const source = screen.getByLabelText("Source parent tenancy OCID");
  expect(screen.queryByLabelText("Approve command")).toBeNull();
  expect(screen.queryByLabelText("Remove governance command")).toBeNull();
  for (const invalid of [child, destination.parent_tenancy_ocid, "invalid; source"]) {
    fireEvent.change(source, { target: { value: invalid } });
    expect(source).toHaveAttribute("aria-invalid", "true");
    expect(screen.queryByLabelText("Approve command")).toBeNull();
    expect(screen.queryByLabelText("Remove governance command")).toBeNull();
  }
  fireEvent.change(source, { target: { value: ` ${sourceParent} ` } });
  expect(source).not.toHaveAttribute("aria-invalid");
  const command = screen.getByLabelText("Approve command") as HTMLTextAreaElement;
  const optOut = screen.getByLabelText("Remove governance command") as HTMLTextAreaElement;
  expect(optOut.compareDocumentPosition(command) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(optOut.value).toContain(`oci organizations organization list --compartment-id '${sourceParent}'`);
  expect(optOut.value).toContain(`--organization-tenancy-id '${child}' --no-retry`);
  expect(optOut.value).toContain('&&\n  oci organizations governance organization-tenancy remove');
  await user.click(screen.getByRole("button", { name: "Copy opt-out command" }));
  expect(await navigator.clipboard.readText()).toBe(optOut.value);
  expect(screen.queryByLabelText("Invite command")).toBeNull();
  expect(screen.getByText("Organization Management → Invitations")).toBeVisible();
  expect(screen.getByText(destination.parent_tenancy_ocid)).toBeVisible();
  expect(screen.getByText("Accept", { exact: true })).toBeVisible();
  for (const label of ["List invitations command", "Inspect invitation command", "Accept command"]) {
    expect(screen.queryByLabelText(label)).toBeNull();
  }
  expect(command.value).toBe("oci organizations organization-tenancy approve-organization-tenancy-for-transfer " +
    `--compartment-id '${sourceParent}' --organization-tenancy-id '${child}' --region 'us-phoenix-1' --no-retry`);
  await user.click(screen.getAllByRole("button", { name: "Copy command" })[0]);
  expect(await navigator.clipboard.readText()).toBe(command.value);
  const changedSource = "ocid1.tenancy.oc1..newsyntheticsource";
  fireEvent.change(source, { target: { value: changedSource } });
  await user.click(screen.getAllByRole("button", { name: "Copy command" })[0]);
  expect(await navigator.clipboard.readText()).toContain(`--compartment-id '${changedSource}'`);

  await user.click(check);
  expect(await screen.findByText("External is connected to the destination parent.")).toBeVisible();
  expect(inspect).toHaveBeenCalledWith(workflow.person.id,
    { context: workflow.context, tenancy_ocid: child }, expect.any(AbortSignal));
  fireEvent.change(ocid, { target: { value: destination.parent_tenancy_ocid } });
  expect(check).toBeDisabled();
  expect(screen.queryByText("External is connected to the destination parent.")).toBeNull();
  inspect.mockRestore();
});

// A lost receipt keeps the same admission request key for the reviewed target.
it("starts a shared import only after connection and reuses the request on retry", async () => {
  const user = userEvent.setup();
  const proof = { ...destination, tenancy_ocid: child, organization_id: "synthetic-org",
    observed_name: "External", observed_at: "2026-12-09T17:00:00Z" };
  const inspect = vi.spyOn(api, "checkImportConnection")
    .mockRejectedValueOnce(new Error("disconnected")).mockResolvedValue(proof);
  const receipt = { operation_id: "synthetic-op", provider_mode: "oci" as const,
    accepted_at: proof.observed_at, state: "queued" as const };
  const admission = vi.spyOn(api, "organizationAction")
    .mockRejectedValueOnce(new Error("response lost")).mockResolvedValue(receipt);
  const accepted = vi.fn();
  render(<ImportConnection destination={destination} workflow={workflow} reviewId="review"
    expired={vi.fn()} accepted={accepted} />);
  fireEvent.change(screen.getByLabelText("Tenancy OCID"), { target: { value: child } });
  fireEvent.change(screen.getByLabelText("Home region"), { target: { value: "us-phoenix-1" } });
  fireEvent.change(screen.getByLabelText("Tenancy type"), { target: { value: "shared" } });
  const check = screen.getByRole("button", { name: "Check connection" });
  await user.click(check);
  expect(await screen.findByRole("alert")).toHaveTextContent("Unable to verify the connection");
  expect(screen.queryByRole("button", { name: "Start import" })).toBeNull();
  await user.click(check);
  const start = await screen.findByRole("button", { name: "Start import" });
  await user.click(start);
  expect(await screen.findByRole("alert")).toHaveTextContent("Unable to confirm the import request");
  const request = admission.mock.calls[0][0];
  expect(request).toMatchObject({
    action: "import_tenancy", tenancy_kind: "shared", home_region: "us-phoenix-1",
    import_ocid: child, review_id: "review", context: workflow.context,
  });
  await user.click(start);
  expect(admission.mock.calls[1][0]).toEqual(request);
  expect(accepted).toHaveBeenCalledWith(receipt);
  admission.mockRestore();
  inspect.mockRestore();
});

// Atlas sends once and refreshes with read-only intent until OCI exposes the recipient OCID.
it("sends from Atlas and refreshes the same parent invitation", async () => {
  const user = userEvent.setup();
  const invitationId = "ocid1.organizationsrecipientinvitation.oc1..synthetic";
  let finishInitialCheck!: (value: { state: "pending" }) => void;
  const invite = vi.spyOn(api, "importInvitation")
    .mockImplementationOnce(() => new Promise((resolve) => { finishInitialCheck = resolve; }))
    .mockResolvedValueOnce({ state: "sent", recipient_invitation_id: invitationId });
  render(<ImportConnection destination={destination} workflow={workflow} reviewId="review"
    expired={vi.fn()} accepted={vi.fn()} />);
  await user.type(screen.getByLabelText("Tenancy name"), "example-tenancy");
  await user.tab();
  const ocidInput = screen.getByLabelText("Tenancy OCID");
  expect(ocidInput).toHaveFocus();
  await user.type(ocidInput, child);
  await user.tab();
  expect(screen.getByLabelText("Source parent tenancy OCID")).toHaveFocus();
  fireEvent.change(screen.getByLabelText("Home region"), { target: { value: "us-phoenix-1" } });
  await user.click(screen.getByText("Operator instructions"));
  await user.click(screen.getByRole("button", { name: "Send invitation" }));
  expect(screen.getByRole("button", { name: "Checking invitation…" })).toBeDisabled();
  expect(screen.queryByRole("button", { name: "Refresh invitation" })).toBeNull();
  expect(screen.queryByText("Waiting for OCI to confirm the invitation.")).toBeNull();
  finishInitialCheck({ state: "pending" });
  expect(await screen.findByText("Waiting for OCI to confirm the invitation.")).toBeVisible();
  expect(invite.mock.calls[0][1]).toMatchObject({
    tenancy_ocid: child, observe_only: false, tenancy_name: "example-tenancy",
  });
  await user.click(screen.getByRole("button", { name: "Refresh invitation" }));
  expect(await screen.findByText("Invitation verified. The tenancy operator can accept it.")).toBeVisible();
  expect(screen.queryByLabelText("Recipient invitation OCID")).toBeNull();
  expect(screen.queryByRole("button", { name: "Copy invitation OCID" })).toBeNull();
  expect(screen.getByText(destination.parent_tenancy_ocid)).toBeVisible();
  expect(invite.mock.calls[1][1]).toMatchObject({ tenancy_ocid: child, observe_only: true });
  expect(invite.mock.calls[1][1]).not.toHaveProperty("tenancy_name");
  expect(screen.queryByLabelText("Invite command")).toBeNull();
  fireEvent.change(ocidInput, { target: { value: "ocid1.tenancy.oc1..different" } });
  expect(screen.getByLabelText("Tenancy name")).toHaveValue("");
  invite.mockRestore();
});
