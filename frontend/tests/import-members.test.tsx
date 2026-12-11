import {fireEvent,render,screen,within} from "@testing-library/react";
import {describe,expect,it,vi} from "vitest";
import {adoptionChoice,ImportMembers} from "../src/ImportMembers";
import {review} from "./import-members.fixture";

// Full lifecycle consent and an exact eligible administrator owner are mandatory before submission.
describe("existing user adoption",()=>{
  it("rejects incomplete, duplicate and ineligible choices",()=>{
    expect(adoptionChoice(review,{},true)).toBeNull();
    expect(adoptionChoice(review,{"user-owner":"owner"},false)).toBeNull();
    expect(adoptionChoice(review,{"user-member":"owner"},true)).toBeNull();
    expect(adoptionChoice(review,{"user-owner":"member"},true)).toBeNull();
    expect(adoptionChoice(review,{"user-owner":"owner","user-member":"owner"},true)).toBeNull();
    expect(adoptionChoice(review,{"user-owner":"owner","user-member":"unknown"},true)).toBeNull();
    expect(adoptionChoice(review,{"user-owner":"owner","user-member":"member"},true)).toEqual({inventory_hash:review.inventory_hash,members:[{user_ocid:"user-owner",person_id:"owner"},{user_ocid:"user-member",person_id:"member"}],lifecycle_confirmed:true});
  });
  it("shows independent scopes, limits owner selection and emits exact choices",()=>{
    const change=vi.fn(),confirm=vi.fn(),refresh=vi.fn();
    const {rerender}=render(<ImportMembers review={review} selected={{"user-owner":"owner"}} confirmed={false} busy={false} change={change} confirm={confirm} refresh={refresh}/>);
    expect(screen.getByText("Root · shared root scope")).toBeInTheDocument();
    const selects=screen.getAllByRole("combobox");
    expect(within(selects[1]).getByRole("option",{name:/Accountable owner/})).toBeDisabled();
    fireEvent.change(selects[1],{target:{value:"member"}});
    expect(change).toHaveBeenCalledWith({"user-owner":"owner","user-member":"member"});
    fireEvent.click(screen.getByRole("checkbox"));expect(confirm).toHaveBeenCalledWith(true);
    fireEvent.click(screen.getByRole("button",{name:"Refresh existing users"}));expect(refresh).toHaveBeenCalledOnce();
    rerender(<ImportMembers review={{...review,inventory:{...review.inventory,users:[]}}} selected={{}} confirmed={false} busy={true} change={change} confirm={confirm} refresh={refresh}/>);
    expect(screen.getByText(/No existing accounts were verified/)).toBeInTheDocument();
    expect(screen.getByRole("checkbox")).toBeDisabled();
  });
  it("shows the OCI name and username and keeps only email and OCID in the disclosure",()=>{
    render(<ImportMembers review={{...review, account_names:{"user-owner":"Sample Owner"}}} selected={{}} confirmed={false} busy={false} change={vi.fn()} confirm={vi.fn()} refresh={vi.fn()}/>);
    const row=screen.getByText("Sample Owner").closest("tr")!;
    const existing=within(row).getAllByRole("cell")[0];
    expect(within(existing).getByText("Existing admin")).toBeVisible();
    expect(within(existing).getByText("admin@example.test")).not.toBeVisible();
    fireEvent.click(within(existing).getByText("Identity identifiers"));
    expect(within(existing).getByText("admin@example.test")).toBeVisible();
    expect(within(existing).getByText("user-owner")).toBeVisible();
    expect(within(existing).queryByText(/scim-owner/i)).not.toBeInTheDocument();
    expect(screen.getByText("Existing member")).toBeVisible();
  });
  it("offers only existing administrator accounts for the individual owner",()=>{
    const individual={...review,owner_only:true,people:review.people.filter(person=>person.id==="owner")};
    const change=vi.fn();
    const props={selected:{},confirmed:false,busy:false,change,confirm:vi.fn(),refresh:vi.fn()};
    const {rerender}=render(<ImportMembers {...props} review={individual}/>);
    const select=screen.getByRole("combobox");
    expect(within(select).getAllByRole("option")).toHaveLength(2);
    fireEvent.change(select,{target:{value:"owner"}});
    expect(change).toHaveBeenCalledWith({"user-owner":"owner"});
    expect(adoptionChoice(individual,{"user-owner":"owner"},true)?.members).toEqual([{user_ocid:"user-owner",person_id:"owner"}]);
    expect(adoptionChoice(individual,{"user-owner":"owner","user-member":"member"},true)).toBeNull();
    rerender(<ImportMembers {...props} review={{...individual,inventory:{...review.inventory,users:[review.inventory.users[1]]}}}/>);
    expect(screen.getByText(/No existing OCI administrator accounts were verified/)).toBeVisible();
  });
  it("keeps oversized adoption choices visible and blocked",()=>{
    const people=Array.from({length:51},(_,i)=>({id:String(i),name:`Person ${i}`,email:`person${i}@example.test`}));
    const users=people.map((person,i)=>({...review.inventory.users[0],user_ocid:`user-${i}`,scim_id:`scim-${i}`,email:person.email}));
    const large={...review,owner_person_id:"0",people,inventory:{...review.inventory,users}};
    const selected=Object.fromEntries(people.map((person,i)=>[`user-${i}`,person.id]));
    expect(adoptionChoice(large,selected,true)).toBeNull();
    render(<ImportMembers review={large} selected={selected} confirmed={true} busy={false} change={vi.fn()} confirm={vi.fn()} refresh={vi.fn()}/>);
    expect(screen.getByRole("alert")).toHaveTextContent("Select 50 or fewer");
    expect(screen.getAllByRole("combobox")).toHaveLength(51);
  });
});
