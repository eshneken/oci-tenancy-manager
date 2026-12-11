-- Verify the owner-inclusive adoption manifest against the current exact handoff and authorized action.
CREATE OR REPLACE FUNCTION public.otm_oci_import_manifest(w text, t uuid, job uuid)
 RETURNS jsonb LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT a.data->'import_manifest'
 FROM public.otm_operation o
 JOIN public.otm_tenancy tenancy ON tenancy.workspace_id=o.workspace_id AND tenancy.id=t
 JOIN public.audit_event i ON i.workspace_id=o.workspace_id AND i.operation_id=o.id
  AND i.id=o.current_intent_event_id AND i.intent_revision=o.current_intent_revision
  AND i.kind='operation_intent'
 JOIN public.audit_event a ON a.workspace_id=o.workspace_id AND a.operation_id=o.id
  AND a.kind='onboarding_action' AND a.contract_version='oci-approval-1'
  AND a.actor_subject=o.responsible_actor_subject
  AND a.actor_snapshot->>'kind' IS DISTINCT FROM 'worker'
 JOIN public.otm_operation_step s ON s.workspace_id=o.workspace_id AND s.operation_id=o.id
  AND s.intent_revision=o.current_intent_revision AND s.intent_event_id=i.id
  AND s.step_key='oci:verify_handoff' AND s.state='verified'
 JOIN public.audit_event h ON h.workspace_id=s.workspace_id AND h.operation_id=s.operation_id
  AND h.id=s.evidence_event_id AND h.data=s.last_outcome
  AND h.kind='onboarding_outcome' AND h.contract_version='oci-handoff-1'
  AND h.actor_subject='otm-worker:oci-onboarding'
  AND h.actor_snapshot='{"kind":"worker","subject":"oci-onboarding"}'::jsonb
 WHERE o.workspace_id=w AND o.id=job AND o.kind='organization_action'
  AND tenancy.origin='import' AND tenancy.provider_mode='oci'
  AND tenancy.status='pending' AND tenancy.operation_id=o.id
  AND i.data->'intent'->>'onboarding_version'='5'
  AND i.data->'intent'->>'action'='import_tenancy'
  AND i.data->'intent'->>'import_adoption_contract'='import-adoption-1'
  AND i.data->'intent'->>'tenancy_kind'=tenancy.kind
  AND (tenancy.kind='shared' OR a.data->'import_manifest'->'members'->1 IS NULL)
  AND i.data->'intent'->>'pending_tenancy_id'=t::text
  AND i.data->'intent'->'oci_import_child'=h.data->'proof'->'child'
  AND i.data->'intent'->'oci_import_child'->>'tenancy_ocid'=tenancy.tenancy_ocid
  AND h.data->>'safe_code'='OCI_HANDOFF_VERIFIED'
  AND h.data->'import_inventory'->'complete'='true'::jsonb
  AND a.data->>'safe_code'='OCI_SETUP_APPROVED' AND a.data->>'operation_id'=o.id::text
  AND a.data->>'intent_event_id'=i.id::text AND a.data->>'baseline_id'=tenancy.baseline_version_id::text
  AND a.data->>'handoff_event_id'=h.id::text AND a.data->>'handoff_hash'=h.data_hash
  AND a.data->'import_manifest'->'inventory'=h.data->'import_inventory'
  AND jsonb_typeof(a.data->'import_manifest'->'members')='array'
  AND EXISTS (
   SELECT 1 FROM jsonb_array_elements(a.data->'import_manifest'->'members') AS m
   WHERE m->>'association_id'=i.data->'intent'->>'pending_association_id'
    AND m->>'person_id'=i.data->'intent'->'target'->>'person_id'
    AND m->'access'->'identity'->'administrator'='true'::jsonb
  )
 ORDER BY a.at DESC,a.id DESC LIMIT 1;
$$;
