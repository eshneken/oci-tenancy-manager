import {fireEvent,render,screen,waitFor} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import {QueryClient,QueryClientProvider} from "@tanstack/react-query";
import {expect,it,vi} from "vitest";
import {AutomationAccessRepair,automationAccessIssue} from "../src/AutomationAccessRepair";
import {api,ApiError} from "../src/api";
import type {OperationDetail} from "../src/contracts";

const id="11111111-1111-4111-8111-111111111111";
const first="22222222-2222-4222-8222-222222222222";
const second="33333333-3333-4333-8333-333333333333";
const candidate="ocid1.user.oc1..replacement";
const preview={tenancy_id:id,tenancy_name:"Example child",user_name:"otm-automation",
  user_ocid:"ocid1.user.oc1..original",fingerprint:"test fingerprint",public_key:"TEST PUBLIC KEY",
  preview_hash:"a".repeat(64)};
const receipt={operation_id:first,provider_mode:"oci" as const,state:"queued" as const,accepted_at:"2026-12-08T12:00:00Z"};

// Return scoped operation results without touching a saved tenancy.
function mount(){
  const read=vi.spyOn(api,"automationRecoveryPreview").mockResolvedValue(preview);
  const verify=vi.spyOn(api,"verifyAutomationRecovery").mockResolvedValue(receipt);
  const operation=vi.spyOn(api,"operation").mockImplementation(async id=>({
    operation:{state:id===first?"failed":"succeeded"},
  } as OperationDetail));
  const expired=vi.fn(),recheck=vi.fn(),client=new QueryClient();
  render(<QueryClientProvider client={client}><AutomationAccessRepair tenancyId={id} disabled={false} expired={expired} recheck={recheck}/></QueryClientProvider>);
  return {read,verify,operation,expired,recheck};
}

// Complete the operator's exact new-user confirmation.
async function confirmNewUser(){
  await userEvent.click(screen.getByRole("button",{name:"Replace automation account"}));
  expect(await screen.findByLabelText("Existing public key")).toHaveValue(preview.public_key);
  const submit=screen.getByRole("button",{name:"Verify replacement"});
  expect(submit).toBeDisabled();
  await userEvent.type(screen.getByLabelText("New user OCID"),preview.user_ocid);
  await userEvent.click(screen.getByRole("checkbox"));
  expect(submit).toBeDisabled();
  fireEvent.change(screen.getByLabelText("New user OCID"),{target:{value:candidate}});
  expect(screen.getByRole("checkbox")).not.toBeChecked();
  await userEvent.click(screen.getByRole("checkbox"));
  return submit;
}

it("keeps failure in the single dialog and requests dependent checks only after cutover succeeds",async()=>{
  const c=mount();
  c.verify.mockResolvedValueOnce(receipt).mockResolvedValueOnce({...receipt,operation_id:second});
  const submit=await confirmNewUser();
  await userEvent.click(submit);
  expect(await screen.findByRole("alert")).toHaveTextContent("Atlas could not verify the replacement");
  expect(c.recheck).not.toHaveBeenCalled();
  expect(c.verify).toHaveBeenCalledWith(id,expect.objectContaining({
    preview_hash:preview.preview_hash,user_ocid:candidate,acknowledged:true,
    client_request_key:expect.any(String),
  }),expect.any(AbortSignal));
  await userEvent.click(submit);
  await waitFor(()=>expect(c.recheck).toHaveBeenCalledExactlyOnceWith(second));
  expect(screen.queryByLabelText("Existing public key")).not.toBeInTheDocument();
});

it("drops a changed preview and requires the operator to reopen",async()=>{
  const c=mount();
  c.verify.mockRejectedValueOnce(new ApiError(409));
  const submit=await confirmNewUser();
  await userEvent.click(submit);
  expect(await screen.findByRole("alert")).toHaveTextContent("recovery details changed");
  expect(screen.queryByRole("button",{name:"Verify replacement"})).not.toBeInTheDocument();
  expect(c.recheck).not.toHaveBeenCalled();
});

it("keeps an uncertain submission retry on the same request key",async()=>{
  const c=mount();
  c.verify.mockRejectedValueOnce(new Error("unavailable"));
  const submit=await confirmNewUser();
  await userEvent.click(submit);
  expect(await screen.findByRole("alert")).toHaveTextContent("Try again with the same OCID");
  await userEvent.click(submit);
  await waitFor(()=>expect(c.verify).toHaveBeenCalledTimes(2));
  expect(c.verify.mock.calls[1][1]).toEqual(c.verify.mock.calls[0][1]);
});

it("reports only fresh evidence and distinguishes missing from unverified access",()=>{
  expect(automationAccessIssue({state:"missing"})).toBe("Automation account missing");
  expect(automationAccessIssue({state:"missing",stale:true})).toBeNull();
  expect(automationAccessIssue(undefined,undefined,true)).toBe("Automation signing key missing");
  expect(automationAccessIssue(undefined,{group:"missing"})).toBe("Automation assignments missing");
  expect(automationAccessIssue({state:"unknown",checked_at:"2026-12-08T12:00:00Z"})).toBe("Automation access unable to verify");
  expect(automationAccessIssue({state:"unknown"})).toBeNull();
});
