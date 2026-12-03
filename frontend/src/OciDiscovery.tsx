import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api, ApiError } from "./api";

// Share the same administrator-only observation between the settings page and navigation badge.
function useParentInformation(expired: () => void) {
  const inventory = useQuery({
    queryKey: ["oci-discovery"],
    queryFn: ({ signal }) => api.ociDiscovery(signal),
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    staleTime: Infinity,
  });
  useEffect(() => {
    if (inventory.error instanceof ApiError && [401, 403].includes(inventory.error.status)) expired();
  }, [inventory.error, expired]);
  return inventory;
}

// Read-only discovery never adopts a child; unknown counts cannot masquerade as no drift.
export function OciParentDriftCount({ expired }: { expired: () => void }) {
  const inventory = useParentInformation(expired);
  const count = inventory.data?.tenancies.length;
  const verified = !inventory.isFetching && !inventory.isError && count !== undefined;
  const description = verified ? `${count} OCI child tenancies not registered in Atlas` : "OCI parent drift count unavailable";
  return <>
    <span id="navigation-oci-parent-count" className="sr-only">{description}</span>
    {verified && count > 0 && <span className="nav-count" aria-hidden="true" title={description}>{count}</span>}
  </>;
}

// Keep Atlas-owned tenancies in their registry and page only unmatched provider observations here.
export function OciDiscovery({ expired, providerMode = "oci" }: { expired: () => void; providerMode?: "oci" | "simulated" }) {
  const [page, setPage] = useState(1);
  const [driftPage, setDriftPage] = useState(1);
  const pageSize = 10;
  const inventory = useParentInformation(expired);
  const regions = inventory.data?.regions ?? [];
  const pages = Math.max(1, Math.ceil(regions.length / pageSize));
  const currentPage = Math.min(page, pages);

  const children = inventory.data?.tenancies ?? [];
  const driftPages = Math.max(1, Math.ceil(children.length / pageSize));
  const currentDriftPage = Math.min(driftPage, driftPages);

  return <>
    <div className="page-heading">
      <div><h1 tabIndex={-1}>Parent Tenancy Info</h1><p>Inspect the connected organization and its subscribed regions.</p></div>
      <button className="button secondary" disabled={inventory.isFetching} onClick={() => { setPage(1); setDriftPage(1); void inventory.refetch(); }}>{inventory.isFetching ? "Refreshing…" : "Refresh discovery"}</button>
    </div>
    {providerMode === "simulated" && <p className="notice">Simulation data. Organization, region and drift observations are synthetic.</p>}
    {inventory.isPending && <p role="status">Loading OCI discovery…</p>}
    {inventory.isError && <p className="alert" role="alert">OCI discovery could not be verified. Check the connection and approved permissions, then refresh discovery.</p>}
    {inventory.data && !inventory.isError && !inventory.isFetching && <>
      <section className="table-panel oci-discovery-context" aria-label="Connected OCI organization">
        <dl><div><dt>Parent tenancy OCID</dt><dd><code>{inventory.data.parent_tenancy_ocid}</code></dd></div><div><dt>Organization OCID</dt><dd><code>{inventory.data.organization_id}</code></dd></div><div><dt>Observed (UTC)</dt><dd><time dateTime={inventory.data.observed_at}>{new Date(inventory.data.observed_at).toLocaleString("en-US", {timeZone:"UTC",timeZoneName:"short"})}</time></dd></div></dl>
      </section>
      <section className="table-panel oci-discovery-panel" aria-labelledby="oci-drift-title">
        <div className="table-toolbar"><h2 id="oci-drift-title">Unregistered child tenancies</h2></div>
        <p className="oci-discovery-explanation">These OCI children are absent from the Atlas tenancy registry. Discovery does not import them or assign an owner.</p>
        {children.length ? <>
          <ul className="oci-parent-drift-list">{children.slice((currentDriftPage - 1) * pageSize, currentDriftPage * pageSize).map(child => <li key={child.tenancy_ocid}><strong>{child.name}</strong><code>{child.tenancy_ocid}</code><span>{child.lifecycle_state}</span></li>)}</ul>
          <div className="table-footer"><p role="status">{children.length} unregistered · Page {currentDriftPage} of {driftPages}</p><div className="pagination" role="group" aria-label="Unregistered child tenancies pagination">
            <button className="button secondary" aria-disabled={currentDriftPage <= 1} onClick={() => { if (currentDriftPage > 1) setDriftPage(currentDriftPage - 1); }}>Previous</button>
            <button className="button secondary" aria-disabled={currentDriftPage >= driftPages} onClick={() => { if (currentDriftPage < driftPages) setDriftPage(currentDriftPage + 1); }}>Next</button>
          </div></div>
        </> : <p className="oci-discovery-empty">No unregistered child tenancies found.</p>}
      </section>
      <section className="table-panel oci-discovery-panel" aria-labelledby="oci-regions-title">
        <div className="table-toolbar"><h2 id="oci-regions-title">Subscribed regions</h2></div>
        {regions.length ? <>
          <ul className="oci-discovery-regions">{regions.slice((currentPage - 1) * pageSize, currentPage * pageSize).map(row => <li key={row.identifier}><code>{row.identifier}</code></li>)}</ul>
          <div className="table-footer"><p role="status">{regions.length} {regions.length === 1 ? "region" : "regions"} · Page {currentPage} of {pages}</p><div className="pagination" role="group" aria-label="Subscribed regions pagination">
            <button className="button secondary" aria-disabled={currentPage <= 1} onClick={() => { if (currentPage > 1) setPage(currentPage - 1); }}>Previous</button>
            <button className="button secondary" aria-disabled={currentPage >= pages} onClick={() => { if (currentPage < pages) setPage(currentPage + 1); }}>Next</button>
          </div></div>
        </> : <p className="oci-discovery-empty">No subscribed regions are ready.</p>}
      </section>
    </>}
  </>;
}
