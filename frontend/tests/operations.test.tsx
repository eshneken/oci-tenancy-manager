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
import { beforeEach, describe, expect, it, vi } from "vitest";
import { Operations } from "../src/Operations";
import { App } from "../src/App";
import { followLink } from "../src/navigation";
import { api, ApiError } from "../src/api";
import type {
  OperationDetail,
  OperationDirectory,
  OperationQuery,
  OperationSummary,
} from "../src/contracts";

const id = "11111111-1111-4111-8111-111111111111";
const row: OperationSummary = {
  id,
  kind: "inspect_import",
  state: "succeeded",
  stage: "inspection_complete",
  accepted_at: "2026-10-30T12:00:00Z",
  updated_at: "2026-10-30T12:01:00Z",
  completed_at: "2026-10-30T12:01:00Z",
  initiated_by: "Test operator",
  target_tenancy_ocid: "ocid1.tenancy.oc1..unit-test-only",
  provider_mode: "simulated",
};
const directory: OperationDirectory = {
  items: [row],
  total: 21,
  page: 1,
  page_size: 10,
  pages: 3,
};
const detail: OperationDetail = {
  operation: row,
  steps: [
    {
      step_key: "inspect_target",
      state: "verified",
      attempt_number: 1,
      verified_at: row.completed_at,
      safe_code: "inspection_verified",
    },
  ],
  events: [
    { kind: "operation_intent", at: row.accepted_at, safe_code: null },
    { kind: "inspection_dispatch", at: row.accepted_at, safe_code: null },
    {
      kind: "inspection_outcome",
      at: row.updated_at,
      safe_code: "inspection_verified",
    },
  ],
  events_limited: false,
};

// Security writes retain uncertainty guidance and never inherit read-only 'no action' wording.
it.each(["succeeded","needs_attention"] as const)("describes %s network repair history accurately",async(state)=>{
 vi.spyOn(api,"operation").mockResolvedValue({...detail,operation:{...row,kind:"recovery_network_repair",state}});
 mount(<Operations operationId={id} expired={vi.fn()} navigate={vi.fn()}/>);
 if(state==="succeeded")expect(await screen.findByText(/Approved recovery networks verified in simulation/)).toBeVisible();
 else expect(await screen.findByText(/tenancy remains reserved until independent reconciliation/)).toBeVisible();
 expect(screen.queryByText(/Simulation ended with an issue. No action is required/)).not.toBeInTheDocument();
});

// Keep optional sandbox discovery explicitly unavailable in read-only list scenarios.
beforeEach(() => {
  vi.spyOn(api, "inspectionSandbox").mockRejectedValue(new ApiError(404));
});

// Give each read-only scenario a fresh cache with no transport or database connection.
function mount(element: React.ReactNode) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  return {
    ...render(
      <QueryClientProvider client={client}>{element}</QueryClientProvider>,
    ),
    client,
  };
}

// Return page metadata matching the actual requested controls to exercise the UI contract.
function readPage(query: OperationQuery) {
  return Promise.resolve({
    ...directory,
    page: query.page ?? 1,
    page_size: query.page_size ?? 10,
  });
}

describe("Recorded operations list", () => {
  // Pending finalization is neutral in both surfaces; another real OCI blocker remains an error.
  it("distinguishes a nonactionable OCI finalization hold from a failed check", async () => {
    const held:OperationSummary={...row,kind:"organization_action",provider_mode:"oci",
      state:"needs_attention",guided_onboarding:true,
      stage:"Verify child recovery before retiring temporary access"};
    const blocked:OperationSummary={...held,id:"22222222-2222-4222-8222-222222222222",
      stage:"oci:access:owner:role"};
    vi.spyOn(api,"operations").mockResolvedValue({...directory,items:[held,blocked],total:2,pages:1});
    const view=mount(<Operations operationId={null} navigate={vi.fn()} expired={vi.fn()}/>);
    expect(await screen.findByText("Awaiting finalization")).toHaveClass("waiting");
    expect(screen.getByText("Finalization pending")).toBeVisible();
    expect(screen.getByText("Needs attention",{selector:"span"})).toHaveClass("needs_attention");
    expect(screen.queryByText(held.stage)).not.toBeInTheDocument();
    view.unmount();
    vi.spyOn(api,"operation").mockResolvedValue({...detail,operation:held});
    vi.spyOn(api,"onboarding").mockRejectedValue(new ApiError(503));
    mount(<Operations operationId={id} navigate={vi.fn()} expired={vi.fn()}/>);
    expect(await screen.findByText("Awaiting finalization")).toHaveClass("waiting");
    expect(screen.getByText("Finalization pending")).toBeVisible();
  });
  // Search, state, ordering and numbered paging remain server-owned and independent.
  it("reads and changes filters, sorts, row counts and pages without dispatching work", async () => {
    const read = vi.spyOn(api, "operations").mockImplementation(readPage);
    const navigate = vi.fn();
    mount(
      <Operations operationId={null} expired={vi.fn()} navigate={navigate} />,
    );
    expect(screen.getByRole("status")).toHaveTextContent("Loading operations");
    expect(
      await screen.findByRole("link", { name: /Import inspection/ }),
    ).toHaveAttribute("href", "/operations/" + id);
    expect(
      screen.getByText(/No OCI resources or accounts are changed/),
    ).toBeInTheDocument();
    expect(screen.getByText("Simulated", { exact: true })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /State/ }));
    await waitFor(() =>
      expect(read).toHaveBeenLastCalledWith(
        expect.objectContaining({ sort: "state", direction: "asc" }),
        expect.any(AbortSignal),
      ),
    );
    await userEvent.click(screen.getByRole("button", { name: /State/ }));
    await waitFor(() =>
      expect(read).toHaveBeenLastCalledWith(
        expect.objectContaining({ sort: "state", direction: "desc" }),
        expect.any(AbortSignal),
      ),
    );
    await userEvent.selectOptions(
      screen.getByLabelText("State", { exact: true }),
      "needs_attention",
    );
    await waitFor(() =>
      expect(read).toHaveBeenLastCalledWith(
        expect.objectContaining({ state: "needs_attention", page: 1 }),
        expect.any(AbortSignal),
      ),
    );
    await userEvent.type(screen.getByRole("searchbox"), "unit");
    await waitFor(() =>
      expect(read).toHaveBeenLastCalledWith(
        expect.objectContaining({ query: "unit", state: "needs_attention" }),
        expect.any(AbortSignal),
      ),
    );
    await userEvent.selectOptions(
      screen.getByLabelText("Operations rows per page"),
      "25",
    );
    await waitFor(() =>
      expect(read).toHaveBeenLastCalledWith(
        expect.objectContaining({ page_size: 25, page: 1 }),
        expect.any(AbortSignal),
      ),
    );
    await userEvent.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByText("Page 2 of 3");
    await userEvent.click(screen.getByRole("button", { name: "Previous" }));
    await screen.findByText("Page 1 of 3");
    await userEvent.click(screen.getByRole("button", { name: "Page 3" }));
    await screen.findByText("Page 3 of 3");
    await userEvent.click(
      screen.getByRole("link", { name: /Import inspection/ }),
    );
    expect(navigate).toHaveBeenCalledWith("/operations/" + id);
  });

  // Filtered no-match results never masquerade as an empty operation history.
  it("distinguishes an empty history from no matches and clears all filters", async () => {
    const read = vi
      .spyOn(api, "operations")
      .mockResolvedValue({ ...directory, items: [], total: 0, pages: 1 });
    mount(
      <Operations operationId={null} expired={vi.fn()} navigate={vi.fn()} />,
    );
    expect(await screen.findByText("No operations yet")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Clear filters" }),
    ).not.toBeInTheDocument();
    await userEvent.selectOptions(
      screen.getByLabelText("State", { exact: true }),
      "failed",
    );
    await userEvent.selectOptions(screen.getByLabelText("Operation type", {exact:true}), "signing_key");
    await userEvent.type(screen.getByRole("searchbox"), "missing");
    expect(
      await screen.findByText("No operations match your filters"),
    ).toBeInTheDocument();
    await userEvent.click(
      screen.getByRole("button", { name: "Clear filters" }),
    );
    await screen.findByText("No operations yet");
    expect(screen.getByRole("searchbox")).toHaveValue("");
    expect(screen.getByLabelText("State", { exact: true })).toHaveValue("");
    await waitFor(() =>
      expect(read).toHaveBeenLastCalledWith(
        expect.objectContaining({ state: "", kind: "", query: "" }),
        expect.any(AbortSignal),
      ),
    );
  });

  // Service outages preserve a clear retry while authorization denial leaves the privileged view.
  it.each([401, 403, 503])("handles list status %s safely", async (status) => {
    const expired = vi.fn();
    vi.spyOn(api, "operations")
      .mockRejectedValueOnce(new ApiError(status))
      .mockResolvedValue(directory);
    mount(
      <Operations operationId={null} expired={expired} navigate={vi.fn()} />,
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Unable to load operations",
    );
    if (status !== 503) await waitFor(() => expect(expired).toHaveBeenCalled());
    else expect(expired).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(
      await screen.findByRole("link", { name: /Import inspection/ }),
    ).toBeInTheDocument();
  });

  // Returning from a detail restores controls from the same authenticated cache.
  it("retains list context across detail navigation and back", async () => {
    vi.spyOn(api, "operations").mockImplementation(readPage);
    vi.spyOn(api, "operation").mockResolvedValue(detail);
    const navigate = vi.fn();
    const { rerender, client } = mount(
      <Operations operationId={null} expired={vi.fn()} navigate={navigate} />,
    );
    await screen.findByRole("link", { name: /Import inspection/ });
    await userEvent.type(screen.getByRole("searchbox"), "remember");
    await waitFor(() =>
      expect(client.getQueryData(["operations", "view"])).toMatchObject({
        query: "remember",
      }),
    );
    rerender(
      <QueryClientProvider client={client}>
        <Operations operationId={id} expired={vi.fn()} navigate={navigate} />
      </QueryClientProvider>,
    );
    await screen.findByText(
      "Inspection completed successfully. This tenancy has not been adopted by this inspection.",
    );
    await userEvent.click(
      screen.getByRole("link", { name: /Back to operations/ }),
    );
    expect(navigate).toHaveBeenCalledWith("/operations");
    rerender(
      <QueryClientProvider client={client}>
        <Operations operationId={null} expired={vi.fn()} navigate={navigate} />
      </QueryClientProvider>,
    );
    expect(screen.getByRole("searchbox")).toHaveValue("remember");
  });
});

describe("Recorded operation detail", () => {
  // Read persisted steps/events and keep simulated verification distinct from durable adoption.
  it("shows recorded evidence and history when expanded", async () => {
    vi.spyOn(api, "operation").mockResolvedValue({
      ...detail,
      events_limited: true,
    });
    mount(<Operations operationId={id} expired={vi.fn()} navigate={vi.fn()} />);
    expect(screen.getByRole("status")).toHaveTextContent("Loading operation");
    expect(
      await screen.findByText("Steps and verification"),
    ).toBeInTheDocument();
    expect(screen.getByText("Attempt 1")).toBeInTheDocument();
    expect(screen.getByText("Verified", { exact: true })).toBeInTheDocument();
    const history = screen.getByText("History", {exact:true}).closest("details");
    expect(history).not.toHaveAttribute("open");
    await userEvent.click(screen.getByText("History", {exact:true}));
    expect(screen.getByText("Operation accepted")).toBeVisible();
    expect(screen.getByText("Inspection dispatched")).toBeInTheDocument();
    expect(screen.getByText("Inspection outcome")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Showing the most recent 50 events. Earlier events are not shown.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Start|Retry|Adopt|Cancel/ }),
    ).not.toBeInTheDocument();
    expect(screen.getByText("Test operator")).toBeInTheDocument();
  });

  // A pending inspection has no invented completion time, attempt evidence or successful result.
  it("shows unknown actor and empty progress honestly", async () => {
    vi.spyOn(api, "operation").mockResolvedValue({
      operation: {
        ...row,
        state: "queued",
        completed_at: null,
        initiated_by: null,
      },
      steps: [],
      events: [],
      events_limited: false,
    });
    mount(<Operations operationId={id} expired={vi.fn()} navigate={vi.fn()} />);
    expect(
      await screen.findByText("No workflow steps recorded yet."),
    ).toBeInTheDocument();
    expect(screen.getByText("No events recorded yet.")).toBeInTheDocument();
    expect(screen.getAllByText("Not recorded")).toHaveLength(2);
    expect(
      screen.queryByText(/Inspection completed successfully/),
    ).not.toBeInTheDocument();
  });

  // Failed/unverified steps never receive the verified label or fabricate verification time.
  it.each(["running", "needs_attention"] as const)(
    "shows step state %s with missing safe outcome",
    async (state) => {
      vi.spyOn(api, "operation").mockResolvedValue({
        ...detail,
        operation: { ...row, state: "running" },
        steps: [
          {
            step_key: "inspect_target",
            state,
            attempt_number: 2,
            verified_at: null,
            safe_code: null,
          },
        ],
        events: [
          { kind: "operation_intent", at: row.accepted_at, safe_code: null },
        ],
      });
      mount(
        <Operations operationId={id} expired={vi.fn()} navigate={vi.fn()} />,
      );
      await screen.findByText("Attempt 2");
      const steps = screen.getByRole("region", {
        name: "Steps and verification",
      });
      expect(
        within(steps).getByText(
          state === "running" ? "Running" : "Simulation issue",
          { exact: true },
        ),
      ).toBeInTheDocument();
      expect(within(steps).queryByText(/Outcome code/)).not.toBeInTheDocument();
    },
  );

  // Keep the newest page while prepending older events with the server-issued cursor.
  it("loads earlier history without replacing the current operation result", async () => {
    const read = vi.spyOn(api, "operation").mockResolvedValueOnce({
      ...detail, events: [detail.events[2]], events_limited: true, events_before: id,
    }).mockResolvedValueOnce({...detail, events:[detail.events[1], detail.events[0]]});
    mount(<Operations operationId={id} expired={vi.fn()} navigate={vi.fn()} />);
    await userEvent.click(await screen.findByText("History", {exact:true}));
    const load = screen.getByRole("button",{name:"Load earlier events"});
    await userEvent.click(load);
    expect(read).toHaveBeenLastCalledWith(id, undefined, id);
    expect((await screen.findAllByRole("heading",{level:3})).map(item=>item.textContent))
      .toEqual(["Inspect target","Operation accepted","Inspection dispatched","Inspection outcome"]);
    expect(screen.getByRole("region",{name:"Final result"})).toHaveTextContent("Succeeded");
    await userEvent.click(screen.getByRole("button",{name:"Back to latest events"}));
    expect(screen.queryByText("Operation accepted",{exact:true})).toBeNull();
  });

  // A verified first step and an unresolved second step remain visible in the same checklist.
  it("highlights running and needs-attention steps while leaving history collapsed", async () => {
    const operation: OperationSummary = {...row,kind:"organization_action",provider_mode:"oci",state:"running",completed_at:null,stage:"Delete tenancy user"};
    const steps: OperationDetail["steps"] = [
      {...detail.steps[0],step_key:"remove_member_groups:"+id},
      {...detail.steps[0],step_key:"delete_member_user:"+id,state:"running",attempt_number:2,verified_at:null},
    ];
    vi.spyOn(api,"operation").mockResolvedValue({...detail,operation,steps});
    const c=mount(<Operations operationId={id} expired={vi.fn()} navigate={vi.fn()}/>);
    const result=await screen.findByRole("region",{name:"Current result"});
    expect(result).toHaveTextContent("Running");
    const checklist=screen.getByRole("region",{name:"Steps and verification"});
    const headings=within(checklist).getAllByRole("heading",{level:3});
    expect(headings.map(heading=>heading.textContent)).toEqual(["Remove user group memberships","Delete tenancy user"]);
    expect(headings[1].closest("li")).toHaveClass("operation-step-current");
    act(()=>c.client.setQueryData(["operations","detail",id],{...detail,operation:{...operation,state:"needs_attention"},steps:[steps[0],{...steps[1],state:"needs_attention"}]}));
    await waitFor(()=>expect(result).toHaveTextContent("Needs attention"));
    expect(within(checklist).getByText("Needs attention",{exact:true})).toBeVisible();
    expect(within(checklist).getAllByRole("heading",{level:3})[1].closest("li")).not.toHaveClass("operation-step-current");
    expect(screen.getByText("History",{exact:true}).closest("details")).not.toHaveAttribute("open");
  });

  // OCI Console and retirement actions retain individual labels in a multi-step operation.
  it("distinguishes network, Console policy, and bootstrap retirement steps", async () => {
    vi.spyOn(api, "operation").mockResolvedValue({...detail, operation: {...row, provider_mode:"oci"},
      steps: ["oci:console:network","oci:console:policy","oci:retire:bootstrap_user","retire_temporary","oci:recovery_replace:retired_perimeter"].map(step_key=>({...detail.steps[0],step_key}))});
    mount(<Operations operationId={id} expired={vi.fn()} navigate={vi.fn()}/>);
    const checklist=within(await screen.findByRole("region",{name:"Steps and verification"}));
    expect(checklist.getAllByRole("heading",{level:3}).map(heading=>heading.textContent)).toEqual([
      "Set the approved recovery networks","Verify recovery Console policy","Remove the temporary bootstrap user",
      "Retire temporary access", "Recovery replacement · retired perimeter",
    ]);
  });

  // Wrong-workspace/unknown identity uses one generic absence message; service failure stays retryable.
  it.each([401, 403, 404, 503])(
    "handles detail status %s without leaking diagnostics",
    async (status) => {
      const expired = vi.fn();
      vi.spyOn(api, "operation")
        .mockRejectedValueOnce(new ApiError(status))
        .mockResolvedValue(detail);
      mount(
        <Operations operationId={id} expired={expired} navigate={vi.fn()} />,
      );
      expect(await screen.findByRole("alert")).toHaveTextContent(
        status === 404
          ? "This operation is not available"
          : "Unable to load this operation",
      );
      if (status === 404) expect(screen.getByRole("heading",{name:"Operation not found"})).toBeVisible();
      if (status !== 404) {
        expect(screen.getByRole("heading", {name:"Operation"})).toBeVisible();
        expect(screen.queryByRole("heading", {name:"Import inspection"})).toBeNull();
      }
      if (status === 401 || status === 403)
        await waitFor(() => expect(expired).toHaveBeenCalled());
      else expect(expired).not.toHaveBeenCalled();
      await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
      expect(
        await screen.findByText("Steps and verification"),
      ).toBeInTheDocument();
    },
  );
});

describe("Native Operations navigation", () => {
  // Modified links retain ordinary browser navigation instead of forcing a same-tab route.
  it("does not intercept modified link activation", () => {
    const preventDefault = vi.fn();
    const navigate = vi.fn();
    followLink(
      {
        button: 0,
        metaKey: true,
        preventDefault,
      } as unknown as React.MouseEvent<HTMLAnchorElement>,
      "/operations",
      navigate,
    );
    expect(preventDefault).not.toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();
  });

  // The real shell recognizes direct detail URLs and browser history events without a router.
  it("renders direct detail routes, handles popstate and purges operation cache on logout", async () => {
    history.replaceState(null, "", "/operations/" + id);
    vi.spyOn(api, "directory").mockResolvedValue({
      items: [],
      total: 0,
      page: 1,
      page_size: 10,
      pages: 1,
      statistics: { total: 0, active: 0, protected_recovery: 0 },
    });
    vi.spyOn(api, "session").mockResolvedValue({
      workspace_id: "unit",
      display_name: "Test",
      expires_at: "",
    });
    vi.spyOn(api, "operation").mockResolvedValue(detail);
    vi.spyOn(api, "operations").mockResolvedValue(directory);
    vi.spyOn(api, "logout").mockResolvedValue(undefined);
    const { client } = mount(<App />);
    await screen.findByText("Steps and verification");
    expect(screen.getByRole("link", { name: "Operations" })).toHaveAttribute(
      "aria-current",
      "page",
    );
    await userEvent.click(
      screen.getByRole("link", { name: /Back to operations/ }),
    );
    expect(
      await screen.findByRole("heading", { name: "Operations" }),
    ).toBeInTheDocument();
    act(() => {
      history.pushState(null, "", "/operations/" + id);
      fireEvent.popState(window);
    });
    await screen.findByText("Steps and verification");
    await userEvent.click(screen.getByRole("link", { name: "Operations" }));
    await screen.findByRole("heading", { name: "Operations" });
    await userEvent.click(screen.getByRole("link", { name: "Administrators" }));
    await screen.findByRole("heading", { name: "Administrators" });
    await userEvent.click(
      screen.getByRole("link", { name: "OCI Tenancy Manager" }),
    );
    expect(location.pathname).toBe("/tenancies");
    await userEvent.click(screen.getByRole("button", { name: "Sign out" }));
    await screen.findByLabelText("Password");
    expect(client.getQueriesData({ queryKey: ["operations"] })).toEqual([]);
  });
});

// Simulated terminal issues are recorded outcomes, not unresolved administrator tasks.
it("explains simulation issues in both recorded list and detail without changing the raw state filter", async () => {
  vi.spyOn(api, "operations").mockResolvedValue({
    ...directory,
    items: [{ ...row, state: "needs_attention" }],
  });
  const view = mount(
    <Operations operationId={null} expired={vi.fn()} navigate={vi.fn()} />,
  );
  expect(await screen.findByText("Simulation issue")).toBeInTheDocument();
  expect(
    screen.getByText("Simulation ended with an issue. No action is required."),
  ).toBeInTheDocument();
  expect(screen.getByRole("option", { name: "Needs attention" })).toHaveValue(
    "needs_attention",
  );
  view.unmount();
  vi.spyOn(api, "operation").mockResolvedValue({
    ...detail,
    operation: { ...row, state: "needs_attention", provider_mode: undefined },
  });
  mount(<Operations operationId={id} expired={vi.fn()} navigate={vi.fn()} />);
  expect(
    await screen.findByText(
      "Simulation ended with an issue. No action is required.",
    ),
  ).toBeVisible();
  expect(
    screen.queryByRole("button", { name: /Retry|Resolve/ }),
  ).not.toBeInTheDocument();
});

// Lifecycle work must never inherit inspection-only 'not adopted' or 'no action required' messages.
it.each(["succeeded", "needs_attention"] as const)(
  "describes %s lifecycle outcomes accurately",
  async (state) => {
    const lifecycle = {
      ...row,
      kind: "organization_action" as const,
      state,
      title: "Create tenancy",
      target_label: "Synthetic employee",
    };
    vi.spyOn(api, "operation").mockResolvedValue({
      ...detail,
      operation: lifecycle,
    });
    mount(<Operations operationId={id} expired={vi.fn()} navigate={vi.fn()} />);
    if (state === "succeeded")
      expect(
        await screen.findByText(/Registry changes are verified/),
      ).toBeInTheDocument();
    else
      expect(
        await screen.findByText(/pending associations remain until handled/),
      ).toBeInTheDocument();
    expect(screen.queryByText(/not been adopted/)).toBeNull();
    expect(screen.queryByText(/No action is required/)).toBeNull();
  },
);

// Older successful lifecycle records have the same direct link, using the registered UUID rather than the operation UUID.
it("links a successful operation directly to its registered tenancy record", async () => {
  const target = "22222222-2222-4222-8222-222222222222";
  vi.spyOn(api, "operation").mockResolvedValue({
    ...detail,
    operation: {
      ...row,
      kind: "organization_action",
      result_tenancy_id: target,
    },
  });
  const navigate = vi.fn();
  mount(<Operations operationId={id} expired={vi.fn()} navigate={navigate} />);
  const link = await screen.findByRole("link", {
    name: "Open tenancy",
  });
  expect(link).toHaveAttribute("href", "/tenancies/" + target);
  await userEvent.click(link);
  expect(navigate).toHaveBeenCalledWith("/tenancies/" + target);
});

// Read-check completion describes execution, never certifies that the managed configuration matches.
it.each([id,null])("links completed configuration checks to their precise scope: %s",async(target)=>{
 vi.spyOn(api,"operation").mockResolvedValue({...detail,operation:{...row,kind:"configuration_check",result_tenancy_id:target,stage:"configuration_check_complete"},steps:[{...detail.steps[0],step_key:"configuration_check:"+id}],events:[{kind:"configuration_check_outcome",at:row.updated_at,safe_code:"READ_UNAVAILABLE"}]});
 const navigate=vi.fn();mount(<Operations operationId={id} expired={vi.fn()} navigate={navigate}/>);
 await screen.findByRole("heading",{name:"Configuration check"});
 expect(screen.getByText(/completion does not mean the configuration matches/)).toBeVisible();
 expect(screen.getByRole("heading",{name:"Check assigned managed configuration"})).toBeVisible();
 await userEvent.click(screen.getByText("History",{exact:true}));
 expect(screen.getByText("Configuration check result")).toBeVisible();expect(screen.getByText("Completed",{selector:"span"})).toBeVisible();expect(screen.queryByText("Verified",{selector:"span"})).toBeNull();
 expect(screen.queryByRole("link",{name:"Open tenancy"})).toBeNull();
 const link=screen.getByRole("link",{name:"View configuration checks"});expect(link).toHaveAttribute("href",target?`/configuration/drift/${target}?returnTo=%2Foperations%2F${id}`:"/configuration/drift?tab=checks");await userEvent.click(link);expect(navigate).toHaveBeenCalled();
});

it("labels an incomplete read-only check without directing a destructive workflow",async()=>{
 vi.spyOn(api,"operation").mockResolvedValue({...detail,operation:{...row,kind:"configuration_check",state:"needs_attention"}});
 mount(<Operations operationId={id} expired={vi.fn()} navigate={vi.fn()}/>);
 await screen.findByText("Check incomplete");expect(screen.getByText(/read-only check did not complete/)).toBeVisible();expect(screen.queryByText(/pending associations remain/)).toBeNull();
});

// Historical policy and assignment details come from this operation, not current tenancy reads.
it("shows separate linked historical required-user sections",async()=>{
 vi.spyOn(api,"operation").mockResolvedValue({...detail,operation:{...row,kind:"required_user_check"},events:[{kind:"required_user_check_outcome",at:row.updated_at,safe_code:null,user_checks:[
 {anchor:"automation-assignment",checked_at:row.updated_at,facts:[{label:"Administrators group",state:"missing"}]},
 {anchor:"recovery-policy",checked_at:row.updated_at,facts:[{label:"Console MFA exemption",state:"verified"},{label:"Approved-network restriction",state:"drift"}]},
 ]}]});
 history.replaceState(null,"","/operations/"+id+"#automation-assignment");
 const c=mount(<Operations operationId={id} expired={vi.fn()} navigate={vi.fn()}/>);
 expect(await screen.findByRole("heading",{name:"Recovery user · Console policy"})).toBeVisible();
 await waitFor(()=>expect(document.getElementById("automation-assignment")).toHaveFocus());
 const back=screen.getByRole("link",{name:"← Back to operations"});
 back.focus();
 act(()=>c.client.setQueryData<OperationDetail>(["operations","detail",id],current=>({...current!,events:[...current!.events,{kind:"inspection_outcome",at:row.updated_at,safe_code:null,summary:"Additional recorded result"}]})));
 await screen.findByRole("heading",{name:"Additional recorded result"});
 await act(async()=>{await new Promise<void>(resolve=>requestAnimationFrame(()=>resolve()));});
 expect(back).toHaveFocus();
 history.replaceState(null,"","/operations/"+id+"#recovery-policy");
 c.rerender(<QueryClientProvider client={c.client}><Operations operationId={id} expired={vi.fn()} navigate={vi.fn()}/></QueryClientProvider>);
 await waitFor(()=>expect(document.getElementById("recovery-policy")).toHaveFocus());
 expect(screen.getByText("Drift detected")).toBeVisible();
 expect(document.getElementById("automation-assignment")).toHaveTextContent("Missing");
 expect(document.getElementById("recovery-policy")).toHaveTextContent("Console MFA exemption");
});

// Recovery outcomes cannot fall through to unrelated inspection or pending-association messages.
it.each(["setup","rotation"] as const)("composes %s recovery progress with truthful terminal copy",async phase=>{
 vi.spyOn(api,"operation").mockResolvedValue({...detail,operation:{...row,kind:"recovery_password"},recovery_password:{phase,tenancy_id:id,user_name:"otm-recovery",request_count:phase==="rotation"?2:0,first_request_at:phase==="rotation"?row.accepted_at:null,rotation_due_at:phase==="rotation"?"2026-10-30T16:00:00Z":null}});
 mount(<Operations operationId={id} expired={vi.fn()} navigate={vi.fn()}/>);
 expect(await screen.findByRole("heading",{name:phase==="setup"?"Password preparation":"Password rotation"})).toBeVisible();
 expect(screen.getByText(/Recovery password operation verified in local simulation/)).toBeVisible();
 expect(screen.queryByText(/Review the recorded deadline/)).not.toBeInTheDocument();
 expect(screen.queryByText(/Inspection completed successfully/)).not.toBeInTheDocument();
});

// Directory summaries cannot invent a disclosure window for a failed setup operation.
it("uses phase-neutral password failure guidance in the operation list",async()=>{
 vi.spyOn(api,"operations").mockResolvedValue({...directory,items:[{...row,kind:"recovery_password",state:"needs_attention"}],total:1,pages:1});
 mount(<Operations operationId={null} expired={vi.fn()} navigate={vi.fn()}/>);
 expect(await screen.findByText("Password work requires reconciliation. Review the recorded outcome before further access.")).toBeVisible();
 expect(screen.queryByText(/original rotation obligation remains/)).not.toBeInTheDocument();
});

// Detail reload and same-operation history changes use their own URL context, not global sticky state.
it("returns to the originating tenancy and resets for directory entry",async()=>{
 vi.spyOn(api,"operation").mockResolvedValue(detail);
 const target=`/tenancies/${id}#required-users`,navigate=vi.fn();
 history.replaceState(null,"",`/operations/${id}?${new URLSearchParams({returnTo:target})}`);
 const c=mount(<Operations operationId={id} expired={vi.fn()} navigate={navigate}/>);
 const back=screen.getByRole("link",{name:"← Back to tenancy"});
 expect(back).toHaveAttribute("href",target);await userEvent.click(back);expect(navigate).toHaveBeenCalledWith(target);
 history.replaceState(null,"",`/operations/${id}`);
 c.rerender(<QueryClientProvider client={c.client}><Operations operationId={id} expired={vi.fn()} navigate={navigate}/></QueryClientProvider>);
 expect(screen.getByRole("link",{name:"← Back to operations"})).toHaveAttribute("href","/operations");
});


// Key-age history is frozen to this operation and supports an independently focusable anchor.
it("opens signing-key history without loading current tenancy inventory",async()=>{
  vi.spyOn(api,"operation").mockResolvedValue({...detail,operation:{...row,kind:"required_user_check"},events:[{kind:"required_user_check_outcome",at:row.updated_at,safe_code:null,automation_keys:{state:"known",checked_at:row.updated_at,age_as_of:row.updated_at,operation_id:id,keys:[]}}]});
  const current=vi.spyOn(api,"requiredUsers");
  history.replaceState(null,"","/operations/"+id+"#automation-keys");
  mount(<Operations operationId={id} expired={vi.fn()} navigate={vi.fn()}/>);
  await screen.findByRole("heading",{name:"Automation signing keys"});
  await waitFor(()=>expect(document.getElementById("automation-keys")).toHaveFocus());
  expect(screen.getByText(/Age at observation/)).toBeVisible();
  expect(current).not.toHaveBeenCalled();
});


// Future execution is distinct from submission in both the list and the operation detail.
it("shows the future rotation schedule without implying a month-long provider pause",async()=>{
  const scheduled={...row,kind:"signing_key" as const,state:"waiting" as const,completed_at:null,title:"Rotate automation signing key",scheduled_for:"2026-12-09T12:00:00Z"};
  vi.spyOn(api,"operations").mockResolvedValue({...directory,items:[scheduled],total:1,pages:1});
  const list=mount(<Operations operationId={null} expired={vi.fn()} navigate={vi.fn()}/>);
  await screen.findByText(/Scheduled start:/);
  expect(screen.getByText(/Scheduled start:/).querySelector("time")).toHaveAttribute("datetime",scheduled.scheduled_for);
  list.unmount();list.client.clear();
  vi.spyOn(api,"operation").mockResolvedValue({...detail,operation:scheduled,steps:[],events:[]});
  const view=mount(<Operations operationId={id} expired={vi.fn()} navigate={vi.fn()}/>);
  await screen.findByText(/Scheduled start \(UTC\):/);
  expect(screen.getByText(/not paused while it waits/)).toBeVisible();
  expect(screen.getByText(/Scheduled start \(UTC\):/).querySelector("time")).toHaveAttribute("datetime",scheduled.scheduled_for);
  view.client.clear();
});


// Checkpoint summaries explain one rotation without presenting upload authorization as completion.
it("uses descriptive signing checkpoint labels and omits only redundant generic progress codes",async()=>{
  vi.spyOn(api,"operation").mockResolvedValue({...detail,operation:{...row,kind:"signing_key"},steps:[],events:[
    {kind:"signing_key_outcome",at:row.updated_at,safe_code:"SIGNING_KEY_PROGRESS",summary:"Public-key upload authorized; verification pending"},
    {kind:"signing_key_outcome",at:row.updated_at,safe_code:"SIGNING_KEY_ROTATED",summary:"Key rotation completed"},
  ]});
  const c=mount(<Operations operationId={id} expired={vi.fn()} navigate={vi.fn()}/>);
  await userEvent.click(await screen.findByText("History",{exact:true}));
  expect(await screen.findByRole("heading",{name:"Public-key upload authorized; verification pending"})).toBeVisible();
  expect(screen.getByRole("heading",{name:"Key rotation completed"})).toBeVisible();
  expect(screen.queryByText("SIGNING_KEY_PROGRESS")).not.toBeInTheDocument();
  expect(screen.getByText("SIGNING_KEY_ROTATED")).toBeVisible();c.client.clear();
});

// Kind changes reset paging without discarding state/search; the view cache retains detail/back context.
it("filters operation types and retains the combined review context", async () => {
  const read = vi.spyOn(api, "operations").mockImplementation(readPage);
  const {client} = mount(<Operations operationId={null} expired={vi.fn()} navigate={vi.fn()}/>);
  await screen.findByRole("link", {name:/Import inspection/});
  await userEvent.selectOptions(screen.getByLabelText("State", {exact:true}), "waiting");
  await userEvent.type(screen.getByRole("searchbox"), "unit");
  await waitFor(()=>expect(read).toHaveBeenLastCalledWith(expect.objectContaining({query:"unit"}), expect.any(AbortSignal)));
  await userEvent.click(screen.getByRole("button", {name:"Page 3"}));
  await screen.findByText("Page 3 of 3");
  await userEvent.selectOptions(screen.getByLabelText("Operation type", {exact:true}), "signing_key");
  await waitFor(()=>expect(read).toHaveBeenLastCalledWith(expect.objectContaining({kind:"signing_key",state:"waiting",query:"unit",page:1}), expect.any(AbortSignal)));
  expect(client.getQueryData(["operations","view"])).toMatchObject({kind:"signing_key",state:"waiting",query:"unit",page:1});
});

// Unresolved maintenance must direct review instead of dismissing a supported administrator action.
it("explains that signing-key attention requires reviewing the original rotation", async () => {
  vi.spyOn(api,"operations").mockResolvedValue({...directory,items:[{...row,kind:"signing_key",state:"needs_attention"}]});
  mount(<Operations operationId={null} expired={vi.fn()} navigate={vi.fn()}/>);
  expect(await screen.findByText(/Key rotation is unresolved/)).toBeVisible();
  expect(screen.queryByText(/No action is required/)).not.toBeInTheDocument();
});

// Real OCI outcomes must never inherit simulation's no-cloud-change assurance.
it("identifies OCI operation details without a simulated provider notice", async()=>{
 vi.spyOn(api,"operation").mockResolvedValue({...detail,operation:{...row,provider_mode:"oci",kind:"organization_action",stage:"Prepare OCI bootstrap credential",guided_onboarding:true}});
 mount(<Operations operationId={id} expired={vi.fn()} navigate={vi.fn()}/>);
 await screen.findByText("Prepare OCI bootstrap credential");
 expect(screen.queryByText("OCI provider.")).toBeNull();
 expect(screen.queryByText("Simulated provider.")).toBeNull();
 await userEvent.click(screen.getByText("History",{exact:true}));
 await userEvent.click(screen.getByText("Operation record",{exact:true}));
 expect(screen.getByText("OCI",{exact:true})).toBeVisible();
});

// OCI history must keep real effects distinct from simulated success and failure descriptions.
it.each([["succeeded","OCI_SETUP_UNCERTAIN"],["needs_attention","OCI_SETUP_UNCERTAIN"],["needs_attention","OCI_SETUP_NOT_REQUIRED"]] as const)("describes OCI %s/%s timelines without simulation claims",async (state,safe_code)=>{
 vi.spyOn(api,"operation").mockResolvedValue({...detail,operation:{...row,provider_mode:"oci",kind:"organization_action",state,stage:"oci:baseline:"+"a".repeat(64)},steps:[{step_key:"oci:verify_recovery",state:"needs_attention",attempt_number:1,verified_at:null,safe_code}]});
 mount(<Operations operationId={id} expired={vi.fn()} navigate={vi.fn()}/>);
 await screen.findByText("Apply pinned configuration baseline");
 if(state==="succeeded")expect(screen.getByRole("region",{name:"Final result"})).toHaveTextContent("Succeeded");
 expect(screen.queryByText(/Local lifecycle simulation completed/)).toBeNull();
 expect(screen.getByRole("heading",{name:"Authenticate recovery password"})).toBeVisible();
 expect(screen.queryByText("Simulation issue",{exact:true})).toBeNull();
 expect(within(screen.getByRole("region",{name:"Steps and verification"})).getByText(safe_code==="OCI_SETUP_NOT_REQUIRED"?"Not required":"Needs attention",{exact:true})).toBeVisible();
 if(safe_code==="OCI_SETUP_NOT_REQUIRED")expect(within(screen.getByRole("region",{name:"Steps and verification"})).queryByText(/^Verified:/)).toBeNull();
 expect(screen.getByText("Apply pinned configuration baseline")).toBeVisible();
});

// A confirmed rejection reopens the same form with fresh admission and preserves the failed operation.
it("reopens a confirmed duplicate from its operation page",async()=>{
 const correction={person_id:id,name:"takenchild",home_region:"us-phoenix-1",tenancy_kind:"shared" as const};
 vi.spyOn(api,"operation").mockResolvedValue({...detail,operation:{...row,kind:"organization_action",provider_mode:"oci",guided_onboarding:true,state:"failed"},creation_correction:correction,steps:[{step_key:"oci:create_child",safe_code:"OCI_CREATE_NAME_TAKEN",state:"needs_attention",attempt_number:1,verified_at:null}]});
 vi.spyOn(api,"personWorkflow").mockResolvedValue({person:{id,name:"Synthetic employee",email:"employee@example.test"},context:{applied_version_id:id,proposed_version_id:id,configuration_id:id,registry_revision:1},provider_mode:"oci",current_baseline:{id,version_number:1,edit_revision:1,created_by:"test",created_at:row.accepted_at,published_by:"test",published_by_name:"Synthetic administrator",published_at:row.accepted_at,publication_mode:"oci",content_hash:"a".repeat(64),content:{policy_statements:["Allow example"],quota_statements:["set example quota"],monthly_budget_amount:"250",budget_currency:"USD"}},creation_regions:[{identifier:"us-phoenix-1",name:"Phoenix"}],review:null,source_present:true,is_manager:false,directory_status:"included",pending_operation_id:null,actions:["create_tenancy"],associations:[],shared_tenancies:[],transfer_recipients:[],merge_partners:[]});
 const submit=vi.spyOn(api,"organizationAction");
 mount(<Operations operationId={id} expired={vi.fn()} navigate={vi.fn()}/>);
 const trigger=await screen.findByRole("button",{name:"Change tenancy name"});
 await userEvent.click(trigger);
 const name=await screen.findByLabelText("Requested tenancy name");
 expect(name).toHaveValue("takenchild");await waitFor(()=>expect(name).toHaveFocus());
 expect(screen.getByLabelText("Home region")).toHaveValue("us-phoenix-1");
 expect(screen.getByLabelText("Tenancy type")).toHaveValue("shared");
 expect(screen.getByRole("button",{name:"Create tenancy"})).toBeDisabled();
 await userEvent.click(screen.getByRole("button",{name:"Close"}));
 expect(screen.getByRole("dialog")).toHaveAttribute("open");
 await userEvent.clear(name);await userEvent.type(name,"differentchild");
 expect(screen.getByRole("button",{name:"Create tenancy"})).toBeEnabled();
 submit.mockResolvedValue({operation_id:null,state:"succeeded",provider_mode:"application",accepted_at:row.accepted_at});
 await userEvent.click(screen.getByRole("button",{name:"Create tenancy"}));
 await screen.findByText("Decision saved");
 expect(submit).toHaveBeenCalledTimes(1);
 expect(submit.mock.calls[0][0]).toMatchObject({name:"differentchild",home_region:"us-phoenix-1",tenancy_kind:"shared"});
 await userEvent.click(screen.getByRole("button",{name:"Done"}));
 expect(trigger).toHaveFocus();
});

// Read the step's projected result and attempt count from the operation API.
it.each([["failed", "Failed", 1], ["needs_attention", "Needs attention", 2]] as const)(
  "shows the OCI override step as %s", async (state, label, attempt) => {
    vi.spyOn(api, "operation").mockResolvedValue({
      ...detail,
      operation: {...row, kind:"configuration_update", provider_mode:"oci", state},
      steps: [{step_key:"configuration:"+id, state, attempt_number:attempt, verified_at:null,
        safe_code:state==="failed"?"CONFIGURATION_REJECTED":"CONFIGURATION_UNVERIFIED"}],
    });
    vi.spyOn(api,"configurationProgress").mockRejectedValue(new ApiError(503));
    mount(<Operations operationId={id} expired={vi.fn()} navigate={vi.fn()}/>);
    const steps=within(await screen.findByRole("region",{name:"Steps and verification"}));
    expect(steps.getByText(label,{exact:true})).toBeVisible();
    expect(steps.getByText("Attempt "+attempt,{exact:true})).toBeVisible();
    expect(steps.queryByText(state==="failed"?"Needs attention":"Failed",{exact:true})).toBeNull();
  },
);


// Only baseline operations deep-link to the rollout panel; eligible OCI repairs still resume in place.
it.each([
  ["baseline_update","succeeded",false],
  ["baseline_update","needs_attention",true],
  ["override_change","failed",false],
  ["repair","needs_attention",true],
] as const)("shows actions for OCI %s in %s",async(change_kind,state,can_retry)=>{
  vi.spyOn(api,"operation").mockResolvedValue({...detail,
    operation:{...row,kind:"configuration_update",provider_mode:"oci",state}});
  const navigate=vi.fn();
  const progress=vi.spyOn(api,"configurationProgress").mockResolvedValue({
    operation_id:id,state,change_kind,can_retry,targets:[],
    baseline:{id,version_number:2,edit_revision:1,created_by:"test",created_at:row.accepted_at,
      publication_mode:"oci",content_hash:"a".repeat(64),
      content:{policy_statements:["Allow test"],quota_statements:["Quota test"],monthly_budget_amount:"250",budget_currency:"USD"}},
  });
  if(state==="succeeded")progress.mockRejectedValueOnce(new ApiError(503));
  mount(<Operations operationId={id} expired={vi.fn()} navigate={navigate}/>);
  await waitFor(()=>expect(progress).toHaveBeenCalledWith(id,expect.any(AbortSignal)));
  if(state==="succeeded"){
    expect(screen.queryByRole("link",{name:"Open baseline update"})).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button",{name:"Refresh"}));
  }
  if(change_kind==="baseline_update"){
    const link=await screen.findByRole("link",{name:"Open baseline update"});
    expect(link).toHaveAttribute("href","/configuration?update="+id);
    await userEvent.click(link);
    expect(navigate).toHaveBeenCalledWith("/configuration?update="+id);
  }else{
    if(can_retry)expect(await screen.findByRole("button",{name:"Resume configuration repair"})).toBeVisible();
    expect(screen.queryByRole("link",{name:"Open baseline update"})).not.toBeInTheDocument();
  }
  if(can_retry&&change_kind==="baseline_update")expect(screen.getByRole("button",{name:"Resume baseline update"})).toBeVisible();
});

// An OCI ownership step displays the tenancy target and the actual operation name.
it("labels the native transfer and its registered tenancy in operation details", async () => {
  vi.spyOn(api, "operation").mockResolvedValue({
    ...detail,
    operation: {...row, kind: "organization_action", provider_mode: "oci",
      title: "Transfer tenancy ownership", target_label: "Synthetic shared child",
      state: "needs_attention", stage: "Owner transfer needs verification", completed_at: null},
    steps: [{step_key: "apply_lifecycle", state: "needs_attention", attempt_number: 1,
      verified_at: null, safe_code: "OCI_OWNER_TRANSFER_UNVERIFIED"}],
  });
  mount(<Operations operationId={id} expired={vi.fn()} navigate={vi.fn()}/>);
  await screen.findByText("Synthetic shared child");
  expect(screen.getByRole("heading", {level: 3, name: "Transfer tenancy ownership"})).toBeVisible();
  expect(screen.queryByText("Apply simulated lifecycle")).toBeNull();
});
