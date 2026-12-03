import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import { OciDiscovery, OciParentDriftCount } from "../src/OciDiscovery";
import { api, ApiError, type OciDiscoverySnapshot } from "../src/api";

const snapshot: OciDiscoverySnapshot = {
  parent_tenancy_ocid: "ocid1.tenancy.oc1..syntheticparent",
  organization_id: "ocid1.organization.oc1..synthetic",
  observed_at: "2026-11-30T12:00:00Z",
  regions: [{ identifier: "us-ashburn-1", name: "Ashburn" }],
  tenancies: [],
};

// Give each connection scenario an isolated cache and observable authorization-expiry handler.
function setup(providerMode: "oci" | "simulated" = "oci") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const expired = vi.fn();
  render(<QueryClientProvider client={client}><OciDiscovery expired={expired} providerMode={providerMode}/></QueryClientProvider>);
  return { client, expired };
}

// Keep configuration distinct from the Tenancies registry and avoid compartment acquisition.
it("shows connection context and subscribed regions without a second tenancy list", async () => {
  vi.spyOn(api,"ociDiscovery").mockResolvedValue(snapshot);
  const read=vi.spyOn(api,"ociCompartments");
  setup();
  expect(await screen.findByText(snapshot.parent_tenancy_ocid)).toBeVisible();
  expect(screen.getByText(snapshot.organization_id)).toBeVisible();
  expect(screen.getByRole("heading",{name:"Parent Tenancy Info"})).toBeVisible();
  expect(screen.getByRole("heading",{name:"Subscribed regions"})).toBeVisible();
  expect(screen.getByText("us-ashburn-1")).toBeVisible();
  expect(screen.queryByText("Synthetic child")).toBeNull();
  expect(screen.queryByRole("table")).toBeNull();
  expect(read).not.toHaveBeenCalled();
  expect(screen.getByRole("button",{name:"Next"})).toHaveAttribute("aria-disabled","true");
  expect(screen.getByRole("button",{name:"Previous"})).toHaveAttribute("aria-disabled","true");
  fireEvent.click(screen.getByRole("button",{name:"Previous"}));
  fireEvent.click(screen.getByRole("button",{name:"Next"}));
  expect(screen.getByText("1 region · Page 1 of 1")).toBeVisible();
});

// Keep long region inventories bounded, including a short last page and a shrinking refresh.
it("pages ten regions at a time and resets on refresh", async () => {
  const regions=Array.from({length:23},(_,i)=>({identifier:`synthetic-region-${i+1}`,name:`Region ${i+1}`}));
  const read=vi.spyOn(api,"ociDiscovery").mockResolvedValueOnce({...snapshot,regions}).mockResolvedValue(snapshot);
  setup();
  expect(await screen.findByText("23 regions · Page 1 of 3")).toBeVisible();
  expect(screen.getAllByRole("listitem")).toHaveLength(10);
  expect(screen.queryByText("synthetic-region-11")).toBeNull();
  fireEvent.click(screen.getByRole("button",{name:"Next"}));
  expect(screen.getByText("synthetic-region-11")).toBeVisible();
  fireEvent.click(screen.getByRole("button",{name:"Previous"}));
  expect(screen.getByText("synthetic-region-1")).toBeVisible();
  fireEvent.click(screen.getByRole("button",{name:"Next"}));
  fireEvent.click(screen.getByRole("button",{name:"Next"}));
  expect(screen.getAllByRole("listitem")).toHaveLength(3);
  expect(screen.getByRole("button",{name:"Next"})).toHaveAttribute("aria-disabled","true");
  fireEvent.click(screen.getByRole("button",{name:"Refresh discovery"}));
  expect(await screen.findByText("1 region · Page 1 of 1")).toBeVisible();
  expect(read).toHaveBeenCalledTimes(2);
});

// A successful empty read remains distinct from denied or unavailable OCI observations.
it("shows an empty region state", async () => {
  vi.spyOn(api,"ociDiscovery").mockResolvedValue({...snapshot,regions:[]});
  setup();
  expect(await screen.findByText("No subscribed regions are ready.")).toBeVisible();
  expect(screen.queryByRole("button",{name:"Next"})).toBeNull();
});

// Refresh failures hide stale facts, suppress private diagnostics and expire unauthorized sessions.
it("recovers from failed refresh and authorization loss", async () => {
  vi.spyOn(api,"ociDiscovery").mockResolvedValueOnce(snapshot).mockRejectedValueOnce(new Error("private provider details")).mockRejectedValueOnce(new ApiError(401)).mockResolvedValue(snapshot);
  const {expired}=setup();
  await screen.findByText(snapshot.parent_tenancy_ocid);
  fireEvent.click(screen.getByRole("button",{name:"Refresh discovery"}));
  expect(await screen.findByRole("alert")).toHaveTextContent("OCI discovery could not be verified");
  expect(screen.queryByText(snapshot.parent_tenancy_ocid)).toBeNull();
  expect(screen.queryByText(/private provider/)).toBeNull();
  fireEvent.click(screen.getByRole("button",{name:"Refresh discovery"}));
  await waitFor(()=>expect(expired).toHaveBeenCalledOnce());
  fireEvent.click(screen.getByRole("button",{name:"Refresh discovery"}));
  expect(await screen.findByText(snapshot.parent_tenancy_ocid)).toBeVisible();
});

// Pending reads announce progress and prevent parallel refreshes; simulation is explicit.
it("announces a pending synthetic observation", async () => {
  vi.spyOn(api,"ociDiscovery").mockImplementation(()=>new Promise(()=>{}));
  setup("simulated");
  expect(screen.getByRole("status")).toHaveTextContent("Loading OCI discovery");
  expect(screen.getByRole("button",{name:"Refreshing…"})).toBeDisabled();
  expect(screen.getByText("Simulation data. Organization, region and drift observations are synthetic.")).toBeVisible();
});


// Drift remains informational, pages independently, and refresh invalidates a formerly positive badge.
it("pages unmanaged children and shares the badge observation", async () => {
  const tenancies=Array.from({length:23},(_,i)=>({tenancy_ocid:`ocid1.tenancy.oc1..synthetic${i}`,name:`Child ${i}`,lifecycle_state:"ACTIVE"}));
  const read=vi.spyOn(api,"ociDiscovery").mockResolvedValueOnce({...snapshot,tenancies}).mockRejectedValueOnce(new Error("unavailable")).mockResolvedValue(snapshot);
  const client=new QueryClient({defaultOptions:{queries:{retry:false}}});
  render(<QueryClientProvider client={client}><OciParentDriftCount expired={vi.fn()}/><OciDiscovery expired={vi.fn()}/></QueryClientProvider>);
  expect(await screen.findByText("23 OCI child tenancies not registered in Atlas")).toBeInTheDocument();
  expect(read).toHaveBeenCalledTimes(1);
  const drift=within(screen.getByRole("region",{name:"Unregistered child tenancies"}));
  expect(drift.getAllByRole("listitem")).toHaveLength(10);
  fireEvent.click(drift.getByRole("button",{name:"Previous"}));
  fireEvent.click(drift.getByRole("button",{name:"Next"}));
  expect(drift.getByText("Child 10")).toBeVisible();
  fireEvent.click(drift.getByRole("button",{name:"Previous"}));
  expect(drift.getByText("Child 0")).toBeVisible();
  fireEvent.click(drift.getByRole("button",{name:"Next"}));
  fireEvent.click(drift.getByRole("button",{name:"Next"}));
  fireEvent.click(drift.getByRole("button",{name:"Next"}));
  expect(drift.getAllByRole("listitem")).toHaveLength(3);
  expect(screen.getByText("1 region · Page 1 of 1")).toBeVisible();
  fireEvent.click(screen.getByRole("button",{name:"Refresh discovery"}));
  await screen.findByRole("alert");
  expect(screen.queryByText("23",{selector:".nav-count"})).toBeNull();
  expect(screen.getByText("OCI parent drift count unavailable")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button",{name:"Refresh discovery"}));
  expect(await screen.findByText("No unregistered child tenancies found.")).toBeVisible();
  expect(screen.getByText("0 OCI child tenancies not registered in Atlas")).toBeInTheDocument();
  expect(screen.queryByText("23",{selector:".nav-count"})).toBeNull();
});
