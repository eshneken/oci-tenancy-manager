import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { PersonActions, refreshOrganization } from "../src/PersonActions";
import { OrganizationReviews } from "../src/OrganizationReviews";
import { Tenancies } from "../src/Tenancies";
import { api, ApiError, WorkflowError } from "../src/api";
import type {
  AssociationView,
  PersonWorkflow,
  ReviewDirectory,
  ReviewView,
  RequiredUsersDirectory,
  TenancyDetail,
  TenancyDirectory,
  TenancyView,
  OperationDetail,
} from "../src/contracts";

const id = "11111111-1111-4111-8111-111111111111";
const other = "22222222-2222-4222-8222-222222222222";
const op = "33333333-3333-4333-8333-333333333333";
const time = "2026-10-30T12:00:00Z";
const employee = {
  id,
  name: "Synthetic <employee>",
  email: "employee@example.test",
};

// Model the existing safe operation projection; no test invents a provider or tenancy write API.
function createProgress(state: "queued"|"failed"|"needs_attention"|"waiting", code: string): OperationDetail {
  return {
    operation: {id: op, kind: "organization_action", state, stage: "Create OCI tenancy",
      accepted_at: time, updated_at: time, completed_at: state === "failed" ? time : null,
      initiated_by: "Synthetic operator", target_tenancy_ocid: null, provider_mode: "oci"},
    creation_correction: code === "OCI_CREATE_NAME_TAKEN" ? {person_id:id,name:"takenchild",home_region:"us-phoenix-1",tenancy_kind:"shared"} : null,
    steps: [{step_key: "oci:create_child",state: code === "OCI_CREATE_ACCEPTED" ? "verified" : "needs_attention",
      attempt_number: 1, safe_code: code, verified_at: null}], events: [], events_limited: false,
  };
}
const recipient = { id: other, name: "New owner", email: "owner@example.test" };
const tenant: TenancyView = {
  id,
  name: "Shared workspace",
  tenancy_ocid: "ocid1.tenancy.oc1..otmsimchild",
  parent_tenancy_ocid: "ocid1.tenancy.oc1..otmsimparent",
  home_region: "us-ashburn-1",
  kind: "shared",
  status: "active",
  origin: "create",
  provider_mode: "simulated",
  owner_person_id: id,
  owner_name: employee.name,
  owner_email: employee.email,
  manager_name: "Manager",
  leader_name: "Leader",
  lob_name: "Test LOB",
  member_count: 2,
  operation_id: op,
  operation_state: "succeeded",
  verified_at: time,
  created_at: time,
  cleanup_count: 1,
};
const association: AssociationView = {
  id,
  person_id: id,
  tenancy_id: id,
  tenancy_name: tenant.name,
  tenancy_kind: "shared",
  tenancy_status: "active",
  role: "owner",
  status: "active",
  compartment_ocid: "ocid1.compartment.oc1..otmsimchild",
  compartment_name: "Employee sandbox",
  cleanup_required: false,
  user_ocid: "ocid1.user.oc1..otmsimpersonal",
  operation_id: null,
  actions: ["transfer", "keep"],
};
const preview: PersonWorkflow = {
  current_baseline: {id,version_number:1,edit_revision:2,created_by:"test",created_at:time,published_by:"test",published_by_name:"Example administrator",published_at:time,publication_mode:"simulated",content_hash:"a".repeat(64),content:{policy_statements:["Allow example"],quota_statements:["set example quota"],monthly_budget_amount:"250.0000",budget_currency:"USD"}},
  creation_regions: [
    { identifier: "us-ashburn-1", name: "US East (Ashburn)" },
    { identifier: "us-phoenix-1", name: "US West (Phoenix)" },
  ],
  context: {
    applied_version_id: id,
    proposed_version_id: other,
    configuration_id: op,
    registry_revision: 1,
  },
  person: employee,
  review: null,
  source_present: true,
  is_manager: false,
  directory_status: "included",
  pending_operation_id: null,
  provider_mode: "simulated",
  actions: [
    "create_tenancy",
    "import_tenancy",
    "join_shared",
    "no_tenancy_required",
    "merge",
  ],
  associations: [],
  shared_tenancies: [tenant],
  transfer_recipients: [recipient],
  merge_partners: [recipient],
};
const detail: TenancyDetail = {
  tenancy: tenant,
  people: [employee],
  memberships: [association],
  compartment_parents: [{ name: "Projects", ocid: tenant.tenancy_ocid }],
};
const inventory: TenancyDirectory = {
  provider_mode: "simulated",
  items: [tenant],
  total: 26,
  page: 1,
  pages: 3,
  page_size: 10,
  total_tenancies: 26,
  individual_count: 20,
  shared_count: 6,
  pending_count: 0,
  issue_count: 0,
};
const review: ReviewView = {
  id,
  kind: "TENANCY_SETUP_REVIEW",
  category: "actionable",
  status: "open",
  person_id: id,
  name: employee.name,
  email: employee.email,
  first_seen_at: time,
  last_seen_at: time,
  resolved_at: null,
  resolution: null,
  operation_id: null,
  data: {},
};
const reviews: ReviewDirectory = {
  items: [review],
  total: 26,
  page: 1,
  pages: 3,
  page_size: 10,
  actionable_count: 26,
  history_count: 5,
  informational_count: 3,
};

// Keep independent caches so acceptance invalidation cannot leak one synthetic person's data into another test.
function mount(element: React.ReactNode) {
  vi.spyOn(api, "refreshAllData").mockResolvedValue({tenancy_count:0,categories:[]});
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return {
    ...render(
      <QueryClientProvider client={client}>{element}</QueryClientProvider>,
    ),
    client,
  };
}

// Real controls construct commands; the server boundary is stubbed without replacing form or query behavior.
function dialog(
  data: PersonWorkflow = preview,
  initialAction?: PersonWorkflow["actions"][number],
) {
  vi.spyOn(api, "personWorkflow").mockResolvedValue(data);
  vi.spyOn(api, "tenancy").mockResolvedValue(detail);
  if (data.provider_mode === "oci") vi.spyOn(api, "operation").mockResolvedValue(createProgress("waiting", "OCI_CREATE_ACCEPTED"));
  const submit = vi.spyOn(api, "organizationAction").mockResolvedValue({
    operation_id: op,
    state: "queued",
    provider_mode: "simulated",
    accepted_at: time,
  });
  const navigate = vi.fn(),
    expired = vi.fn(),
    onClose = vi.fn();
  return {
    ...mount(
      <PersonActions
        personId={id}
        initialAction={initialAction}
        expired={expired}
        navigate={navigate}
        onClose={onClose}
      />,
    ),
    submit,
    navigate,
    expired,
    onClose,
  };
}

// Labels remain accessible and literal employee values are rendered as text, never markup.
describe("Organization action dialogs", () => {
  // General entry never infers an action, even if creation is the only currently available choice.
  it("requires an explicit action before showing fields or enabling submission", async () => {
    const c = dialog({ ...preview, actions: ["create_tenancy"] });
    const control = await screen.findByLabelText("Action");
    expect(control).toHaveValue("");
    expect(screen.getByRole("button", { name: "Continue" })).toBeDisabled();
    expect(screen.queryByLabelText("Tenancy type")).toBeNull();
    fireEvent.submit(control.closest("form")!);
    expect(c.submit).not.toHaveBeenCalled();
    await userEvent.selectOptions(control, "create_tenancy");
    expect(screen.getByLabelText("Tenancy type")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Create tenancy" }),
    ).toBeDisabled();
    await userEvent.type(
      screen.getByLabelText("Requested tenancy name"),
      "example-child-1",
    );
    await userEvent.selectOptions(
      screen.getByLabelText("Home region"),
      "us-phoenix-1",
    );
    expect(
      screen.getByRole("button", { name: "Create tenancy" }),
    ).toBeEnabled();
    await userEvent.selectOptions(control, "");
    expect(screen.getByRole("button", { name: "Continue" })).toBeDisabled();
  });

  // A registry name conflict rejects admission without dismissing the form or losing other choices.
  it("keeps create choices and retries a corrected name after a definitive registry conflict", async () => {
    const c = dialog(preview, "create_tenancy");
    c.submit.mockRejectedValueOnce(
      new WorkflowError(409, "DISTINCT_TENANCY_NAME_REQUIRED"),
    );
    const name = await screen.findByLabelText("Requested tenancy name");
    await userEvent.type(name, "takenchild");
    await userEvent.selectOptions(
      screen.getByLabelText("Home region"),
      "us-phoenix-1",
    );
    await userEvent.selectOptions(
      screen.getByLabelText("Tenancy type"),
      "shared",
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Create tenancy" }),
    );
    await screen.findByText(/That tenancy name is taken/);
    expect(screen.queryByText("Operation accepted")).toBeNull();
    expect(c.onClose).not.toHaveBeenCalled();
    expect(name).toHaveValue("takenchild");
    await waitFor(() => expect(name).toHaveFocus());
    expect(screen.getByLabelText("Home region")).toHaveValue("us-phoenix-1");
    expect(screen.getByLabelText("Tenancy type")).toHaveValue("shared");
    await userEvent.clear(name);
    await userEvent.type(name, "availablechild");
    await userEvent.click(
      screen.getByRole("button", { name: "Create tenancy" }),
    );
    await screen.findByText("Operation accepted");
    const first = c.submit.mock.calls[0][0],
      second = c.submit.mock.calls[1][0];
    expect(second).toEqual(
      expect.objectContaining({
        name: "availablechild",
        home_region: "us-phoenix-1",
        tenancy_kind: "shared",
      }),
    );
    expect(second.client_request_key).not.toBe(first.client_request_key);
    expect(c.submit).toHaveBeenCalledTimes(2);
  });

  // Closing the error keeps the form, choices and rejected-name fence without another request.
  it("dismisses only the duplicate error and lets the operator edit the name", async () => {
    const c = dialog(preview, "create_tenancy");
    c.submit.mockRejectedValueOnce(new WorkflowError(409, "DISTINCT_TENANCY_NAME_REQUIRED"));
    await userEvent.type(await screen.findByLabelText("Requested tenancy name"), "takenchild");
    await userEvent.selectOptions(screen.getByLabelText("Home region"), "us-phoenix-1");
    await userEvent.click(screen.getByRole("button", { name: "Create tenancy" }));
    await screen.findByText(/That tenancy name is taken/);
    const requests = vi.mocked(api.personWorkflow).mock.calls.length;
    await userEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(c.onClose).not.toHaveBeenCalled();
    expect(c.container.querySelector("dialog")).toHaveAttribute("open");
    expect(screen.queryByText(/That tenancy name is taken/)).toBeNull();
    expect(screen.getByLabelText("Requested tenancy name")).toHaveValue("takenchild");
    expect(screen.getByLabelText("Requested tenancy name")).toHaveFocus();
    expect(screen.getByLabelText("Requested tenancy name")).toHaveAttribute("aria-invalid","true");
    expect(screen.getByLabelText("Home region")).toHaveValue("us-phoenix-1");
    expect(screen.getByRole("button",{name:"Create tenancy"})).toBeDisabled();
    await userEvent.clear(screen.getByLabelText("Requested tenancy name"));
    await userEvent.type(screen.getByLabelText("Requested tenancy name"),"differentchild");
    expect(screen.getByRole("button",{name:"Create tenancy"})).toBeEnabled();
    expect(api.personWorkflow).toHaveBeenCalledTimes(requests);
    expect(c.submit).toHaveBeenCalledTimes(1);
  });

  // An asynchronous provider rejection restores the same form and a changed name starts new work.
  it("corrects a confirmed OCI duplicate in place and retains the refreshed context", async () => {
    const c = dialog({...preview, provider_mode: "oci"});
    c.submit.mockResolvedValue({operation_id: op,state:"queued",provider_mode:"oci",accepted_at:time,name_availability_checked:true});
    let finish!: (result: OperationDetail) => void;
    vi.mocked(api.operation).mockReturnValue(new Promise(resolve => {finish=resolve;}));
    await userEvent.selectOptions(await screen.findByLabelText("Action"), "create_tenancy");
    let name = screen.getByLabelText("Requested tenancy name");
    await userEvent.type(name,"takenchild");
    await userEvent.selectOptions(screen.getByLabelText("Home region"),"us-phoenix-1");
    await userEvent.selectOptions(screen.getByLabelText("Tenancy type"),"shared");
    const refreshed = {...preview,provider_mode:"oci" as const,context:{...preview.context,registry_revision:99}};
    vi.mocked(api.personWorkflow).mockResolvedValue(refreshed);
    await userEvent.click(screen.getByRole("button",{name:"Create tenancy"}));
    await screen.findByText("Operation accepted");
    expect(screen.getByRole("link",{name:"View operation"})).toHaveAttribute("href","/operations/"+op);
    finish(createProgress("failed","OCI_CREATE_NAME_TAKEN"));
    await screen.findByText(/That tenancy name is taken/);
    name = screen.getByLabelText("Requested tenancy name");
    await waitFor(()=>expect(name).toHaveFocus());
    expect(name).toHaveValue("takenchild");
    expect(name).toHaveAttribute("aria-invalid","true");
    expect(name).toHaveAccessibleDescription(/That tenancy name is taken/);
    expect(screen.getByLabelText("Action")).toHaveValue("create_tenancy");
    expect(screen.getByLabelText("Home region")).toHaveValue("us-phoenix-1");
    expect(screen.getByLabelText("Tenancy type")).toHaveValue("shared");
    expect(screen.getByRole("button",{name:"Create tenancy"})).toBeDisabled();
    await userEvent.selectOptions(screen.getByLabelText("Tenancy type"),"individual");
    expect(screen.getByRole("button",{name:"Create tenancy"})).toBeDisabled();
    vi.mocked(api.operation).mockResolvedValue({...createProgress("waiting","OCI_CREATE_ACCEPTED"),operation:{...createProgress("waiting","OCI_CREATE_ACCEPTED").operation,id:other}});
    c.submit.mockResolvedValue({operation_id:other,state:"queued",provider_mode:"oci",accepted_at:time});
    await userEvent.clear(name);
    await userEvent.type(name,"availablechild");
    await userEvent.click(screen.getByRole("button",{name:"Create tenancy"}));
    await screen.findByText("Operation accepted");
    expect(screen.getByRole("link",{name:"View operation"})).toHaveAttribute("href","/operations/"+other);
    expect(c.submit).toHaveBeenCalledTimes(2);
    const [first,second]=c.submit.mock.calls.map(call=>call[0]);
    expect(second).toMatchObject({name:"availablechild",home_region:"us-phoenix-1",context:refreshed.context});
    expect(second.client_request_key).not.toBe(first.client_request_key);
  });

  // A successful quick preflight offers the linked receipt without waiting on the worker's Vault step.
  it("shows the checked queued receipt immediately and permits closing it", async () => {
    const c = dialog({...preview, provider_mode: "oci",
      current_baseline: {...preview.current_baseline!, publication_mode: "oci"}}, "create_tenancy");
    c.submit.mockResolvedValue({operation_id:op,state:"queued",provider_mode:"oci",accepted_at:time,name_availability_checked:true});
    vi.mocked(api.operation).mockReturnValue(new Promise(()=>undefined));
    expect(await screen.findByText(/Selected baseline:/)).not.toHaveTextContent("simulated");
    await userEvent.type(screen.getByLabelText("Requested tenancy name"),"availablechild");
    await userEvent.selectOptions(screen.getByLabelText("Home region"),"us-phoenix-1");
    await userEvent.click(screen.getByRole("button",{name:"Create tenancy"}));
    await screen.findByText("Operation accepted");
    expect(screen.getByRole("link",{name:"View operation"})).toHaveAttribute("href","/operations/"+op);
    await userEvent.click(screen.getByRole("button",{name:"Done"}));
    expect(c.onClose).toHaveBeenCalledOnce();
    expect(c.submit).toHaveBeenCalledOnce();
  });

  // A failed lookup never turns into an operation receipt and preserves the editable form.
  it("keeps an unavailable preflight in the form without claiming creation", async () => {
    const c = dialog({...preview,provider_mode:"oci"}, "create_tenancy");
    c.submit.mockRejectedValue(new WorkflowError(409,"OCI_NAME_CHECK_UNAVAILABLE"));
    await userEvent.type(await screen.findByLabelText("Requested tenancy name"),"availablechild");
    await userEvent.selectOptions(screen.getByLabelText("Home region"),"us-phoenix-1");
    await userEvent.click(screen.getByRole("button",{name:"Create tenancy"}));
    await screen.findByText(/OCI name availability could not be checked/);
    expect(screen.queryByText("Operation accepted")).toBeNull();
    expect(screen.getByLabelText("Requested tenancy name")).toHaveValue("availablechild");
    expect(screen.getByRole("button",{name:"Create tenancy"})).toBeEnabled();
    expect(api.operation).not.toHaveBeenCalled();
  });

  // A lost status response has a bounded wait and keeps the original operation instead of resending.
  it("bounds initial creation waiting and preserves the exact reconciliation link", async () => {
    const c=dialog({...preview,provider_mode:"oci"},"create_tenancy");
    c.submit.mockResolvedValue({operation_id:op,state:"queued",provider_mode:"oci",accepted_at:time});
    vi.mocked(api.operation).mockReturnValue(new Promise(()=>{}));
    await userEvent.type(await screen.findByLabelText("Requested tenancy name"),"syntheticchild");
    await userEvent.selectOptions(screen.getByLabelText("Home region"),"us-phoenix-1");
    vi.useFakeTimers();
    try {
      await act(async()=>{fireEvent.click(screen.getByRole("button",{name:"Create tenancy"}));});
      expect(screen.getByRole("button",{name:"Cancel"})).toBeDisabled();
      fireEvent(screen.getByRole("dialog"),new Event("cancel",{bubbles:true,cancelable:true}));
      expect(c.onClose).not.toHaveBeenCalled();
      await act(async()=>{await vi.advanceTimersByTimeAsync(60000);});
      expect(screen.getByText("Creation could not be confirmed")).toBeInTheDocument();
      expect(screen.getByRole("link",{name:"View operation"})).toHaveAttribute("href","/operations/"+op);
      expect(c.submit).toHaveBeenCalledTimes(1);
    } finally {vi.useRealTimers();}
  });

  // A correction read finishing after the timeout cannot erase the retained reconciliation link.
  it("ignores a late duplicate preview after its exact creation wait has expired",async()=>{
    const data={...preview,provider_mode:"oci" as const};
    const c=dialog(data,"create_tenancy");
    c.submit.mockResolvedValue({operation_id:op,state:"queued",provider_mode:"oci",accepted_at:time});
    vi.mocked(api.operation).mockResolvedValue(createProgress("failed","OCI_CREATE_NAME_TAKEN"));
    await userEvent.type(await screen.findByLabelText("Requested tenancy name"),"takenchild");
    await userEvent.selectOptions(screen.getByLabelText("Home region"),"us-phoenix-1");
    let finish!: (value:PersonWorkflow)=>void;
    vi.mocked(api.personWorkflow).mockReturnValue(new Promise(resolve=>{finish=resolve;}));
    vi.useFakeTimers();
    try {
      await act(async()=>{fireEvent.click(screen.getByRole("button",{name:"Create tenancy"}));await vi.advanceTimersByTimeAsync(0);});
      await act(async()=>{await vi.advanceTimersByTimeAsync(60000);});
      expect(screen.getByText("Creation could not be confirmed")).toBeInTheDocument();
      await act(async()=>{finish(data);await vi.advanceTimersByTimeAsync(0);});
      expect(screen.getByText("Creation could not be confirmed")).toBeInTheDocument();
      expect(screen.queryByLabelText("Requested tenancy name")).toBeNull();
      expect(screen.getByRole("link",{name:"View operation"})).toHaveAttribute("href","/operations/"+op);
      expect(c.submit).toHaveBeenCalledTimes(1);
    } finally {vi.useRealTimers();}
  });

  // Missing proof, transport failures and ambiguous creates never reopen creation or resend it.
  it.each(["uncertain","read_failed","malformed","unsettled"])("retains the operation for %s OCI results", async outcome => {
    const c=dialog({...preview,provider_mode:"oci"},"create_tenancy");
    c.submit.mockResolvedValue({operation_id:op,state:"queued",provider_mode:"oci",accepted_at:time});
    if(outcome==="read_failed")vi.mocked(api.operation).mockRejectedValue(new Error("read unavailable"));
    else if(outcome==="malformed")vi.mocked(api.operation).mockResolvedValue({} as OperationDetail);
    else vi.mocked(api.operation).mockResolvedValue(createProgress("needs_attention",outcome==="unsettled"?"OCI_CREATE_NAME_TAKEN":"OCI_CREATE_UNCERTAIN"));
    await userEvent.type(await screen.findByLabelText("Requested tenancy name"),"syntheticchild");
    await userEvent.selectOptions(screen.getByLabelText("Home region"),"us-phoenix-1");
    await userEvent.click(screen.getByRole("button",{name:"Create tenancy"}));
    await screen.findByText("Creation could not be confirmed");
    expect(screen.getByRole("link",{name:"View operation"})).toHaveAttribute("href","/operations/"+op);
    expect(screen.queryByText("Operation accepted")).toBeNull();
    expect(screen.queryByLabelText("Requested tenancy name")).toBeNull();
    expect(c.submit).toHaveBeenCalledTimes(1);
  });

  // A stale or unavailable task link cannot fall back to a different available operation.
  it("keeps the placeholder when a requested task is unavailable", async () => {
    dialog(preview, "transfer_owner");
    expect(await screen.findByLabelText("Action")).toHaveValue("");
    expect(screen.getByRole("button", { name: "Continue" })).toBeDisabled();
  });

  // Create/import share fields but only import carries the exact existing tenancy OCID.
  it("submits create and import fields and preserves accepted receipts through invalidation", async () => {
    const c = dialog();
    await userEvent.selectOptions(
      await screen.findByLabelText("Action"),
      "create_tenancy",
    );
    await userEvent.selectOptions(
      screen.getByLabelText("Tenancy type"),
      "shared",
    );
    await userEvent.selectOptions(
      screen.getByLabelText("Action"),
      "import_tenancy",
    );
    fireEvent.change(screen.getByLabelText("Simulated tenancy OCID"), {
      target: { value: "ocid1.tenancy.oc1..otmsimimport" },
    });
    await userEvent.click(
      screen.getByRole("button", { name: "Import tenancy" }),
    );
    expect(await screen.findByText("Operation accepted")).toBeInTheDocument();
    expect(c.submit).toHaveBeenCalledWith(
      expect.objectContaining({
        action: "import_tenancy",
        tenancy_kind: "shared",
        import_ocid: "ocid1.tenancy.oc1..otmsimimport",
      }),
      expect.any(AbortSignal),
    );
    expect(c.container.querySelector("employee")).toBeNull();
    await userEvent.click(screen.getByRole("link", { name: "View operation" }));
    expect(c.navigate).toHaveBeenCalledWith("/operations/" + op);
    expect(c.onClose).toHaveBeenCalled();
  });

  // Existing parents are fetched and selected explicitly, and retry is available after discovery failure.
  it("loads shared parents, retries discovery, and submits the exact selected compartment", async () => {
    const c = dialog();
    vi.mocked(api.tenancy).mockRejectedValueOnce(new Error("private"));
    await screen.findByLabelText("Action");
    await userEvent.selectOptions(
      screen.getByLabelText("Action"),
      "join_shared",
    );
    await userEvent.selectOptions(screen.getByLabelText("Shared tenancy"), id);
    await userEvent.click(
      await screen.findByRole("button", { name: "Retry compartments" }),
    );
    await waitFor(() =>
      expect(
        screen.getByLabelText("Existing parent compartment"),
      ).toBeEnabled(),
    );
    await userEvent.selectOptions(
      screen.getByLabelText("Existing parent compartment"),
      tenant.tenancy_ocid,
    );
    fireEvent.change(screen.getByLabelText("Employee compartment name"), {
      target: { value: "Project A" },
    });
    expect(
      screen.getByText("Selected parent: " + tenant.tenancy_ocid),
    ).toBeInTheDocument();
    await userEvent.click(
      screen.getByRole("button", { name: "Add to shared tenancy" }),
    );
    await screen.findByText("Operation accepted");
    expect(c.submit).toHaveBeenCalledWith(
      expect.objectContaining({
        action: "join_shared",
        tenancy_id: id,
        parent_compartment_ocid: tenant.tenancy_ocid,
        compartment_name: "Project A",
      }),
      expect.any(AbortSignal),
    );
  });

  // A preselected OCI tenancy waits for the authenticated preview before loading its live picker.
  it("loads live OCI compartments after a delayed preselected shared member preview", async () => {
    let finishPreview!: (view: PersonWorkflow) => void;
    vi.spyOn(api, "personWorkflow").mockReturnValue(new Promise(resolve => { finishPreview = resolve; }));
    const workload = {ocid:"ocid1.compartment.oc1..syntheticworkloads",name:"Workloads"};
    const ociTenant = {...tenant,provider_mode:"oci" as const};
    const selected = vi.spyOn(api, "tenancy").mockResolvedValue({
      ...detail,tenancy:ociTenant,compartment_parents:[...detail.compartment_parents,workload],
    });
    const submit = vi.spyOn(api, "organizationAction").mockResolvedValue({
      operation_id:op,state:"queued",provider_mode:"oci",accepted_at:time,
    });
    mount(<PersonActions personId={id} tenancyId={id} initialAction="join_shared"
      expired={vi.fn()} navigate={vi.fn()} onClose={vi.fn()}/>);
    expect(selected).not.toHaveBeenCalled();
    finishPreview({...preview,provider_mode:"oci",shared_tenancies:[ociTenant]});
    expect(await screen.findByRole("option", {
      name:`Workloads · ocid.compartment...${workload.ocid.slice(-10)}`,
    })).toHaveValue(workload.ocid);
    expect(screen.getByRole("option", {
      name:`Projects · ocid.tenancy...${tenant.tenancy_ocid.slice(-10)}`,
    })).toHaveValue(tenant.tenancy_ocid);
    expect(selected).toHaveBeenCalledWith(id,expect.any(AbortSignal),true);
    await userEvent.selectOptions(screen.getByLabelText("Compartment assignment"),"existing");
    const picker=screen.getByLabelText("Existing compartment");
    expect(picker.querySelector(`option[value="${tenant.tenancy_ocid}"]`)).toBeNull();
    await userEvent.selectOptions(picker,workload.ocid);
    expect(screen.getByText("Selected compartment: " + workload.ocid)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button",{name:"Add to shared tenancy"}));
    await screen.findByText("Operation accepted");
    expect(submit).toHaveBeenCalledWith(expect.objectContaining({
      tenancy_id:id,existing_compartment_ocid:workload.ocid,
    }),expect.any(AbortSignal));
  });

  // Offboarding requires a complete association plan and explicit manager/shared impact acknowledgment.
  it.each(["simulated", "oci"] as const)("plans mixed associations in %s", async (mode) => {
    const personal = {
      ...association,
      id: other,
      tenancy_id: other,
      tenancy_name: "Personal child",
      tenancy_kind: "individual" as const,
      actions: ["delete", "transfer", "keep"] as AssociationView["actions"],
    };
    const c = dialog({
      ...preview,
      provider_mode: mode,
      is_manager: true,
      actions: ["offboard_person"],
      associations: [association, personal],
    });
    await userEvent.selectOptions(
      await screen.findByLabelText("Action"),
      "offboard_person",
    );
    const first = await screen.findByLabelText("Action for " + tenant.name);
    fireEvent.submit(first.closest("form")!);
    expect(c.submit).not.toHaveBeenCalled();
    expect(screen.getByRole("button", {name:"Offboard employee"})).toBeDisabled();
    await userEvent.selectOptions(first, "transfer");
    await userEvent.selectOptions(
      screen.getByLabelText("New owner for " + tenant.name),
      other,
    );
    await userEvent.selectOptions(
      screen.getByLabelText("Action for Personal child"),
      "delete",
    );
    await userEvent.click(screen.getByLabelText(/This employee is a manager/));
    await userEvent.click(
      screen.getByLabelText(/I reviewed the shared tenancy impact/),
    );
    expect(screen.queryByLabelText(/Reason/)).toBeNull();
    if (mode === "oci") expect(screen.getByText(/removes all other OCI users/)).toBeInTheDocument();
    await userEvent.click(screen.getByLabelText(/I acknowledge the consequences/));
    await userEvent.click(
      screen.getByRole("button", { name: "Offboard employee" }),
    );
    await screen.findByText("Operation accepted");
    expect(c.submit).toHaveBeenCalledWith(
      expect.objectContaining({
        confirm_manager: true,
        confirm_shared: true,
        ...(mode === "oci" ? {confirm_oci_user_purge: true} : {}),
        plan: [
          {
            association_id: id,
            action: "transfer",
            recipient_person_id: other,
            former_owner_disposition: "remove",
          },
          {
            association_id: other,
            action: "delete",
            recipient_person_id: null,
          },
        ],
      }),
      expect.any(AbortSignal),
    );
    await userEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(c.onClose).toHaveBeenCalled();
  });

  // Direct role actions scope to the selected tenancy, preserving other personal/shared associations.
  it.each(["delete_tenancy", "remove_member", "transfer_owner"] as const)(
    "submits scoped %s",
    async (action) => {
      const a = {
        ...association,
        actions: [
          "delete",
          "remove",
          "transfer",
          "keep",
        ] as AssociationView["actions"],
      };
      const c = dialog(
        { ...preview, actions: [action], associations: [a] },
        action,
      );
      await userEvent.selectOptions(
        await screen.findByLabelText("Tenancy"),
        id,
      );
      if (action === "transfer_owner")
        await userEvent.selectOptions(
          screen.getByLabelText("New owner"),
          other,
        );
      if(action === "transfer_owner") await userEvent.selectOptions(screen.getByLabelText("Former owner"),"remove");
      await userEvent.click(
        screen.getByLabelText(/I reviewed the shared tenancy impact/),
      );
      await userEvent.click(screen.getByLabelText(/I acknowledge the consequences/));
      fireEvent.submit(screen.getByLabelText("Tenancy").closest("form")!);
      await screen.findByText("Operation accepted");
      expect(c.submit).toHaveBeenCalledWith(
        expect.objectContaining({ action, tenancy_id: id }),
        expect.any(AbortSignal),
      );
    },
  );

  // Real metadata decisions complete immediately and do not pretend to have changed OCI resources.
  it.each([
    "ignore",
    "resolve",
    "no_tenancy_required",
    "merge",
    "offboard_person",
    "cancel_simulation",
  ] as const)(
    "records %s and displays the appropriate completion",
    async (action) => {
      const c = dialog({
        ...preview,
        actions: [action],
        pending_operation_id: action === "cancel_simulation" ? op : null,
      });
      c.submit.mockResolvedValue({
        operation_id: action === "cancel_simulation" ? op : null,
        state: action === "cancel_simulation" ? "cancelled" : "succeeded",
        provider_mode: "application",
        accepted_at: time,
      });
      const control = await screen.findByLabelText("Action");
      await userEvent.selectOptions(control, action);
      if (action === "merge")
        await userEvent.selectOptions(
          screen.getByLabelText("Matching identity"),
          other,
        );
      if (action === "offboard_person")
        await userEvent.click(
          screen.getByLabelText(/I verified that no tenancy associations/),
        );
      if (action === "merge" || action === "offboard_person")
        await userEvent.click(screen.getByLabelText(/I acknowledge the consequences/));
      fireEvent.submit(control.closest("form")!);
      await screen.findByText(
        action === "cancel_simulation"
          ? "Simulation cancelled"
          : "Decision saved",
      );
      expect(c.submit).toHaveBeenCalledWith(
        expect.objectContaining({ action }),
        expect.any(AbortSignal),
      );
    },
  );

  // A conflict can be re-previewed; untrusted provider errors never become dialog content.
  it("keeps unchanged retry keys and reloads stale previews", async () => {
    const c = dialog();
    c.submit
      .mockRejectedValueOnce(
        new WorkflowError(409, "ORGANIZATION_PREVIEW_CHANGED"),
      )
      .mockRejectedValueOnce(new Error("private SQL details"));
    const control = await screen.findByLabelText("Action");
    await userEvent.selectOptions(control, "create_tenancy");
    await userEvent.type(
      screen.getByLabelText("Requested tenancy name"),
      "retrychild",
    );
    await userEvent.selectOptions(
      screen.getByLabelText("Home region"),
      "us-phoenix-1",
    );
    const form = control.closest("form")!;
    fireEvent.submit(form);
    await screen.findByText(/The organization or associations changed/);
    fireEvent.submit(form);
    await screen.findByText(/The action could not be confirmed/);
    expect(c.submit.mock.calls[0][0].client_request_key).toBe(
      c.submit.mock.calls[1][0].client_request_key,
    );
    expect(screen.queryByText("private SQL details")).toBeNull();
    await userEvent.click(
      screen.getByRole("button", { name: "Reload preview" }),
    );
    await waitFor(() => expect(api.personWorkflow).toHaveBeenCalledTimes(2));
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(c.onClose).toHaveBeenCalled();
  });

  // Unauthorized reads expire the shared session while harmless unavailable cases retain close/retry controls.
  it("handles preview failure, no available actions and escape", async () => {
    const c = dialog();
    await screen.findByLabelText("Action");
    vi.mocked(api.personWorkflow).mockRejectedValueOnce(new ApiError(401));
    await c.client.invalidateQueries({ queryKey: ["person-workflow"] });
    await screen.findByRole("alert");
    expect(c.expired).toHaveBeenCalled();
    vi.mocked(api.personWorkflow).mockResolvedValue({
      ...preview,
      actions: [],
    });
    await userEvent.click(
      screen.getByRole("button", { name: "Reload preview" }),
    );
    await screen.findByText(/No action is currently available/);
    fireEvent(
      screen.getByRole("dialog"),
      new Event("cancel", { bubbles: true, cancelable: true }),
    );
    expect(c.onClose).toHaveBeenCalled();
  });
});

// Inventory and review screens use server-authoritative paging and the same dialog entry points.
describe("Tenancy inventory and organization inbox", () => {
  // Each header has its own server sort and owner-inclusive totals remain distinct from filtered results.
  it("sorts, searches and pages registered tenancies and opens an owner dialog", async () => {
    const read = vi
      .spyOn(api, "tenancies")
      .mockImplementation(async (query) => ({
        ...inventory,
        items: [{ ...tenant, operation_state: "queued" }],
        page: query.page ?? 1,
      }));
    vi.spyOn(api, "personWorkflow").mockResolvedValue(preview);
    const navigate = vi.fn();
    mount(
      <Tenancies identifier={null} expired={vi.fn()} navigate={navigate} />,
    );
    expect(screen.getByRole("status")).toHaveTextContent("Loading tenancies");
    await screen.findByText(tenant.name);
    for (const label of [
      "Tenancy",
      "Owner",
      "Sort by actual",
      "Sort by budget",
      "Forecast",
    ]) {
      await userEvent.click(
        screen.getByRole("button", { name: new RegExp("^" + label + "$") }),
      );
    }
    const search = screen.getByRole("searchbox", { name: "Search tenancies" });
    expect(search).toHaveAttribute("placeholder", expect.stringContaining("OCID"));
    const ocid = "ocid1.tenancy.oc1.." + "x".repeat(230);
    await userEvent.click(search);
    await userEvent.paste(ocid);
    await userEvent.selectOptions(
      screen.getByLabelText("Tenancy rows per page"),
      "25",
    );
    await userEvent.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByText(/Page 2 of 3/);
    await userEvent.click(screen.getByRole("button", { name: "Previous" }));
    await userEvent.click(screen.getByRole("button", { name: "Page 3" }));
    await screen.findByText(/Page 3 of 3/);
    expect(read).toHaveBeenLastCalledWith(
      expect.objectContaining({ query: ocid, page: 3, page_size: 25 }),
      expect.any(AbortSignal),
    );
    await userEvent.click(screen.getByRole("button", { name: "Refresh all data" }));
    await userEvent.click(screen.getByRole("link", { name: tenant.name }));
    expect(navigate).toHaveBeenCalledWith("/tenancies/" + id);
    await userEvent.click(screen.getByRole("link", { name: "View operation" }));
    expect(navigate).toHaveBeenCalledWith("/operations/" + op);
    await userEvent.click(
      screen.getByRole("link", { name: /Choose an owner/ }),
    );
    expect(navigate).toHaveBeenCalledWith("/organization");
    await userEvent.click(screen.getByRole("button", { name: employee.name }));
    await screen.findByRole("dialog");
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  // Detail actions bind the person and tenancy, and removed memberships retain manual-cleanup guidance.
  it("shows child identity, owner/member actions and cleanup evidence", async () => {
    const member = {
      ...association,
      id: other,
      person_id: other,
      role: "member" as const,
      cleanup_required: true,
      actions: ["remove", "keep"] as AssociationView["actions"],
    };
    vi.spyOn(api, "tenancy").mockResolvedValue({
      ...detail,
      people: [employee, recipient],
      memberships: [association, member],
    });
    vi.spyOn(api, "personWorkflow").mockResolvedValue({
      ...preview,
      actions: ["transfer_owner", "remove_member"],
      associations: [association, member],
    });
    const navigate = vi.fn();
    mount(<Tenancies identifier={id} expired={vi.fn()} navigate={navigate} />);
    await screen.findByText("Accountability & registration");
    expect(screen.getByText("Manual cleanup guidance")).toBeInTheDocument();
    expect(screen.getAllByText(tenant.tenancy_ocid).length).toBeGreaterThan(0);
    await userEvent.click(
      screen.getByRole("button", { name: "Transfer owner" }),
    );
    expect(await screen.findByLabelText("Action")).toHaveValue(
      "transfer_owner",
    );
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await userEvent.click(
      screen.getByRole("button", { name: "Remove member" }),
    );
    expect(await screen.findByLabelText("Action")).toHaveValue("remove_member");
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await userEvent.click(screen.getByRole("button", { name: employee.name }));
    await screen.findByRole("dialog");
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("button", { name: "Manage owner & associations" })).toBeNull();
    expect(screen.getByRole("region", { name: "Overrides" })).toHaveTextContent("All categories inherit the assigned baseline.");
    expect(within(screen.getByRole("region", { name: "Overrides" })).getByRole("button", { name: "Manage overrides" })).toBeInTheDocument();
    await userEvent.click(
      screen.getByRole("link", { name: "View latest operation" }),
    );
    await userEvent.click(
      screen.getByRole("link", { name: /Back to tenancies/ }),
    );
    expect(navigate).toHaveBeenLastCalledWith("/tenancies");
  });

  // Bind the native removal confirmation to the selected OCI member and require explicit consent.
  it.each([false, true])("offers the correct OCI removal for retained former owner %s", async (retained) => {
    const member: AssociationView = {...association, person_id: other, id: other, role: "member", actions: ["remove"],
      compartment_ocid: retained ? null : association.compartment_ocid};
    vi.spyOn(api, "tenancy").mockResolvedValue({
      ...detail, tenancy: {...tenant, provider_mode: "oci"}, people: [recipient], memberships: [member],
    });
    vi.spyOn(api, "personWorkflow").mockResolvedValue({
      ...preview, person: recipient, provider_mode: "oci", actions: ["remove_member"], associations: [member],
    });
    mount(<Tenancies identifier={id} expired={vi.fn()} navigate={vi.fn()} />);
    await userEvent.click(await screen.findByRole("button", {name: "Remove member"}));
    expect(await screen.findByText(retained
      ? /including their OCI user account and administrator grants/
      : /their OCI user account and shared-policy statement/)).toHaveTextContent(
      "Resources and compartments remain for manual cleanup.",
    );
    expect(within(screen.getByRole("dialog")).getByRole("button", {name: "Remove shared member"})).toBeDisabled();
  });

  // Adoption provenance must not hide either native action or mislabel a root-scoped member.
  it("offers OCI lifecycle actions for adopted owners and members", async () => {
    const adopted = (person: string, name: string) => ({
      domain_ocid:"domain", identity:{user_ocid:"ocid1.user.oc1.."+person,
        scim_id:person, user_name:name, email:null, administrator:true,
        scopes:[{ocid:tenant.tenancy_ocid,name:"Root",kind:"root" as const}],policy_hash:"a".repeat(64)},
    });
    const owner: AssociationView = {...association, user_ocid:"ocid1.user.oc1..owner",
      imported_access:adopted("owner",employee.name)};
    const member: AssociationView = {...association, person_id:other, id:other, role:"member",
      actions:["remove"], compartment_ocid:tenant.tenancy_ocid, user_ocid:"ocid1.user.oc1..member",
      imported_access:adopted("member",recipient.name)};
    vi.spyOn(api,"tenancy").mockResolvedValue({
      ...detail, tenancy:{...tenant,provider_mode:"oci"}, people:[employee,recipient], memberships:[owner,member],
    });
    vi.spyOn(api,"personWorkflow").mockResolvedValue({
      ...preview, person:recipient, provider_mode:"oci", actions:["remove_member"], associations:[member],
    });
    mount(<Tenancies identifier={id} expired={vi.fn()} navigate={vi.fn()} />);
    expect(await screen.findByRole("button",{name:"Transfer owner"})).toBeVisible();
    await userEvent.click(screen.getByRole("button",{name:"Remove member"}));
    expect(await screen.findByText(/their OCI user account and its access assignments/)).toHaveTextContent("Resources and compartments remain");
    expect(screen.queryByText(/this former owner’s OCI account/)).toBeNull();
  });

  // Unavailable records do not disclose provider data and refresh is possible after authorization expiration.
  it("handles empty inventory, literal search, and denied list/detail reads", async () => {
    const read = vi
      .spyOn(api, "tenancies")
      .mockResolvedValue({ ...inventory, items: [], total: 0 });
    const expired = vi.fn();
    const mounted = mount(
      <Tenancies identifier={null} expired={expired} navigate={vi.fn()} />,
    );
    await screen.findByText("No tenancies registered yet");
    await userEvent.type(screen.getByRole("searchbox"), "unknown");
    await screen.findByText("No tenancies match your search");
    read.mockRejectedValue(new ApiError(403));
    await userEvent.click(screen.getByRole("button", { name: "Refresh all data" }));
    await screen.findByRole("alert");
    expect(expired).toHaveBeenCalled();
    mounted.unmount();
    vi.spyOn(api, "tenancy").mockRejectedValue(new ApiError(401));
    mount(<Tenancies identifier={id} expired={expired} navigate={vi.fn()} />);
    await screen.findByRole("alert");
    await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
  });

  // History never inherits live action buttons from a tab transition; expanded changes remain human-readable.
  it("separates inbox/history and supports sort, pagination, profile changes and action handoff", async () => {
    const history: ReviewView[] = [
      {
        ...review,
        id: "baseline",
        person_id: null,
        kind: "ORGANIZATION_BASELINE",
        category: "change",
        status: "resolved",
        data: { count: 5 },
      },
      {
        ...review,
        id: "metadata",
        kind: "METADATA_UPDATED",
        category: "change",
        status: "resolved",
        resolution: "create_tenancy",
        operation_id: op,
        data: {
          before: { full_name: "Old", designee_emails: [], lob_id: "segment-old", lob_name: "Previous segment" },
          after: {
            full_name: "New", lob_id: "segment-new", lob_name: "New segment",
            designee_emails: ["delegate@example.test"],
          },
        },
      },
      {
        ...review,
        id: "added",
        kind: "EMPLOYEE_ADDED",
        category: "change",
        status: "resolved",
        data: { after: { email: "added@example.test" } },
      },
      {
        ...review,
        id: "simulated-lifecycle",
        data: { provider_mode: "simulated" },
        kind: "LIFECYCLE_COMPLETED",
        category: "change",
        status: "resolved",
      },
      {
        ...review,
        id: "lifecycle",
        data: { provider_mode: "oci" },
        kind: "LIFECYCLE_COMPLETED",
        category: "change",
        status: "resolved",
      },
      {
        ...review,
        id: "warning",
        kind: "TOP_MANAGER_MISMATCH",
        category: "informational",
      },
      {
        ...review,
        id: "unknown",
        kind: "FUTURE_WARNING",
        category: "informational",
        status: "resolved",
      },
    ];
    const read = vi
      .spyOn(api, "organizationReviews")
      .mockImplementation(async (query) => ({
        ...reviews,
        page: query.page ?? 1,
        items: query.category !== "actionable" ? history : [review],
      }));
    vi.spyOn(api, "personWorkflow").mockResolvedValue({ ...preview, review });
    const navigate = vi.fn();
    mount(<OrganizationReviews expired={vi.fn()} navigate={navigate} />);
    await screen.findByRole("button", { name: "Review" });
    for (const label of ["Employee", "Review / event", "First observed"])
      await userEvent.click(
        screen.getByRole("button", {
          name: new RegExp("^" + label.replace("/", "\\/") + "$"),
        }),
      );
    await userEvent.type(screen.getByRole("searchbox"), "employee");
    await userEvent.selectOptions(
      screen.getByLabelText("Review rows per page"),
      "25",
    );
    await userEvent.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByText(/Page 2 of 3/);
    await userEvent.click(screen.getByRole("button", { name: "Previous" }));
    await userEvent.click(screen.getByRole("button", { name: "Page 3" }));
    await screen.findByText(/Page 3 of 3/);
    await userEvent.click(screen.getByRole("button", { name: "Review" }));
    await screen.findByRole("dialog");
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await userEvent.click(
      screen.getByRole("button", { name: /Informational & history/ }),
    );
    await screen.findByText("5 employees in the initial baseline.");
    expect(screen.getByText("Lifecycle completed")).toBeVisible();
    expect(screen.getByText("Simulated lifecycle verified")).toBeVisible();
    expect(screen.getByText("Registry and access association changes were completed.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Informational & history 3" })).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Show all history" })).not.toBeChecked();
    await userEvent.click(screen.getByRole("checkbox", { name: "Show all history" }));
    await waitFor(() => expect(read).toHaveBeenLastCalledWith(expect.objectContaining({ category: "history", page: 1, query: "employee", sort: "first_seen_at", direction: "desc" }), expect.any(AbortSignal)));
    expect(screen.getByRole("button", { name: "Informational & history 5" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /Actionable/ }));
    expect(screen.queryByRole("checkbox", { name: "Show all history" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: /Informational & history/ }));
    expect(screen.getByRole("checkbox", { name: "Show all history" })).toBeChecked();

    await userEvent.click(screen.getByRole("checkbox", { name: "Show all history" }));
    await waitFor(() => expect(read).toHaveBeenLastCalledWith(expect.objectContaining({ category: "informational", page: 1 }), expect.any(AbortSignal)));

    expect(screen.queryByRole("button", { name: "Review" })).toBeNull();
    expect(screen.getByText("Current warning")).toBeInTheDocument();
    expect(screen.getByText("Employee profile added")).toBeInTheDocument();
    await userEvent.click(screen.getByText(/Name, Industry segment, Designees updated/));
    expect(screen.getByText(/delegate@example.test/)).toBeInTheDocument();
    expect(screen.getByText("Previous segment → New segment")).toBeInTheDocument();
    expect(screen.queryByText(/segment-old/)).toBeNull();
    await userEvent.click(screen.getByRole("link", { name: "View operation" }));
    expect(navigate).toHaveBeenCalledWith("/operations/" + op);
    await userEvent.click(
      screen.getAllByRole("button", { name: employee.name })[0],
    );
    await screen.findByRole("dialog");
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await userEvent.click(screen.getByRole("button", { name: /Actionable/ }));
    await screen.findByRole("button", { name: "Review" });
    expect(read).toHaveBeenCalled();
  });

  // Empty and failed inbox reads retain clear controls rather than a silent stale actionable list.
  it("renders empty/search/history states and expires denied review requests", async () => {
    const read = vi
      .spyOn(api, "organizationReviews")
      .mockResolvedValue({ ...reviews, items: [], total: 0 });
    const expired = vi.fn();
    mount(<OrganizationReviews expired={expired} navigate={vi.fn()} />);
    await screen.findByText("No actionable organization drift");
    await userEvent.type(screen.getByRole("searchbox"), "nobody");
    await screen.findByText("No reviews match your search");
    await userEvent.clear(screen.getByRole("searchbox"));
    await userEvent.click(
      screen.getByRole("button", { name: /Informational & history/ }),
    );
    await screen.findByText("No information for the latest feed");
    read.mockRejectedValue(new ApiError(401));
    await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await screen.findByRole("alert");
    expect(expired).toHaveBeenCalled();
  });
});

// A one-click shared view composes with search/paging and leaves whole-inventory cards unchanged.
it("shows only shared tenancies and returns to page one when toggled", async () => {
  const individual = {
    ...tenant,
    id: other,
    name: "Individual workspace",
    kind: "individual" as const,
  };
  const read = vi.spyOn(api, "tenancies").mockImplementation(async (query) => ({
    ...inventory,
    items: query.shared_only ? [tenant] : [tenant, individual],
    page: query.page ?? 1,
    total_tenancies: 26,
    shared_count: 6,
  }));
  mount(<Tenancies identifier={null} expired={vi.fn()} navigate={vi.fn()} />);
  await screen.findByText("Individual workspace");
  await userEvent.click(screen.getByRole("button", { name: "Next" }));
  await screen.findByText(/Page 2 of 3/);
  const checkbox = screen.getByLabelText("Shared tenancies only");
  await userEvent.click(checkbox);
  await waitFor(() =>
    expect(screen.queryByText("Individual workspace")).toBeNull(),
  );
  expect(screen.getByRole("link", { name: tenant.name })).toBeInTheDocument();
  expect(read).toHaveBeenLastCalledWith(
    expect.objectContaining({ shared_only: true, page: 1 }),
    expect.any(AbortSignal),
  );
  expect(screen.getByLabelText("Tenancy statistics")).toHaveTextContent(
    "Total tenancies26",
  );
  await userEvent.type(screen.getByRole("searchbox"), "Shared");
  await waitFor(() =>
    expect(read).toHaveBeenLastCalledWith(
      expect.objectContaining({ shared_only: true, query: "Shared" }),
      expect.any(AbortSignal),
    ),
  );
  await userEvent.click(checkbox);
  await screen.findByText("Individual workspace");
  expect(read).toHaveBeenLastCalledWith(
    expect.objectContaining({ shared_only: false, page: 1, query: "Shared" }),
    expect.any(AbortSignal),
  );
  read.mockResolvedValue({ ...inventory, items: [], total: 0, pages: 1 });
  await userEvent.clear(screen.getByRole("searchbox"));
  await userEvent.click(checkbox);
  await screen.findByText("No shared tenancies registered yet");
});

// Create freezes both required SDK inputs; no inferred name or hidden Ashburn choice is submitted.
it("submits the explicitly chosen creation name and home region", async () => {
  const c = dialog(preview, "create_tenancy");
  await userEvent.type(
    await screen.findByLabelText("Requested tenancy name"),
    "phoenixchild",
  );
  expect(screen.getByRole("button", { name: "Create tenancy" })).toBeDisabled();
  await userEvent.selectOptions(
    screen.getByLabelText("Home region"),
    "us-phoenix-1",
  );
  await userEvent.click(screen.getByRole("button", { name: "Create tenancy" }));
  await screen.findByText("Operation accepted");
  expect(c.submit).toHaveBeenCalledWith(
    expect.objectContaining({
      action: "create_tenancy",
      name: "phoenixchild",
      home_region: "us-phoenix-1",
    }),
    expect.any(AbortSignal),
  );
});

// Role repair links into the exact segment while the person's separate association dialog remains usable.
it("links role repair separately from employee tenancy actions", async () => {
  const navigate = vi.fn();
  vi.spyOn(api, "organizationReviews").mockResolvedValue({
    ...reviews,
    items: [
      {
        ...review,
        kind: "LOB_LEADER_REVIEW",
        data: { segment_id: "one", segment_name: "Industry One" },
      },
    ],
  });
  const profile = vi.spyOn(api, "personWorkflow").mockResolvedValue(preview);
  mount(<OrganizationReviews expired={vi.fn()} navigate={navigate} />);
  const link = await screen.findByRole("link", { name: "Repair mapping" });
  expect(link).toHaveAttribute("href", "/organization-mapping#segment-one");
  await userEvent.click(link);
  expect(navigate).toHaveBeenCalledWith("/organization-mapping#segment-one");
  await userEvent.click(screen.getByRole("button", { name: employee.name }));
  await waitFor(() =>
    expect(profile).toHaveBeenCalledWith(id, null, expect.any(AbortSignal)),
  );
});

// An affected employee sees a clear repair route, while their independent cleanup stays available.
it("explains mapping-dependent provisioning blocks without blocking cleanup", async () => {
  const c = dialog({
    ...preview,
    mapping_required: true,
    actions: ["offboard_person"],
  });
  await screen.findByText(/Organization mapping must be corrected before/);
  const choices = screen.getByRole("combobox", { name: "Action" });
  expect(
    within(choices).queryByRole("option", { name: "Create tenancy" }),
  ).toBeNull();
  expect(
    within(choices).getByRole("option", { name: "Offboard employee" }),
  ).toBeInTheDocument();
  await userEvent.click(
    screen.getByRole("link", { name: "Repair Organization Mapping" }),
  );
  expect(c.navigate).toHaveBeenCalledWith("/organization-mapping");
});

// A decision refreshes cached mapping context before a later settings visit can reuse it.
it("refreshes inactive organization mapping context after a decision", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  let context = "before-decision";
  await client.fetchQuery({ queryKey: ["organization-mapping"], queryFn: async () => context });
  context = "after-decision";
  await refreshOrganization(client);
  expect(client.getQueryData(["organization-mapping"])).toBe("after-decision");
  client.clear();
});

// Missing defaults block only new-tenancy provisioning and keep application-only choices available.
it("requires a published default for create/import without blocking no-tenancy decisions", async()=>{
  const c=dialog({...preview,current_baseline:null},"create_tenancy");
  await screen.findByText(/No published baseline/);
  expect(screen.getByRole("button",{name:"Create tenancy"})).toBeDisabled();
  await userEvent.selectOptions(screen.getByRole("combobox",{name:"Action"}),"import_tenancy");
  expect(screen.getByRole("button",{name:"Import tenancy"})).toBeDisabled();
  expect(screen.getByRole("link",{name:"Publish a baseline"})).toHaveAttribute("href","/configuration");
  await userEvent.selectOptions(screen.getByRole("combobox",{name:"Action"}),"no_tenancy_required");
  expect(screen.getByRole("button",{name:"No tenancy required"})).toBeEnabled();
  c.client.clear();
});

// Read-only baseline inspection leaves creation inputs mounted in state and restores keyboard focus.
it("returns to the same create form with name and region preserved",async()=>{
 const c=dialog(preview,"create_tenancy");
 const name=await screen.findByLabelText("Requested tenancy name");
 await userEvent.type(name,"retainedsandbox");
 await userEvent.selectOptions(screen.getByRole("combobox",{name:"Home region"}),"us-phoenix-1");
 const baseline=screen.getByRole("link",{name:"Version 1"});await userEvent.click(baseline);
 expect(screen.getByRole("heading",{name:"Published baseline v1"})).toBeInTheDocument();
 await userEvent.click(screen.getByRole("link",{name:/Back to create tenancy/}));
 await waitFor(()=>expect(screen.getByLabelText("Requested tenancy name")).toHaveValue("retainedsandbox"));
 expect(screen.getByRole("combobox",{name:"Home region"})).toHaveValue("us-phoenix-1");
 expect(screen.getByRole("link",{name:"Version 1"})).toHaveFocus();c.client.clear();
});

// Baseline context shares Status; completed operation dates do not become inventory actions.
it("groups assigned/latest baseline with status without completed operation links",async()=>{
 const read=vi.spyOn(api,"tenancies").mockResolvedValue({...inventory,latest_baseline_id:id,latest_baseline_version_number:2,items:[{...tenant,baseline_version_id:id,baseline_version_number:2,operation_completed_at:time}]});
 const navigate=vi.fn();mount(<Tenancies identifier={null} expired={vi.fn()} navigate={navigate}/>);
 const link=await screen.findByRole("link",{name:"Baseline v2"});expect(link.closest("td")).toHaveTextContent("Latest");
 expect(screen.queryByRole("link",{name:"Oct 30, 2026"})).toBeNull();
 expect(screen.queryByRole("link",{name:"View operation"})).toBeNull();
 read.mockResolvedValue({...inventory,latest_baseline_id:other,latest_baseline_version_number:3,items:[{...tenant,baseline_version_id:id,baseline_version_number:2}]});
 await userEvent.click(screen.getByRole("button",{name:"Refresh all data"}));
 expect(await screen.findByRole("link",{name:`Update ${tenant.name} to baseline v3`})).toHaveAttribute("href","/tenancies/"+id+"#baseline-updates");
});


// Status creation metadata is available to keyboard users and dismisses without opening history.
it("describes creation on the focusable inventory status and dismisses its tooltip with Escape", async () => {
 vi.spyOn(api,"tenancies").mockResolvedValue({...inventory,items:[{...tenant,operation_completed_at:"2026-11-01T12:00:00Z"}]});
 mount(<Tenancies identifier={null} expired={vi.fn()} navigate={vi.fn()}/>);
 const status=await screen.findByText("✓ Active");
 expect(status).toHaveAttribute("tabindex","0");
 expect(status).toHaveAccessibleDescription("Created 10/30/2026, 12:00:00 PM UTC");
 status.focus();expect(status).toHaveFocus();
 await userEvent.keyboard("{ArrowRight}");expect(status.parentElement).not.toHaveAttribute("data-tooltip-dismissed");
 await userEvent.keyboard("{Escape}");expect(status.parentElement).toHaveAttribute("data-tooltip-dismissed");
 await userEvent.hover(status);expect(status.parentElement).not.toHaveAttribute("data-tooltip-dismissed");
 await userEvent.keyboard("{Escape}");status.blur();status.focus();
 await waitFor(()=>expect(status.parentElement).not.toHaveAttribute("data-tooltip-dismissed"));
 expect(screen.queryByRole("link",{name:/Nov 1/})).toBeNull();
});

// History remains reachable elsewhere; this compact inventory only links current work.
it.each([
 ["queued",false,"View operation"], ["running",false,"View operation"], ["waiting",false,"View operation"],
 ["needs_attention",true,"Review operation"], ["needs_attention",false,null], ["failed",true,null],
 ["succeeded",false,null], ["cancelled",false,null], [null,false,null],
] as const)("shows operation link for %s with pending=%s only when work remains",async(state,pending,label)=>{
 vi.spyOn(api,"tenancies").mockResolvedValue({...inventory,items:[{...tenant,operation_state:state,has_pending_operation:pending}]});
 mount(<Tenancies identifier={null} expired={vi.fn()} navigate={vi.fn()}/>);
 await screen.findByText(tenant.name);
 if(label)expect(screen.getByRole("link",{name:label})).toHaveAttribute("href","/operations/"+op);
 else expect(screen.queryByRole("link",{name:/^(View|Review) operation$/})).toBeNull();
});

// Overrides belong to their own section and never claim verification from missing evidence.
it.each([
 [id,id,"Verified in simulation"], [id,other,"Verification pending"], [undefined,undefined,"Verification pending"],
] as const)("shows override categories and verification evidence %s/%s",async(desired,verified,label)=>{
 vi.spyOn(api,"tenancy").mockResolvedValue({...detail,tenancy:{...tenant,override_categories:["policy","quota","budget"],desired_configuration_id:desired,last_verified_configuration_id:verified}});
 mount(<Tenancies identifier={id} expired={vi.fn()} navigate={vi.fn()}/>);
 const section=await screen.findByRole("region",{name:"Overrides"});
 expect(section).toHaveTextContent("Policy statements, Quota statements, Monthly budget");
 expect(section).toHaveTextContent(label);
 expect(within(section).getByRole("button",{name:"Manage overrides"})).toBeInTheDocument();
 expect(screen.queryByRole("button",{name:"Manage owner & associations"})).toBeNull();
});


// Existing-compartment membership binds the chosen child without sending creation-only fields.
it.each(["project","root"])("adds a shared member to the existing %s compartment", async mode => {
 const c=dialog();
 const existing="ocid1.compartment.oc1..existingproject";
 vi.mocked(api.tenancy).mockResolvedValue({...detail,compartment_parents:[{name:"Tenancy root",ocid:tenant.tenancy_ocid},{name:"Existing project",ocid:existing}]});
 await userEvent.selectOptions(await screen.findByLabelText("Action"),"join_shared");
 await userEvent.selectOptions(screen.getByLabelText("Shared tenancy"),id);
 await waitFor(()=>expect(screen.getByLabelText("Existing parent compartment")).toBeEnabled());
 await userEvent.selectOptions(screen.getByLabelText("Compartment assignment"),"existing");
 expect(screen.queryByLabelText("Employee compartment name")).toBeNull();
 expect(screen.getByRole("option",{name:/Tenancy root/})).toBeInTheDocument();
 const selected=mode==="root"?tenant.tenancy_ocid:existing;
 await userEvent.selectOptions(screen.getByLabelText("Existing compartment"),selected);
 if(mode==="root")expect(screen.getByText(/Root access covers the entire tenancy/)).toBeInTheDocument();
 expect(screen.getByText("Selected compartment: "+selected)).toBeInTheDocument();
 await userEvent.click(screen.getByRole("button",{name:"Add to shared tenancy"}));
 await screen.findByText("Operation accepted");
 expect(c.submit).toHaveBeenCalledWith(expect.objectContaining({action:"join_shared",tenancy_id:id,existing_compartment_ocid:selected}),expect.any(AbortSignal));
 const command=c.submit.mock.calls[0][0];
 expect(command).not.toHaveProperty("parent_compartment_ocid");
 expect(command).not.toHaveProperty("compartment_name");
});

// Switching modes clears the incompatible target while retaining the user's new-compartment name.
it("returns from an existing compartment to explicit compartment creation", async () => {
 const c=dialog();
 const existing="ocid1.compartment.oc1..existingproject";
 vi.mocked(api.tenancy).mockResolvedValue({...detail,compartment_parents:[{name:"Tenancy root",ocid:tenant.tenancy_ocid},{name:"Existing project",ocid:existing}]});
 await userEvent.selectOptions(await screen.findByLabelText("Action"),"join_shared");
 await userEvent.selectOptions(screen.getByLabelText("Shared tenancy"),id);
 await waitFor(()=>expect(screen.getByLabelText("Existing parent compartment")).toBeEnabled());
 await userEvent.clear(screen.getByLabelText("Employee compartment name"));
 await userEvent.type(screen.getByLabelText("Employee compartment name"),"Retained project");
 await userEvent.selectOptions(screen.getByLabelText("Compartment assignment"),"existing");
 await userEvent.selectOptions(screen.getByLabelText("Existing compartment"),existing);
 await userEvent.selectOptions(screen.getByLabelText("Compartment assignment"),"create");
 expect(screen.getByLabelText("Existing parent compartment")).toHaveValue("");
 expect(screen.getByLabelText("Employee compartment name")).toHaveValue("Retained project");
 expect(screen.getByRole("option",{name:/Tenancy root/})).toBeInTheDocument();
 await userEvent.selectOptions(screen.getByLabelText("Existing parent compartment"),tenant.tenancy_ocid);
 await userEvent.click(screen.getByRole("button",{name:"Add to shared tenancy"}));
 await screen.findByText("Operation accepted");
 expect(c.submit).toHaveBeenCalledWith(expect.objectContaining({action:"join_shared",tenancy_id:id,parent_compartment_ocid:tenant.tenancy_ocid,compartment_name:"Retained project"}),expect.any(AbortSignal));
 expect(c.submit.mock.calls[0][0]).not.toHaveProperty("existing_compartment_ocid");
});

// Confirmed differences and read-health labels independently open the same tenancy's evidence.
it.each([
 ["unavailable",false,0,["Unable to verify"]],
 ["drifted",false,2,["Configuration drift · 2 categories"]],
 ["unavailable",true,2,["Configuration drift · 2 categories","Check out of date","Unable to verify"]],
 ["checking",true,1,["Configuration drift · 1 category","Check out of date","Checking"]],
 ["not_checked",true,0,["Check out of date"]],
 ["not_checked",false,0,["Not checked"]],
 ["superseded",false,0,["Not checked"]],
] as const)("links independent configuration messages for %s stale=%s confirmed=%s",async(state,stale,confirmed,messages)=>{
 vi.spyOn(api,"tenancies").mockResolvedValue({...inventory,items:[{...tenant,configuration_issue_count:confirmed,configuration_confirmed_issue_count:confirmed,configuration_check_state:state,configuration_check_stale:stale}]});const navigate=vi.fn();mount(<Tenancies identifier={null} expired={vi.fn()} navigate={navigate}/>);
 for(const label of messages){const link=await screen.findByRole("link",{name:`Config: ${label.replace(/^Configuration drift/,"Drift")} for ${tenant.name}`});expect(link).toHaveAttribute("href",`/configuration/drift/${id}?returnTo=%2Ftenancies`);expect(link).toHaveClass(label==="Not checked"?"configuration-unverified":label==="Checking"?"waiting":"review-open");await userEvent.click(link);}
 expect(navigate).toHaveBeenCalled();expect(screen.queryByText(/configuration issues/)).toBeNull();
});

// Healthy or unchecked rows do not acquire a spurious exception indicator.
it("keeps a fresh matching inventory free of configuration warnings",async()=>{
 vi.spyOn(api,"tenancies").mockResolvedValue({...inventory,items:[{...tenant,configuration_issue_count:0,configuration_confirmed_issue_count:0,configuration_check_state:"matching"}]});mount(<Tenancies identifier={null} expired={vi.fn()} navigate={vi.fn()}/>);await screen.findByText(tenant.name);expect(screen.queryByRole("link",{name:/^Config:.*for/})).toBeNull();
});

it.each([false,true])("links tenancy check status and preserves its detail return, stale=%s",async(stale)=>{
 vi.spyOn(api,"tenancy").mockResolvedValue({...detail,tenancy:{...tenant,configuration_check_state:"unavailable",configuration_check_stale:stale,configuration_checked_at:time}});const navigate=vi.fn();mount(<Tenancies identifier={id} expired={vi.fn()} navigate={navigate}/>);const link=await screen.findByRole("link",{name:`${stale?"Check out of date":"Unable to verify"} for ${tenant.name}`});expect(link).toHaveAttribute("href",`/configuration/drift/${id}?returnTo=%2Ftenancies%2F${id}`);expect(screen.getByText(/Last attempt:/)).toBeVisible();await userEvent.click(link);expect(navigate).toHaveBeenCalled();
});

// Pending and retired tenancy routes remain browsable without linking to an active-only check endpoint.
it.each(["pending","terminated"] as const)("omits an unavailable check link on a %s tenancy",async(status)=>{
 vi.spyOn(api,"tenancy").mockResolvedValue({...detail,tenancy:{...tenant,status,configuration_issue_count:1,configuration_check_state:"unavailable"}});
 mount(<Tenancies identifier={id} expired={vi.fn()} navigate={vi.fn()}/>);
 await screen.findByText("Checks are available for active managed tenancies.");
 expect(screen.queryByRole("link",{name:"Unable to verify"})).toBeNull();
 expect(screen.queryByRole("link",{name:/configuration issue/})).toBeNull();
});

// The server's contact preview is read-only and never substitutes a testing address for employee identity.
it.each(["create_tenancy","import_tenancy"] as const)("shows effective contacts on %s without changing the person",async(action)=>{
 const route={original_email:employee.email,effective_email:"capture@example.test",environment:"staging" as const,policy_hash:"a".repeat(64),redirected:true};
 dialog({...preview,email_contacts:{activation:{...route,original_email:null},owner:route}});
 await userEvent.selectOptions(await screen.findByLabelText("Action"),action);
 const contacts=screen.getByRole("region",{name:"Tenancy email contacts"});
 expect(contacts).toHaveTextContent("Original contact: "+employee.email);expect(contacts).toHaveTextContent("Test delivery: capture@example.test");
 expect(screen.getByText(employee.email,{selector:"span"})).toBeVisible();expect(within(contacts).queryByRole("textbox")).toBeNull();
 if(action==="create_tenancy")expect(within(contacts).getByText("Activation / bootstrap email")).toBeVisible();else {expect(within(contacts).queryByText("Activation / bootstrap email")).toBeNull();expect(within(contacts).getByText("Bootstrap contact email")).toBeVisible();}
});

// A presence-only pending check refreshes inventory even when lifecycle and cost jobs are idle.
it("refreshes stored required-user summaries while checking and stops when complete",async()=>{
  const read=vi.spyOn(api,"tenancies").mockResolvedValueOnce({...inventory,items:[{...tenant,required_users:{state:"not_checked",checking:true}}]})
    .mockResolvedValue({...inventory,items:[{...tenant,required_users:{state:"present",checking:false,
      automation:{state:"present",checked_at:time,operation_id:op},recovery:{state:"present",checked_at:time,operation_id:op}}}]});
  const c=mount(<Tenancies identifier={null} expired={vi.fn()} navigate={vi.fn()}/>);
  await screen.findByText("Checking…");
  await screen.findByRole("link",{name:`Users: 2/2 present for ${tenant.name}`},{timeout:3500});
  expect(read).toHaveBeenCalledTimes(2);
  expect(screen.queryByText("Checking…")).not.toBeInTheDocument();
  c.unmount();
});

// Revoked directory access hides previously visible user facts while the session is cleared.
it("hides a retained required-user summary after inventory authorization is lost",async()=>{
  const read=vi.spyOn(api,"tenancies").mockResolvedValue({...inventory,items:[{...tenant,required_users:{state:"present",
    automation:{state:"present",checked_at:time,operation_id:op},recovery:{state:"present",checked_at:time,operation_id:op}}}]});
  const expired=vi.fn();mount(<Tenancies identifier={null} expired={expired} navigate={vi.fn()}/>);
  await screen.findByRole("link",{name:`Users: 2/2 present for ${tenant.name}`});
  read.mockRejectedValue(new ApiError(403));
  await userEvent.click(screen.getByRole("button",{name:/^Refresh all data$/}));
  await screen.findByText("Tenancies could not be loaded. Use Refresh all data to try again.");
  expect(screen.queryByRole("link",{name:/Users: 2\/2 present/})).not.toBeInTheDocument();
  expect(expired).toHaveBeenCalled();
});


// Explicit consent blocks click, Enter and script-triggered submit before any destructive API call.
it.each(["offboard_person", "delete_tenancy", "remove_member", "transfer_owner", "merge"] as const)(
  "requires independent destructive consent for %s", async action => {
    const c=dialog({...preview,actions:[action], associations:action==="offboard_person"||action==="merge"?[]:[{...association,tenancy_kind:"individual",actions:["delete","remove","transfer","keep"]}]},action);
    const control=await screen.findByLabelText("Action");
    if(action==="offboard_person")await userEvent.click(screen.getByLabelText(/I verified that no tenancy associations/));
    if(["delete_tenancy","remove_member","transfer_owner"].includes(action))await userEvent.selectOptions(screen.getByLabelText("Tenancy"),id);
    if(action==="transfer_owner"){await userEvent.selectOptions(screen.getByLabelText("New owner"),other);await userEvent.selectOptions(screen.getByLabelText("Former owner"),"remove");}
    if(action==="merge")await userEvent.selectOptions(screen.getByLabelText("Matching identity"),other);
    const ack=screen.getByLabelText(/I acknowledge the consequences/);expect(ack).not.toBeChecked();
    const button=control.closest("form")!.querySelector<HTMLButtonElement>('button.danger')!;
    expect(button).toBeDisabled();await userEvent.click(button);await userEvent.keyboard("{Enter}");
    fireEvent.submit(control.closest("form")!);expect(c.submit).not.toHaveBeenCalled();
    await userEvent.click(ack);expect(button).toBeEnabled();fireEvent.submit(control.closest("form")!);
    await waitFor(()=>expect(c.submit).toHaveBeenCalledTimes(1));
    expect(c.submit.mock.calls[0][0].confirm_destructive).toBe(true);
  }
);

// Acknowledgment belongs to the reviewed target/plan and is cleared even on an identical reload.
it("clears destructive consent on action, target, plan and refreshed preview",async()=>{
  const another={...association,id:other,tenancy_id:other,tenancy_name:"Other tenancy",actions:["remove","keep"] as AssociationView["actions"]};
  const c=dialog({...preview,actions:["remove_member","offboard_person"],associations:[{...association,actions:["remove","keep"]},another]},"remove_member");
  const action=await screen.findByLabelText("Action");
  await userEvent.selectOptions(screen.getByLabelText("Tenancy"),id);
  const ack=()=>screen.getByLabelText(/I acknowledge the consequences/);
  await userEvent.click(ack());await userEvent.selectOptions(screen.getByLabelText("Tenancy"),other);expect(ack()).not.toBeChecked();
  await userEvent.click(ack());await userEvent.selectOptions(action,"offboard_person");expect(ack()).not.toBeChecked();
  await userEvent.click(ack());await userEvent.selectOptions(screen.getByLabelText("Action for "+tenant.name),"keep");expect(ack()).not.toBeChecked();
  await userEvent.click(ack());await c.client.invalidateQueries({queryKey:["person-workflow"]});
  await waitFor(()=>expect(ack()).not.toBeChecked());expect(c.submit).not.toHaveBeenCalled();
});


// A simultaneous generic preview failure must not mask authorization loss in compartment discovery.
it("expires when either required query loses authorization", async()=>{
  const c=dialog(preview,"join_shared");
  vi.mocked(api.tenancy).mockRejectedValue(new ApiError(401));
  await userEvent.selectOptions(await screen.findByLabelText("Shared tenancy"),id);
  await waitFor(()=>expect(c.expired).toHaveBeenCalled());
  c.expired.mockClear();vi.mocked(api.personWorkflow).mockRejectedValue(new ApiError(503));
  await c.client.invalidateQueries({queryKey:["person-workflow"]});
  await waitFor(()=>expect(c.expired).toHaveBeenCalled());expect(c.submit).not.toHaveBeenCalled();
});

// Changing the recipient or identity pair always invalidates prior destructive consent.
it.each(["transfer_owner","merge"] as const)("clears consent on %s recipient change", async action=>{
  dialog({...preview,actions:[action],associations:[{...association,actions:["transfer","keep"]}],
    transfer_recipients:[recipient,{id:op,name:"Another owner",email:"another@example.test"}],
    merge_partners:[recipient,{id:op,name:"Another identity",email:"another@example.test"}]},action);
  await screen.findByLabelText("Action");
  if(action==="transfer_owner")await userEvent.selectOptions(screen.getByLabelText("Tenancy"),id);
  const field=screen.getByLabelText(action==="merge"?"Matching identity":"New owner");
  await userEvent.selectOptions(field,other);
  if(action==="transfer_owner")await userEvent.selectOptions(screen.getByLabelText("Former owner"),"remove");
  const ack=screen.getByLabelText(/I acknowledge the consequences/);await userEvent.click(ack);
  await userEvent.selectOptions(field,op);expect(ack).not.toBeChecked();
  await userEvent.selectOptions(field,other);expect(ack).not.toBeChecked();
});

// Keeping an employee closes onboarding without an exemption, cloud job or destructive consent.
it("keeps an employee in the normal directory without provisioning",async()=>{
 const c=dialog({...preview,actions:[...preview.actions,"keep_without_tenancy"]},"keep_without_tenancy");
 c.submit.mockResolvedValue({operation_id:null,state:"succeeded",provider_mode:"application",accepted_at:time});
 await screen.findByRole("button",{name:/^Keep in organization$/});
 expect(screen.queryByRole("checkbox")).toBeNull();
 await userEvent.click(screen.getByRole("button",{name:/^Keep in organization$/}));
 await screen.findByText("Decision saved",{exact:true});
 expect(c.submit).toHaveBeenCalledTimes(1);
 expect(c.submit.mock.calls[0][0].action).toBe("keep_without_tenancy");
 expect(screen.queryByRole("link",{name:"View operation"})).toBeNull();
});

// The tenancy shortcut is available only on active shared tenancies, with busy work protected.
it.each([
 ["shared","active",false,true,false], ["shared","active",true,true,true],
 ["individual","active",false,false,false], ["shared","terminated",false,false,false],
] as const)("gates the add-member shortcut for %s/%s busy=%s",async(kind,status,busy,visible,disabled)=>{
 vi.spyOn(api,"tenancy").mockResolvedValue({...detail,tenancy:{...tenant,kind,status,has_pending_operation:busy}});
 mount(<Tenancies identifier={id} expired={vi.fn()} navigate={vi.fn()}/>);
 await screen.findByText("Accountability & registration");
 const button=screen.queryByRole("button",{name:"Add member"});
 if(visible){expect(button).toBeVisible();expect(button).toHaveClass("secondary");if(disabled)expect(button).toBeDisabled();else expect(button).toBeEnabled();}
 else expect(button).toBeNull();
});

// Retaining an owner is an explicit, neutral mapping choice, never silent privilege reduction.
it("keeps the former owner's identity without destructive consent",async()=>{
 const c=dialog({...preview,actions:["transfer_owner"],associations:[{...association,actions:["transfer","keep"]}]},"transfer_owner");
 await userEvent.selectOptions(await screen.findByLabelText("Tenancy"),id);
 await userEvent.selectOptions(screen.getByLabelText("New owner"),other);
 expect(screen.getByLabelText("Former owner")).toHaveValue("");
 fireEvent.submit(screen.getByLabelText("Action").closest("form")!);expect(c.submit).not.toHaveBeenCalled();
 await userEvent.selectOptions(screen.getByLabelText("Former owner"),"keep_member");
 expect(screen.getByText(/including any administrator access/)).toBeVisible();
 expect(screen.queryByText("Review destructive action")).toBeNull();
 expect(screen.queryByLabelText(/I acknowledge the consequences/)).toBeNull();
 await userEvent.click(screen.getByLabelText(/I reviewed the ownership change and retained access/));
 const submit=screen.getByRole("button",{name:"Transfer tenancy ownership"});expect(submit).toHaveClass("primary");
 await userEvent.click(submit);await screen.findByText("Operation accepted");
 expect(c.submit.mock.calls[0][0]).toMatchObject({action:"transfer_owner",former_owner_disposition:"keep_member",recipient_person_id:other});
 expect(c.submit.mock.calls[0][0].confirm_destructive).toBeUndefined();
});

// Changing retention/removal invalidates both target-specific and destructive acknowledgments.
it("reviews explicit identity removal and makes cleanup instructions optional",async()=>{
 const c=dialog({...preview,actions:["transfer_owner"],associations:[{...association,actions:["transfer","keep"]}]},"transfer_owner");
 await userEvent.selectOptions(await screen.findByLabelText("Tenancy"),id);
 await userEvent.selectOptions(screen.getByLabelText("New owner"),other);
 const choice=screen.getByLabelText("Former owner");await userEvent.selectOptions(choice,"remove");
 expect(screen.getByText(/Confirm former-owner access removal/)).toBeVisible();
 const summary=screen.getByText("Manual cleanup responsibilities",{selector:"summary"});
 expect(summary.closest("details")).not.toHaveAttribute("open");
 await userEvent.click(summary);expect(screen.getByText(/If a dedicated compartment was created/)).toBeVisible();
 expect(screen.getByText(/Review additional users, API keys/)).toBeVisible();
 await userEvent.click(screen.getByLabelText(/I reviewed the shared tenancy impact/));
 await userEvent.click(screen.getByLabelText(/I acknowledge the consequences/));
 await userEvent.selectOptions(choice,"keep_member");
 await userEvent.selectOptions(choice,"remove");
 expect(screen.getByLabelText(/I acknowledge the consequences/)).not.toBeChecked();
 expect(screen.getByLabelText(/I reviewed the shared tenancy impact/)).not.toBeChecked();
 fireEvent.submit(screen.getByLabelText("Action").closest("form")!);expect(c.submit).not.toHaveBeenCalled();
});

// The offboarding variant also fails closed when its exact outgoing identity is unavailable.
it("blocks offboard-transfer removal without a bound identity",async()=>{
 const c=dialog({...preview,source_present:false,actions:["offboard_person"],associations:[{...association,user_ocid:null,actions:["transfer","keep"]}]},"offboard_person");
 await userEvent.selectOptions(await screen.findByLabelText("Action for "+tenant.name),"transfer");
 await userEvent.selectOptions(screen.getByLabelText("New owner for "+tenant.name),other);
 expect(screen.getByText(/Not recorded — automated removal is unavailable/)).toBeVisible();
 await userEvent.click(screen.getByLabelText(/I reviewed the shared tenancy impact/));
 await userEvent.click(screen.getByLabelText(/I acknowledge the consequences/));
 expect(screen.getByRole("button",{name:"Offboard employee"})).toBeDisabled();
 fireEvent.submit(screen.getByLabelText("Action").closest("form")!);expect(c.submit).not.toHaveBeenCalled();
 await userEvent.selectOptions(screen.getByLabelText("Former owner for "+tenant.name),"keep_member");
 expect(screen.getByText(/including any administrator access/)).toBeVisible();
 expect(screen.getByText("Review destructive action")).toBeVisible();
});

// Individual-tenancy removal has the same resource/account cleanup explanation as shared removal.
it("shows cleanup responsibilities for individual owner transfer",async()=>{
 dialog({...preview,actions:["transfer_owner"],associations:[{...association,tenancy_kind:"individual",actions:["transfer","keep"]}]},"transfer_owner");
 await userEvent.selectOptions(await screen.findByLabelText("Tenancy"),id);
 await userEvent.selectOptions(screen.getByLabelText("New owner"),other);
 expect(screen.queryByRole("option",{name:/Keep as a member/})).toBeNull();
 await userEvent.selectOptions(screen.getByLabelText("Former owner"),"remove");
 expect(screen.getByText("Manual cleanup responsibilities",{selector:"summary"})).toBeVisible();
});


// OCI pending rows show registration evidence without invoking simulator-only detail services.
it("shows pending OCI facts without unsupported management controls", async()=>{
  vi.spyOn(api,"tenancy").mockResolvedValue({tenancy:{...tenant,provider_mode:"oci",status:"pending",
    verified_at:null,tenancy_ocid:"ocid1.tenancy.oc1..syntheticchild",parent_tenancy_ocid:"ocid1.tenancy.oc1..syntheticparent"},
    memberships:[],people:[],compartment_parents:[],onboarding_operation_id:null});
  const users=vi.spyOn(api,"requiredUsers");
  mount(<Tenancies identifier={id} expired={vi.fn()} navigate={vi.fn()}/>);
  await screen.findByRole("heading",{name:tenant.name});
  expect(screen.getByText("Requested home region")).toBeVisible();
  expect(screen.getByText("Not yet verified in OCI")).toBeVisible();
  expect(screen.queryByText("Simulated")).toBeNull();
  expect(screen.queryByRole("button",{name:"Delete tenancy"})).toBeNull();
  expect(screen.queryByRole("button",{name:"Add member"})).toBeNull();
  expect(screen.queryByRole("heading",{name:"Overrides"})).toBeNull();
  expect(users).not.toHaveBeenCalled();
});

// Active OCI details reuse the existing identity cards without requesting unfinished actions.
it("shows recorded required users for an active OCI tenancy", async()=>{
  vi.spyOn(api,"tenancy").mockResolvedValue({tenancy:{...tenant,provider_mode:"oci"},
    memberships:[],people:[],compartment_parents:[],onboarding_operation_id:null});
  const directory: RequiredUsersDirectory = {
    tenancy_id:id,tenancy_status:"active",provider_mode:"oci",check_available:false,
    users:(["automation","recovery"] as const).map(purpose => ({
      purpose,identity_state:"recorded",identity:{
        user_name:`otm-${purpose}`,user_ocid:`ocid1.user.oc1..synthetic${purpose}`,
        domain_ocid:"ocid1.domain.oc1..synthetic",scim_resource_id:`synthetic-${purpose}`,
        recorded_at:time,retired_at:null,source_operation_id:op,
      },
    })) as RequiredUsersDirectory["users"],
  };
  const users=vi.spyOn(api,"requiredUsers").mockResolvedValue(directory);
  const password=vi.spyOn(api,"administratorAccess");
  mount(<Tenancies identifier={id} expired={vi.fn()} navigate={vi.fn()}/>);
  expect(await screen.findByText("otm-automation")).toBeVisible();
  expect(screen.getByText("otm-recovery")).toBeVisible();
  expect(screen.queryByText(/simulated data/i)).toBeNull();
  expect(screen.queryByRole("button",{name:"Refresh user data"})).toBeNull();
  expect(screen.queryByRole("heading",{name:"Automation signing keys"})).toBeNull();
  expect(password).not.toHaveBeenCalled();
  expect(users).toHaveBeenCalledOnce();
});

// The directory's explicit provider mode keeps even an empty OCI inventory honest.
it("identifies an OCI registry before its first child", async()=>{
  vi.spyOn(api,"tenancies").mockResolvedValue({...inventory,provider_mode:"oci",items:[],total:0,
    total_tenancies:0,individual_count:0,shared_count:0,pending_count:0,issue_count:0});
  mount(<Tenancies identifier={null} expired={vi.fn()} navigate={vi.fn()}/>);
  expect(screen.queryByText(/OCI lifecycle execution is simulated locally/)).toBeNull();
  expect(screen.queryByRole("button",{name:"Refresh all data"})).toBeNull();
  await screen.findByText(/No tenancies/);
  expect(screen.queryByText(/This registry contains tenancies added through Atlas/)).toBeNull();
  expect(screen.queryByText(/OCI lifecycle execution is simulated locally/)).toBeNull();
  expect(screen.queryByRole("button",{name:"Refresh all data"})).toBeNull();
});

// OCI rows show dated policy and configuration findings even when both accounts are present.
it("shows live findings and costs in the OCI Tenancies dashboard",async()=>{
  const observed={state:"present" as const,checked_at:time,operation_id:op};
  vi.spyOn(api,"tenancies").mockResolvedValue({...inventory,provider_mode:"oci",items:[{
    ...tenant,provider_mode:"oci",configuration_check_state:"drifted",configuration_confirmed_issue_count:1,
    required_users:{state:"present",automation:observed,recovery:observed,
      recovery_console:{state:"drift",mfa_exemption:"verified",network_boundary:"drift",checked_at:time,operation_id:op}},
    costs:{state:"current",actual:"11.0000",budget:"150.0000",forecast:"20.0000",currency:"USD",minor_units:2},
  }]});
  const refresh=vi.spyOn(api,"refreshAllData");
  mount(<Tenancies identifier={null} expired={vi.fn()} navigate={vi.fn()}/>);
  const policy=await screen.findByRole("link",{name:`Recovery policy drift for ${tenant.name}`});
  expect(policy).toHaveAttribute("href",`/tenancies/${tenant.id}#required-users`);
  expect(screen.getByRole("link",{name:`Config: Drift · 1 category for ${tenant.name}`})).toBeVisible();
  expect(screen.getByRole("link",{name:`Users: 2/2 present for ${tenant.name}`})).toHaveAccessibleDescription(/OCI user presence/);
  expect(screen.getByText("$11.00")).toBeVisible();
  expect(screen.getByRole("button",{name:"Refresh all data"})).toBeVisible();
  expect(refresh).not.toHaveBeenCalled();
});

// Active OCI rows offer the existing review destinations without starting either configuration write.
it("opens baseline and override entry points from the OCI dashboard",async()=>{
  vi.spyOn(api,"tenancies").mockResolvedValue({...inventory,provider_mode:"oci",latest_baseline_id:other,
    latest_baseline_version_number:2,items:[{...tenant,provider_mode:"oci",baseline_version_id:id,
      baseline_version_number:1,override_categories:["budget"]}]});
  const navigate=vi.fn();
  mount(<Tenancies identifier={null} expired={vi.fn()} navigate={navigate}/>);
  const baseline=await screen.findByRole("link",{name:`Update ${tenant.name} to baseline v2`});
  const override=screen.getByRole("link",{name:"Override"});
  expect(baseline).toHaveAttribute("href",`/tenancies/${id}#baseline-updates`);
  expect(override).toHaveAttribute("href",`/tenancies/${id}?override=1`);
  await userEvent.click(baseline);
  await userEvent.click(override);
  expect(navigate.mock.calls).toEqual([[`/tenancies/${id}#baseline-updates`],[`/tenancies/${id}?override=1`]]);
});

// An unavailable provider is a separate state and must never look like the simulator.
it("omits simulation notices and controls when provider mode is unavailable", async()=>{
  vi.spyOn(api,"tenancies").mockResolvedValue({...inventory,provider_mode:"unavailable"});
  mount(<Tenancies identifier={null} expired={vi.fn()} navigate={vi.fn()}/>);
  await screen.findByText(tenant.name);
  expect(screen.queryByText(/OCI lifecycle execution is simulated locally/)).toBeNull();
  expect(screen.queryByRole("button",{name:"Refresh all data"})).toBeNull();
});

// Region identifiers alone remain unambiguous even when OCI repeats the identifier as its name.
it("shows each home region identifier once without a friendly-name prefix",async()=>{
 dialog({...preview,provider_mode:"oci",creation_regions:[{identifier:"eu-frankfurt-1",name:"eu-frankfurt-1"},{identifier:"us-ashburn-1",name:"US East (Ashburn)"}]});
 await userEvent.selectOptions(await screen.findByLabelText("Action"),"create_tenancy");
 expect(screen.getByRole("option",{name:"eu-frankfurt-1"})).toHaveValue("eu-frankfurt-1");
 expect(screen.getByRole("option",{name:"us-ashburn-1"})).toHaveValue("us-ashburn-1");
 expect(screen.queryByRole("option",{name:/US East/})).toBeNull();
 expect(screen.getByText(/Region choices are the parent tenancy/)).toBeVisible();
});
