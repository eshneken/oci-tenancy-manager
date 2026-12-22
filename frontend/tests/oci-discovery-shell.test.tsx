import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import { App } from "../src/App";
import { api, ApiError } from "../src/api";

// Exercise capability routing in the authenticated shell with synthetic identity and empty inventory.
function shell(capability: () => Promise<{enabled:boolean;provider_mode?:"oci"|"simulated"}>,signedIn=true) {
  history.replaceState(null,"","/oci/discovery");
  vi.spyOn(api,"session").mockResolvedValue(signedIn?{display_name:"Synthetic operator",workspace_id:"synthetic",expires_at:"2099-01-01T00:00:00Z"}:null);
  vi.spyOn(api,"branding").mockResolvedValue({environment:"local",display_name:"Forge",icon_url:null,logo_url:null});
  vi.spyOn(api,"corporateSignInStatus").mockResolvedValue({enabled:false});
  vi.spyOn(api,"emailPolicy").mockResolvedValue({environment:"local",delivery_enabled:false,redirected:false,effective_test_email:null});
  vi.spyOn(api,"operations").mockRejectedValue(new Error("unavailable count"));
  vi.spyOn(api,"organizationReviews").mockRejectedValue(new Error("unavailable count"));
  const status=vi.spyOn(api,"ociDiscoveryStatus").mockImplementation(capability);
  vi.spyOn(api,"ociDiscovery").mockResolvedValue({parent_tenancy_ocid:"synthetic-parent",organization_id:"synthetic-org",observed_at:"2026-11-30T12:00:00Z",regions:[],tenancies:[]});
  const client=new QueryClient({defaultOptions:{queries:{retry:false,gcTime:0}}});
  render(<QueryClientProvider client={client}><App/></QueryClientProvider>);
  return {client,status};
}

// Enable private navigation only for deployments that explicitly advertise OCI discovery.
it("gates navigation, preserves route on reload, and clears inventory on logout",async()=>{
  vi.spyOn(api,"logout").mockResolvedValue(undefined);
  const {client}=shell(async()=>({enabled:true}));
  expect(await screen.findByRole("heading",{name:"Parent Tenancy Info"})).toBeVisible();
  const link=screen.getByRole("link",{name:"Parent Tenancy Info"});
  expect(link).toHaveAttribute("aria-current","page");
  expect(screen.getByText("APPLICATION SETTINGS").nextElementSibling).toBe(link);
  fireEvent.click(link);
  await screen.findByText("No subscribed regions are ready.");
  expect(client.getQueryData(["oci-discovery"])).toBeDefined();
  fireEvent.click(screen.getByRole("button",{name:"Sign out"}));
  expect(await screen.findByRole("heading",{name:"Sign in"})).toBeVisible();
  expect(client.getQueryData(["oci-discovery"])).toBeUndefined();
  expect(client.getQueryData(["oci-discovery-status"])).toBeUndefined();
});

// Absent and explicitly disabled capabilities keep unsupported provider navigation hidden.
it.each([false,404])("keeps unavailable deployments honest (%s)",async value=>{
  shell(async()=>{if(value===404)throw new ApiError(404);return {enabled:false};});
  expect(await screen.findByRole("heading",{name:"Parent Tenancy Info unavailable"})).toBeVisible();
  expect(screen.queryByRole("link",{name:"Parent Tenancy Info"})).toBeNull();
});

// A failed capability read remains retryable and never masquerades as a disconnected installation.
it("retries capability failures",async()=>{
  const read=vi.fn().mockRejectedValueOnce(new ApiError(503)).mockResolvedValue({enabled:true});
  shell(read);
  expect(await screen.findByRole("alert")).toHaveTextContent("Discovery availability could not be verified");
  fireEvent.click(screen.getByRole("button",{name:"Try again"}));
  expect(await screen.findByRole("heading",{name:"Parent Tenancy Info"})).toBeVisible();
});

// Protected metadata acquisition must wait for a verified session and expire on authorization loss.
it("does not request capability while signed out",async()=>{
  const {status}=shell(async()=>({enabled:true}),false);
  expect(await screen.findByRole("heading",{name:"Sign in"})).toBeVisible();
  expect(status).not.toHaveBeenCalled();
});

// Pending capability state has its own status and an unauthorized capability ends the session.
it("announces capability loading and handles expiry",async()=>{
  let reject!:(value:unknown)=>void;
  shell(()=>new Promise((_,no)=>{reject=no;}));
  expect(await screen.findByText("Checking OCI discovery availability…")).toBeVisible();
  await act(async()=>reject(new ApiError(403)));
  expect(await screen.findByRole("heading",{name:"Sign in"})).toBeVisible();
});


// Carry the server's provider label into the shared screen for simulated review installations.
it("shows simulation metadata from the authenticated capability",async()=>{
  shell(async()=>({enabled:true,provider_mode:"simulated"}));
  expect(await screen.findByText("Simulation data. Organization, region and drift observations are synthetic.")).toBeVisible();
});
