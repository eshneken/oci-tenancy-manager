import {review as importReview} from "./import-members.fixture";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { Onboarding } from "../src/Onboarding";
import { Operations } from "../src/Operations";
import { api, ApiError } from "../src/api";
import type { OnboardingView } from "../src/contracts";

const identifier = "11111111-1111-4111-8111-111111111111";
const handoff = {
  tenancy_ocid: "ocid1.tenancy.oc1..otmsimchild",
  bootstrap_user_ocid: "ocid1.user.oc1..otmsimbootstrap",
  activation_user_ocid: "ocid1.user.oc1..otmsimactivation",
};
const base: OnboardingView = {
  operation_id: identifier,
  tenancy_id: identifier,
  revision: 2,
  state: "waiting",
  phase: "handoff",
  origin: "create",
  expected_parent_tenancy_ocid: "ocid1.tenancy.oc1..otmsimparent",
  owner_name: "Synthetic owner",
  administrator_name: "Local administrator",
  administrator_email: null,
  suggested_handoff: handoff,
  submitted_handoff: null,
  discovery: null,
  bootstrap_username: "otm-bootstrap-fixture",
  public_key: null,
  checks: [
    {
      key: "inspect_bootstrap",
      label: "Verify bootstrap",
      state: "pending",
      verified_at: null,
    },
  ],
  available_actions: ["verify_handoff"],
  issue_code: null,
};
const verified: OnboardingView = {
  ...base,
  revision: 4,
  phase: "review",
  submitted_handoff: handoff,
  discovery: {
    ...handoff,
    name: "Discovered sandbox",
    home_region: "us-ashburn-1",
    domain_ocid: "ocid1.domain.oc1..otmsimdomain",
    parent_tenancy_ocid: "ocid1.tenancy.oc1..otmsimparent",
    organization_id: "synthetic-org",
    bootstrap_scim_id: "bootstrap",
    activation_scim_id: "activation",
  },
  available_actions: ["start_setup"],
  checks: [
    {
      key: "inspect_bootstrap",
      label: "Verify bootstrap",
      state: "verified",
      verified_at: "2026-10-31T12:00:00Z",
    },
  ],
};

// Query and command boundaries are isolated; these tests cannot reach the operator's installation.
function mount(view = base) {
  const read = vi.spyOn(api, "onboarding").mockResolvedValue(view);
  const write = vi.spyOn(api, "onboardingAction").mockResolvedValue({
    operation_id: identifier,
    state: "queued",
    provider_mode: "simulated",
    accepted_at: "2026-10-31T12:00:00Z",
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const expired = vi.fn(),
    navigate = vi.fn();
  const rendered = render(
    <QueryClientProvider client={client}>
      <Onboarding
        operationId={identifier}
        expired={expired}
        navigate={navigate}
      />
    </QueryClientProvider>,
  );
  return { client, read, write, expired, navigate, ...rendered };
}

describe("Guided tenancy setup", () => {
  // An engineering-owned hold has no operator task and must not masquerade as an actionable error.
  it("shows the nonactionable OCI finalization hold as a neutral status", async () => {
    const c = mount({...base,provider_mode:"oci",state:"needs_attention",phase:"blocked",
      issue_code:"OCI_RECOVERY_PILOT_REQUIRED",available_actions:[],can_act:false});
    expect(await screen.findByRole("heading",{name:"Awaiting finalization"})).toBeVisible();
    expect(screen.getByRole("status")).toHaveTextContent("No action is available on this page yet");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByText("The responsible administrator must complete the next setup action.")).not.toBeInTheDocument();
    expect(screen.queryByRole("button",{name:/Retry|Start setup/})).not.toBeInTheDocument();
    c.write.mockClear();
    await userEvent.click(screen.getByRole("button",{name:"Refresh setup"}));
    expect(c.write).not.toHaveBeenCalled();
  });
  // Final retirement uses fresh explicit consent; disappearing action availability clears approval.
  it("requires fresh finalization consent and submits the exact destructive action", async () => {
    const view:OnboardingView={...verified,provider_mode:"oci",issue_code:"OCI_FINALIZATION_REVIEW_REQUIRED",available_actions:["finalize_setup"]};
    const c=mount(view);
    const button=await screen.findByRole("button",{name:"Finalize setup"});
    expect(button).toBeDisabled();
    expect(button).toHaveClass("danger");
    expect(screen.getByRole("checkbox",{name:/I confirm the exact temporary accounts/})).toHaveAccessibleName("I confirm the exact temporary accounts above may be removed after replacement access is verified.");
    expect(screen.queryByText(/I verified recovery Console|Recovery Console verification and final confirmation|Verify recovery Console access from an allowed network/)).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("checkbox",{name:/I confirm the exact temporary accounts/}));
    expect(button).toBeEnabled();
    await act(async()=>{c.client.setQueryData(["onboarding",identifier],{...view,available_actions:[]});});
    await waitFor(()=>expect(screen.queryByRole("button",{name:"Finalize setup"})).toBeNull());
    await act(async()=>{c.client.setQueryData(["onboarding",identifier],view);});
    await waitFor(()=>expect(screen.getByRole("button",{name:"Finalize setup"})).toBeDisabled());
    await userEvent.click(screen.getByRole("checkbox",{name:/I confirm the exact temporary accounts/}));
    await userEvent.click(screen.getByRole("button",{name:"Finalize setup"}));
    expect(c.write).toHaveBeenCalledWith(identifier,expect.objectContaining({action:"finalize_setup",confirm_cleanup:true,revision:view.revision}),expect.any(AbortSignal));
  });

  // Manual inputs carry exact synthetic IDs and leave the browser only in a protected command body.
  it("fills synthetic handoff, permits edits and submits without collecting credentials", async () => {
    const c = mount();
    await userEvent.click(
      await screen.findByRole("button", { name: "Use simulated handoff" }),
    );
    for (const [label, value] of [
      ["Tenancy OCID", handoff.tenancy_ocid],
      ["Bootstrap user OCID", handoff.bootstrap_user_ocid],
      ["Activation administrator user OCID", handoff.activation_user_ocid],
    ])
      fireEvent.change(screen.getByLabelText(label), { target: { value } });
    await userEvent.click(
      screen.getByRole("button", { name: "Verify handoff" }),
    );
    expect(c.write).toHaveBeenCalledWith(
      identifier,
      expect.objectContaining({
        revision: 2,
        action: "verify_handoff",
        handoff,
      }),
      expect.any(AbortSignal),
    );
    expect(screen.getByLabelText("Tenancy OCID")).not.toHaveAttribute("readonly");
    expect(screen.queryByLabelText(/password/i)).toBeNull();
    await userEvent.click(screen.getByText("Delivery and administrator contacts"));
    expect(screen.getByText("Original administrator contact",{exact:true}).nextElementSibling).toHaveTextContent("Not configured");
  });

  // OCI guidance distinguishes request/tenancy IDs and public-key upload from key generation.
  it("provides optional child-console steps without hiding handoff controls", async () => {
    const c=mount();
    const checklist=await screen.findByText("OCI administrator checklist",{selector:"summary"});
    expect(checklist.closest("details")).not.toHaveAttribute("open");
    expect(screen.getByText(/A work-request ID is not a tenancy OCID/)).not.toBeVisible();
    expect(screen.getByLabelText("Tenancy OCID")).toBeVisible();
    await userEvent.click(checklist);
    expect(screen.getByText(/A work-request ID is not a tenancy OCID/)).toBeInTheDocument();
    expect(screen.getByText(/Domain roles and the OCI Administrators group are separate grants/)).toBeInTheDocument();
    expect(screen.getByText(/Do not generate a different key pair/)).toBeInTheDocument();
    const links = screen.getAllByRole("link");
    expect(links).toHaveLength(5);
    for (const link of links) {
      expect(new URL(link.getAttribute("href")!).hostname).toBe("docs.oracle.com");
      expect(link).toHaveAttribute("rel", "noopener noreferrer");
    }
    expect(screen.getByRole("link", { name: "Assign the domain role" })).toHaveAttribute("href", "https://docs.oracle.com/en-us/iaas/Content/Identity/users/assign-users-roles.htm");
    expect(screen.queryByLabelText(/password|private key|MFA code/i)).toBeNull();
    await userEvent.click(checklist);
    expect(checklist.closest("details")).not.toHaveAttribute("open");
    expect(screen.getByLabelText("Tenancy OCID")).toBeVisible();
    expect(screen.getByRole("button",{name:"Use simulated handoff"})).toBeVisible();
    expect(c.write).not.toHaveBeenCalled();
  });

  // Start requires explicit consent to the exact verified cleanup targets after a reload-safe preview.
  it("reviews exact accounts and starts setup only after explicit confirmation", async () => {
    const c = mount(verified);
    expect(
      await screen.findByRole("button", { name: "Start setup" }),
    ).toBeDisabled();
    expect(
      screen.getByText(handoff.activation_user_ocid, { selector: "code" }),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("checkbox"));
    await userEvent.click(screen.getByRole("button", { name: "Start setup" }));
    expect(c.write).toHaveBeenCalledWith(
      identifier,
      expect.objectContaining({ action: "start_setup", confirm_cleanup: true }),
      expect.any(AbortSignal),
    );
  });

  // Import has no initial-human cleanup and cannot accidentally send an activation target.
  it("omits activation-user input and preserves imported human administrators", async () => {
    const c = mount({
      ...base,
      origin: "import",
      suggested_handoff: { ...handoff, activation_user_ocid: null },
    });
    await userEvent.click(
      await screen.findByRole("button", { name: "Use simulated handoff" }),
    );
    expect(
      screen.queryByLabelText("Activation administrator user OCID"),
    ).toBeNull();
    const target = screen.getByLabelText("Tenancy OCID");
    expect(target).toHaveValue(handoff.tenancy_ocid);
    expect(target).toHaveAttribute("readonly");
    await userEvent.click(screen.getByRole("button", { name: "Verify handoff" }));
    expect(c.write).toHaveBeenCalledWith(identifier, expect.objectContaining({
      handoff: { ...handoff, activation_user_ocid: null },
    }), expect.any(AbortSignal));
    await userEvent.click(screen.getByText("OCI administrator checklist",{selector:"summary"}));
    await userEvent.click(screen.getByText("Oracle transfer procedures"));
    expect(screen.getByRole("link", { name: "Transfer a created child (approval uses the CLI)" })).toBeVisible();
    expect(screen.queryByRole("link", { name: "Oracle activation guide" })).toBeNull();
    c.read.mockResolvedValue({
      ...verified,
      origin: "import",
      administrator_email: "admin@example.test",
      discovery: {
        ...verified.discovery!,
        activation_user_ocid: null,
        activation_scim_id: null,
      },
    });
    await userEvent.click(
      screen.getByRole("button", { name: "Refresh setup" }),
    );
    expect(
      await screen.findByText("Existing human administrators are preserved."),
    ).toBeInTheDocument();
  });

  // The frozen import target is prefilled on reload while only bootstrap identity is entered.
  it("carries the import target into an otherwise blank handoff", async () => {
    const c = mount({ ...base, origin: "import", suggested_handoff: { ...handoff, activation_user_ocid: null } });
    const target = await screen.findByLabelText("Tenancy OCID");
    expect(target).toHaveValue(handoff.tenancy_ocid);
    expect(target).toHaveAttribute("readonly");
    await userEvent.type(target, "different");
    expect(target).toHaveValue(handoff.tenancy_ocid);
    await userEvent.type(screen.getByLabelText("Bootstrap user OCID"), handoff.bootstrap_user_ocid);
    await userEvent.click(screen.getByRole("button", { name: "Verify handoff" }));
    expect(c.write).toHaveBeenCalledWith(identifier, expect.objectContaining({
      handoff: { ...handoff, activation_user_ocid: null },
    }), expect.any(AbortSignal));
  });

  // A denied read ends the privileged view; service outages retain an explicit refresh action.
  it.each([401, 403, 503])(
    "handles a failed read without reflecting response details (%s)",
    async (status) => {
      const c = mount();
      c.read.mockRejectedValue(new ApiError(status));
      await userEvent.click(
        await screen.findByRole("button", { name: "Refresh setup" }),
      );
      await screen.findByText("Unable to load tenancy setup.");
      if (status === 503) expect(c.expired).not.toHaveBeenCalled();
      else await waitFor(() => expect(c.expired).toHaveBeenCalled());
    },
  );

  // Unchanged retries recover the same command while a denied mutation ends access.
  it("shows safe command errors and retains the retry identity", async () => {
    const c = mount();
    c.write.mockRejectedValueOnce(new Error("private failure"));
    await userEvent.click(
      await screen.findByRole("button", { name: "Use simulated handoff" }),
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Verify handoff" }),
    );
    expect(
      await screen.findByText(/Setup could not be confirmed/),
    ).toBeInTheDocument();
    await userEvent.click(
      screen.getByRole("button", { name: "Verify handoff" }),
    );
    expect(c.write.mock.calls[0][1].client_request_key).toBe(
      c.write.mock.calls[1][1].client_request_key,
    );
    c.write.mockRejectedValueOnce(new ApiError(403));
    await userEvent.click(
      screen.getByRole("button", { name: "Verify handoff" }),
    );
    await waitFor(() => expect(c.expired).toHaveBeenCalled());
  });

  // Failed setup retains verified facts and offers a scoped retry, never a second create operation.
  it("shows blocked checks and retries the incomplete setup", async () => {
    const c = mount({
      ...verified,
      phase: "blocked",
      state: "needs_attention",
      issue_code: "CLEANUP_UNVERIFIED",
      checks: [
        {
          key: "retire_temporary",
          label: "Temporary cleanup",
          state: "needs_attention",
          verified_at: null,
        },
      ],
    });
    await screen.findByText(/Temporary-account cleanup is not verified/);
    await userEvent.click(screen.getByRole("checkbox"));
    await userEvent.click(screen.getByRole("button", { name: "Retry setup" }));
    expect(c.write).toHaveBeenCalledTimes(1);
  });

  // Terminal and queued panels communicate their real scope without prompting another workflow.
  it.each(["preparing", "configuring", "complete", "cancelled"] as const)(
    "renders the %s state",
    async (phase) => {
      const c = mount({
        ...verified,
        phase,
        available_actions: [],
        state:
          phase === "complete"
            ? "succeeded"
            : phase === "cancelled"
              ? "cancelled"
              : "queued",
      });
      await screen.findByRole("heading", { level: 2 });
      if (phase === "complete") {
        await userEvent.click(
          screen.getByRole("link", { name: "Open tenancy" }),
        );
        expect(c.navigate).toHaveBeenCalledWith("/tenancies/" + identifier);
      } else if (phase === "cancelled")
        expect(
          screen.getByText(/local setup was cancelled/),
        ).toBeInTheDocument();
      else expect(screen.getByText(/worker is processing/)).toBeInTheDocument();
    },
  );
});

// Same-revision navigation must require fresh consent and exact IDs for the newly selected operation.
it("clears cleanup confirmation when navigating to another cached operation", async () => {
  vi.spyOn(api, "onboarding").mockImplementation(async (id) => ({
    ...verified,
    operation_id: id,
    tenancy_id: id,
  }));
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const expired = vi.fn(),
    navigate = vi.fn();
  const view = render(
    <QueryClientProvider client={client}>
      <Onboarding
        operationId={identifier}
        expired={expired}
        navigate={navigate}
      />
    </QueryClientProvider>,
  );
  await userEvent.click(await screen.findByRole("checkbox"));
  expect(screen.getByRole("button", { name: "Start setup" })).toBeEnabled();
  const next = "22222222-2222-4222-8222-222222222222";
  client.setQueryData(["onboarding", next], {
    ...verified,
    operation_id: next,
    tenancy_id: next,
  });
  view.rerender(
    <QueryClientProvider client={client}>
      <Onboarding operationId={next} expired={expired} navigate={navigate} />
    </QueryClientProvider>,
  );
  await waitFor(() => expect(screen.getByRole("checkbox")).not.toBeChecked());
  expect(screen.getByRole("button", { name: "Start setup" })).toBeDisabled();
});

// The live operation summary owns current responsibility; frozen onboarding attribution remains the initiator.
it.each(["create","import"] as const)("keeps original %s attribution distinct after responsibility changes",async(origin)=>{
 const creator="Original creator",responsible="Current administrator",at="2026-11-04T12:00:00Z";
 vi.spyOn(api,"operation").mockResolvedValue({operation:{id:identifier,kind:"organization_action",title:origin==="create"?"Create tenancy":"Import tenancy",state:"waiting",stage:"handoff",accepted_at:at,updated_at:at,completed_at:null,target_tenancy_ocid:handoff.tenancy_ocid,initiated_by:creator,guided_onboarding:true,responsible_administrator_name:responsible,responsibility_revision:2,can_take_responsibility:false},steps:[],events:[],events_limited:false});
 vi.spyOn(api,"onboarding").mockResolvedValue({...base,origin,administrator_name:creator,administrator_email:"creator@example.test",can_act:true});
 render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false,gcTime:0}}})}><Operations operationId={identifier} expired={vi.fn()} navigate={vi.fn()}/></QueryClientProvider>);
 const panel=await screen.findByRole("region",{name:"Administrator responsibility"});expect(within(panel).getByText(creator)).toBeVisible();expect(within(panel).getByText(responsible)).toBeVisible();
 expect(await screen.findByText(`Owner: ${base.owner_name} · Initiated by: ${creator}`)).toBeVisible();
 expect(screen.queryByText(`Owner: ${base.owner_name} · Responsible administrator: ${creator}`)).toBeNull();
 await userEvent.click(screen.getByText("Delivery and administrator contacts"));
 if(origin==="create")expect(screen.getByText("Activation delivery",{exact:true})).toBeVisible();else expect(screen.queryByText("Activation delivery",{exact:true})).toBeNull();
});

// Frozen external delivery is explicit while the initiating administrator's original mailbox remains intact.
it("shows recorded testing contacts without relabeling the original activation mailbox",async()=>{
 const route={original_email:"owner@example.test",effective_email:"capture@example.test",environment:"staging" as const,policy_hash:"a".repeat(64),redirected:true};
 mount({...base,administrator_email:"creator@example.test",email_contacts:{activation:{...route,original_email:"creator@example.test"},owner:route}});
 await userEvent.click(await screen.findByText("Delivery and administrator contacts"));
 const contacts=await screen.findByRole("region",{name:"Tenancy email contacts"});
 expect(contacts).toHaveTextContent("Original contact: creator@example.test");expect(contacts).toHaveTextContent("Test delivery: capture@example.test");expect(screen.getByText("Activation delivery",{exact:true}).nextElementSibling).toHaveTextContent("capture@example.test");expect(screen.getByText("Original administrator contact",{exact:true}).nextElementSibling).toHaveTextContent("creator@example.test");
});

// Manual OCI setup must use the frozen effective bootstrap contact, not the administrator's original identity.
it.each(["create","import"] as const)("guides %s bootstrap email to the recorded testing destination",async(origin)=>{
 const route={original_email:"creator@example.test",effective_email:"capture@example.test",environment:"staging" as const,policy_hash:"a".repeat(64),redirected:true};
 mount({...base,origin,administrator_email:"creator@example.test",email_contacts:{activation:route,owner:{...route,original_email:"owner@example.test"}}});
 await userEvent.click(await screen.findByText("Delivery and administrator contacts"));
 const contacts=await screen.findByRole("region",{name:"Tenancy email contacts"});expect(within(contacts).getByText(origin==="create"?"Activation / bootstrap email":"Bootstrap contact email")).toBeVisible();
 await userEvent.click(screen.getByText("OCI administrator checklist"));
 const instruction=screen.getByText(/use the recorded bootstrap contact/,{selector:"li"});expect(instruction).toHaveTextContent("capture@example.test");expect(instruction).not.toHaveTextContent("creator@example.test");
 if(origin==="import")expect(screen.queryByText(/Activation delivery:/)).toBeNull();
});


// Background password preparation is a machine wait, so polling must continue until setup completes.
it("continues polling while configuring waits on its password worker",async()=>{
  const c=mount({...verified,state:"waiting",phase:"configuring",available_actions:[]});
  c.read.mockResolvedValue({...verified,state:"succeeded",phase:"complete",available_actions:[]});
  await screen.findByText(/worker is processing/);
  await screen.findByRole("heading",{name:"Local setup verified"},{timeout:4000});
  expect(c.read).toHaveBeenCalledTimes(2);
});


// Legacy in-flight create/import operations prepare a public key without dropping entered OCIDs.
it.each(["create","import"] as const)("prepares %s bootstrap inputs without resetting the handoff",async origin=>{
 const c=mount({...base,origin,available_actions:["verify_handoff","prepare_bootstrap_key"]});
 await screen.findByRole("region",{name:"Enter in OCI"});
 await userEvent.type(screen.getByLabelText("Bootstrap user OCID"),"ocid1.user.oc1..otmsimtyped");
 c.read.mockResolvedValue({...base,origin,public_key:"public demonstration",available_actions:["verify_handoff"]});
 await userEvent.click(screen.getByRole("button",{name:"Generate bootstrap key"}));
 await screen.findByLabelText("Public API key (PEM)");
 expect(c.write).toHaveBeenCalledWith(identifier,expect.objectContaining({action:"prepare_bootstrap_key",revision:2}),expect.any(AbortSignal));
 expect(screen.getByLabelText("Bootstrap user OCID")).toHaveValue("ocid1.user.oc1..otmsimtyped");
 expect((screen.getByText("OCI administrator checklist") as HTMLElement).closest("details")).not.toHaveAttribute("open");
});

// Only exact observed identities and the inventory fingerprint cross the adoption command boundary.
it("requires owner mapping plus both consents for an existing-user import",async()=>{
 const c=mount({...verified,origin:"import",import_review:importReview,available_actions:["start_setup","refresh_import_inventory"]});
 const selects=await screen.findAllByRole("combobox");
 await userEvent.selectOptions(selects[0],"owner");
 await userEvent.selectOptions(selects[1],"member");
 const start=screen.getByRole("button",{name:"Start setup"});
 await userEvent.click(screen.getByRole("checkbox",{name:/I confirm the exact temporary/}));
 expect(start).toBeDisabled();
 await userEvent.click(screen.getByRole("checkbox",{name:/I reviewed the selected identities/}));
 expect(start).toBeEnabled();
 await userEvent.click(start);
 await waitFor(()=>expect(c.write).toHaveBeenCalledWith(identifier,expect.objectContaining({action:"start_setup",confirm_cleanup:true,import_adoption:{inventory_hash:importReview.inventory_hash,lifecycle_confirmed:true,members:[{user_ocid:"user-owner",person_id:"owner"},{user_ocid:"user-member",person_id:"member"}]}}),expect.any(AbortSignal)));
});

// A rejected inventory review points to fresh provider discovery without discarding retry inputs.
it("explains how to recover an existing-user review failure",async()=>{
 const c=mount({...verified,origin:"import",import_review:importReview,available_actions:["start_setup","refresh_import_inventory"]});
 const selects=await screen.findAllByRole("combobox");
 await userEvent.selectOptions(selects[0],"owner");
 await userEvent.click(screen.getByRole("checkbox",{name:/I confirm the exact temporary/}));
 await userEvent.click(screen.getByRole("checkbox",{name:/I reviewed the selected identities/}));
 c.write.mockRejectedValueOnce(new ApiError(409));
 await userEvent.click(screen.getByRole("button",{name:"Start setup"}));
 await screen.findByText(/If existing access changed, choose Refresh existing users/);
 expect(selects[0]).toHaveValue("owner");
 await userEvent.click(screen.getByRole("button",{name:"Refresh existing users"}));
 expect(c.write).toHaveBeenLastCalledWith(identifier,expect.objectContaining({action:"refresh_import_inventory"}),expect.any(AbortSignal));
});


// Real OCI handoff binds the observed child and never presents the simulator autofill helper.
it("uses the exact observed OCI child with nullable synthetic handoff", async () => {
  const child = "ocid1.tenancy.oc1..syntheticchild";
  const c = mount({...base, provider_mode:"oci", suggested_handoff:null,
    created_tenancy_ocid:child, oracle_account_contact:"pilot@example.com"});
  const field = await screen.findByRole("textbox", {name:"Tenancy OCID"});
  expect(field).toHaveValue(child); expect(field).toHaveAttribute("readonly");
  expect(screen.queryByText(child, {selector:"code"})).toBeNull();
  expect(screen.queryByRole("button",{name:"Use simulated handoff"})).toBeNull();
  expect(screen.queryByText(/Real OCI resources|laptop pilot/)).not.toBeInTheDocument();
  await userEvent.type(screen.getByLabelText("Bootstrap user OCID"), "ocid1.user.oc1..syntheticbootstrap");
  await userEvent.type(screen.getByLabelText("Activation administrator user OCID"), "ocid1.user.oc1..syntheticactivation");
  await userEvent.click(screen.getByRole("button",{name:"Verify handoff"}));
  expect(c.write).toHaveBeenCalledWith(identifier, expect.objectContaining({action:"verify_handoff",
    handoff:{tenancy_ocid:child,bootstrap_user_ocid:"ocid1.user.oc1..syntheticbootstrap",
      activation_user_ocid:"ocid1.user.oc1..syntheticactivation"}}),expect.any(AbortSignal));
});

// Worker revisions and a lost response preserve user-entered IDs and the original complete command.
it("preserves OCI handoff and retry payload across an ordinary polling revision", async () => {
  const view:OnboardingView={...base,provider_mode:"oci",suggested_handoff:null,
    created_tenancy_ocid:"ocid1.tenancy.oc1..syntheticchild"};
  const c=mount(view); c.write.mockRejectedValueOnce(new Error("synthetic lost response"));
  await userEvent.type(await screen.findByLabelText("Bootstrap user OCID"),"ocid1.user.oc1..syntheticbootstrap");
  await userEvent.type(screen.getByLabelText("Activation administrator user OCID"),"ocid1.user.oc1..syntheticactivation");
  await userEvent.click(screen.getByRole("button",{name:"Verify handoff"}));
  await screen.findByRole("alert");
  await act(async()=>{c.client.setQueryData(["onboarding",identifier],{...view,revision:3});});
  expect(screen.getByLabelText("Bootstrap user OCID")).toHaveValue("ocid1.user.oc1..syntheticbootstrap");
  await userEvent.click(screen.getByRole("button",{name:"Verify handoff"}));
  expect(c.write.mock.calls[1][1]).toEqual(c.write.mock.calls[0][1]);
  expect(c.write.mock.calls[1][1].revision).toBe(2);
});

// A verified cloud child awaiting local registration must continue polling before offering handoff.
it("polls machine waiting and offers handoff only after pending registration", async () => {
  const waiting:OnboardingView={...base,provider_mode:"oci",suggested_handoff:null,
    machine_wait:true,available_actions:[]};
  const c=mount(waiting);
  const refresh=vi.spyOn(c.client,"invalidateQueries");
  expect(await screen.findByRole("heading",{name:"Waiting for OCI"})).toBeVisible();
  await screen.findByText(/Waiting for OCI tenancy setup and registration/);
  expect(screen.queryByRole("heading",{name:"Administrator action required"})).toBeNull();
  expect(screen.queryByRole("button",{name:"Verify handoff"})).toBeNull();
  refresh.mockClear();
  c.read.mockResolvedValue({...waiting,revision:3,machine_wait:false,
    created_tenancy_ocid:"ocid1.tenancy.oc1..syntheticchild",available_actions:["verify_handoff"]});
  await waitFor(()=>expect(screen.getByRole("button",{name:"Verify handoff"})).toBeVisible(),{timeout:3000});
  expect(screen.getByRole("heading",{name:"Administrator action required"})).toBeVisible();
  expect(refresh).toHaveBeenCalledWith({queryKey:["operations","detail",identifier]});
  expect(c.read.mock.calls.length).toBeGreaterThan(1);
});

// A paused OCI review must gain and lose controls as responsibility changes in another session.
it("refreshes setup authority in an already open OCI review",async()=>{
  vi.useFakeTimers();
  const allowed:OnboardingView={...verified,provider_mode:"oci",can_act:true};
  const c=mount(allowed);
  const refresh=vi.spyOn(c.client,"invalidateQueries");
  await act(async()=>{await vi.advanceTimersByTimeAsync(1);});
  const confirmation=screen.getByRole("checkbox",{name:/I confirm the exact temporary accounts/});
  confirmation.focus();
  expect(confirmation).toHaveFocus();
  refresh.mockClear();
  c.read.mockResolvedValue({...allowed,revision:5,can_act:false,available_actions:[]});
  await act(async()=>{await vi.advanceTimersByTimeAsync(5001);});
  expect(screen.queryByRole("button",{name:"Start setup"})).toBeNull();
  expect(screen.getByRole("status")).toHaveFocus();
  expect(refresh).toHaveBeenCalledWith({queryKey:["operations","detail",identifier]});
  c.read.mockResolvedValue({...allowed,revision:6});
  await act(async()=>{await vi.advanceTimersByTimeAsync(5001);});
  expect(screen.getByRole("button",{name:"Start setup"})).toBeDisabled();
  expect(c.write).not.toHaveBeenCalled();
});

// The same server-fenced retry can recover reads or local registration without another child create.
it("offers a secondary OCI current-step retry and truthful cancellation", async () => {
  const c=mount({...base,provider_mode:"oci",suggested_handoff:null,phase:"blocked",
    state:"needs_attention",issue_code:"OCI_REGISTRY_UNAVAILABLE",available_actions:["retry_oci"]});
  const button=await screen.findByRole("button",{name:"Retry current step"});
  expect(button).toHaveClass("secondary");
  await userEvent.click(button);
  expect(c.write).toHaveBeenCalledWith(identifier,expect.objectContaining({action:"retry_oci"}),expect.any(AbortSignal));
  await waitFor(()=>expect(button).not.toBeDisabled());
  await act(async()=>{c.client.setQueryData(["onboarding",identifier],{...base,
    provider_mode:"oci",suggested_handoff:null,phase:"cancelled",state:"cancelled",available_actions:[]});});
  expect(await screen.findByText(/Review the OCI resources and operation history/)).toBeInTheDocument();
  expect(screen.queryByText(/No OCI resources were changed/)).toBeNull();
});

// A definitive stale revision discards the rejected command while preserving user-entered IDs.
it("recovers OCI revision conflicts without repeating the stale body", async () => {
 const view:OnboardingView={...base,provider_mode:"oci",suggested_handoff:null,
   created_tenancy_ocid:"ocid1.tenancy.oc1..syntheticchild"};
 const c=mount(view);c.write.mockRejectedValueOnce(new ApiError(409));
 await userEvent.type(await screen.findByLabelText("Bootstrap user OCID"),"ocid1.user.oc1..syntheticbootstrap");
 await userEvent.type(screen.getByLabelText("Activation administrator user OCID"),"ocid1.user.oc1..syntheticactivation");
 await userEvent.click(screen.getByRole("button",{name:"Verify handoff"}));
 await screen.findByText(/Setup changed. Refresh setup/);
 c.read.mockResolvedValue({...view,revision:4});
 await userEvent.click(screen.getByRole("button",{name:"Refresh setup"}));
 await waitFor(()=>expect(c.read).toHaveBeenCalledTimes(2));
 await userEvent.click(screen.getByRole("button",{name:"Verify handoff"}));
 const first=c.write.mock.calls[0][1],second=c.write.mock.calls[1][1];
 expect(second.revision).toBe(4);expect(second.handoff).toEqual(first.handoff);
 expect(second.client_request_key).not.toBe(first.client_request_key);
});

// Both OCI entry points show the public key and the same Console upload before verification.
it.each(["create","import"] as const)("shows the Console public-key instructions for %s", async (origin) => {
 mount({...base,origin,provider_mode:"oci",suggested_handoff:null,public_key:"synthetic-public-key",machine_wait:true,available_actions:[]});
 expect(await screen.findByLabelText("Public API key (PEM)")).toHaveValue("synthetic-public-key");
 await userEvent.click(screen.getByText("OCI administrator checklist"));
 expect(screen.getByText("Attach the app-provided public key.")).toBeVisible();
 expect(screen.getByRole("link",{name:"Upload an API public key"})).toBeVisible();
 expect(screen.queryByLabelText("Upload public key command")).toBeNull();
 expect(screen.queryByRole("button",{name:"Verify handoff"})).toBeNull();
});

// Observation failure cannot hide the already prepared public key or activation guide.
it("retains preparation while OCI observation is blocked",async()=>{
 mount({...base,provider_mode:"oci",suggested_handoff:null,phase:"blocked",state:"needs_attention",
   public_key:"synthetic-public-key",issue_code:"OCI_CREATION_OBSERVATION_UNAVAILABLE",available_actions:["retry_oci"]});
 expect(await screen.findByLabelText("Public API key (PEM)")).toHaveValue("synthetic-public-key");
 expect(screen.getByText("OCI administrator checklist")).toBeVisible();
 expect(screen.queryByRole("button",{name:"Verify handoff"})).toBeNull();
});

// Child-specific qualification is a deliberate pending checkpoint and never offers a setup write.
it("explains the first-child qualification hold without a failed-check claim",async()=>{
 mount({...base,provider_mode:"oci",suggested_handoff:null,phase:"review",state:"waiting",
   issue_code:"OCI_SETUP_QUALIFICATION_REQUIRED",available_actions:[],can_act:false});
 expect(await screen.findByRole("heading",{name:"Setup paused"})).toBeVisible();
 expect(screen.queryByText(/child-specific OCI qualification/)).not.toBeInTheDocument();
 expect(screen.queryByText(/responsible administrator must complete/)).toBeNull();
 expect(screen.queryByRole("button",{name:"Start setup"})).toBeNull();
 expect(screen.queryByText(/A required check did not pass/)).toBeNull();
});

// An unstarted failure is explicit; the operator resumes the saved request rather than a new create.
it("labels a never-dispatched preflight retry as real creation and hides the OCI checklist",async()=>{
 const c=mount({...base,provider_mode:"oci",suggested_handoff:null,public_key:null,
   phase:"blocked",state:"needs_attention",issue_code:"OCI_CREATION_PREFLIGHT_BLOCKED",available_actions:["retry_creation"]});
 expect(await screen.findByText(/Creation stopped before preparing a Vault credential/)).toBeVisible();
 expect(screen.queryByText("OCI administrator checklist")).toBeNull();
 const retry=screen.getByRole("button",{name:"Retry creation"});
 expect(retry).toHaveClass("primary");
 await userEvent.click(retry);
 expect(c.write).toHaveBeenCalledWith(identifier,expect.objectContaining({action:"retry_creation",revision:base.revision}),expect.any(AbortSignal));
});

// Pausing setup invalidates consent even if the child, accounts and review phase are unchanged.
it("requires fresh OCI setup consent after availability changes and keeps retirement conditional", async()=>{
  const view:OnboardingView={...verified,provider_mode:"oci",suggested_handoff:null,
    created_tenancy_ocid:handoff.tenancy_ocid};
  const c=mount(view);
  const checkbox=await screen.findByRole("checkbox",{name:/I confirm the exact temporary accounts/});
  expect(screen.getByRole("heading",{name:"Temporary access to retire"})).toBeVisible();
  expect(screen.queryByText("Parent tenancy",{exact:true})).toBeNull();
  expect(screen.queryByText("Identity domain",{exact:true})).toBeNull();
  expect(screen.getByText("Home region",{exact:true})).toBeVisible();
  expect(screen.getByText(/After permanent automation and owner\/recovery access are verified/)).toBeVisible();
  await userEvent.click(checkbox);
  expect(screen.getByRole("button",{name:"Start setup"})).toBeEnabled();
  await act(async()=>{c.client.setQueryData(["onboarding",identifier],{...view,
    available_actions:[],issue_code:"OCI_SETUP_QUALIFICATION_REQUIRED"});});
  await waitFor(()=>expect(screen.queryByRole("button",{name:"Start setup"})).toBeNull());
  await act(async()=>{c.client.setQueryData(["onboarding",identifier],view);});
  expect(await screen.findByRole("checkbox",{name:/I confirm the exact temporary accounts/})).not.toBeChecked();
  expect(screen.getByRole("button",{name:"Start setup"})).toBeDisabled();
  await userEvent.click(screen.getByRole("checkbox"));
  await userEvent.click(screen.getByRole("button",{name:"Start setup"}));
  const payload=c.write.mock.calls[0][1];
  expect(payload).toMatchObject({action:"start_setup",confirm_cleanup:true});
  expect(payload).not.toHaveProperty("confirm_setup");
});

// Failed read-only verification explains the exact same-child correction instead of resubmission.
it("explains how to correct failed OCI handoff without another tenancy",async()=>{
  mount({...base,provider_mode:"oci",suggested_handoff:null,phase:"blocked",
    state:"needs_attention",created_tenancy_ocid:handoff.tenancy_ocid,
    issue_code:"OCI_HANDOFF_BLOCKED"});
  expect(await screen.findByText(/check the user OCIDs, the app-provided public key/)).toBeVisible();
  expect(screen.getByRole("button",{name:"Verify handoff"})).toBeEnabled();
  expect(screen.queryByRole("button",{name:"Retry creation"})).toBeNull();
});
