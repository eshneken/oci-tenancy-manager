-- A finalized import reuses its original managed connection and protected onboarding receipts.
-- The registry event identifies the import intent as its source. Handoff proves the same child,
-- and completion ties the managed connection to verified finalization. During publication,
-- the same deletion may already have retired the connection before its membership transitions.
CREATE FUNCTION public.otm_termination_import_source(w text, t uuid, ending uuid DEFAULT NULL)
RETURNS uuid LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT source.id FROM public.otm_tenancy child
 JOIN public.otm_user_presence_connection c ON c.workspace_id=child.workspace_id AND c.tenancy_id=child.id
  AND c.provider_mode='oci' AND c.contract_version='oci-managed-connection-1'
  AND (c.state='active' OR (c.state='retired' AND c.retired_operation_id=ending))
 JOIN public.otm_operation source ON source.workspace_id=c.workspace_id AND source.id=c.created_operation_id
  AND source.kind='organization_action' AND source.state='succeeded'
 JOIN public.audit_event i ON i.workspace_id=source.workspace_id AND i.operation_id=source.id
  AND i.id=source.current_intent_event_id AND i.intent_revision=source.current_intent_revision
  AND i.kind='operation_intent'
 JOIN public.audit_event r ON r.workspace_id=source.workspace_id AND r.operation_id=source.id
  AND r.kind='onboarding_outcome' AND r.contract_version='oci-registry-pending-1'
  AND r.data->>'safe_code'='OCI_CHILD_REGISTERED_PENDING'
  AND r.data->>'workspace_id'=child.workspace_id AND r.data->>'operation_id'=source.id::text
  AND r.data->>'intent_event_id'=i.id::text AND r.data->>'creation_event_id'=i.id::text
  AND r.data->>'tenancy_id'=child.id::text
  AND (r.data->>'registered_at')::timestamptz=child.created_at
  AND r.data->'child'=i.data->'intent'->'oci_import_child'
 JOIN public.otm_operation_step s ON s.workspace_id=source.workspace_id AND s.operation_id=source.id
  AND s.intent_event_id=i.id AND s.intent_revision=source.current_intent_revision
  AND s.step_key='oci:verify_handoff' AND s.command_kind='oci_onboarding'
  AND s.state='verified' AND s.effect_knowledge IN ('none','known')
 JOIN public.audit_event h ON h.workspace_id=s.workspace_id AND h.operation_id=s.operation_id
  AND h.id=s.evidence_event_id AND h.data=s.last_outcome
  AND h.kind='onboarding_outcome' AND h.contract_version='oci-handoff-1'
  AND h.data->>'safe_code'='OCI_HANDOFF_VERIFIED'
  AND h.data->'proof'->'child'=r.data->'child'
 JOIN public.audit_event f ON f.workspace_id=source.workspace_id AND f.operation_id=source.id
  AND f.kind='onboarding_outcome' AND f.contract_version='oci-finalization-1'
  AND f.data->>'safe_code'='OCI_SETUP_COMPLETED' AND f.data->>'operation_id'=source.id::text
  AND f.data->>'intent_event_id'=i.id::text AND f.data->>'tenancy_id'=child.id::text
 JOIN public.audit_event g ON g.workspace_id=source.workspace_id AND g.operation_id=source.id
  AND g.id=c.source_evidence_event_id AND g.id::text=f.data->>'registration_event_id'
  AND g.kind='onboarding_outcome' AND g.contract_version='oci-management-1'
  AND g.data->>'safe_code'='OCI_MANAGEMENT_REGISTERED'
  AND g.data->>'connection_id'=c.id::text AND g.data->'signer'->'child'=r.data->'child'
 WHERE child.workspace_id=w AND child.id=t AND child.provider_mode='oci' AND child.origin='import'
  AND i.data->'intent'->>'action'='import_tenancy'
  AND i.data->'intent'->>'pending_tenancy_id'=child.id::text
  AND r.data->'child'->>'request_key'=source.id::text
  AND r.data->'child'->>'tenancy_ocid'=child.tenancy_ocid
  AND r.data->'child'->>'parent_tenancy_ocid'=child.parent_tenancy_ocid
  AND r.data->'child'->>'organization_id'=child.organization_id
  AND r.data->'child'->>'requested_home_region'=child.home_region
  AND r.actor_subject='otm-worker:oci-onboarding'
  AND h.actor_subject='otm-worker:oci-onboarding'
  AND f.actor_subject='otm-worker:oci-onboarding'
  AND g.actor_subject='otm-worker:oci-onboarding'
  AND r.actor_snapshot='{"kind":"worker","subject":"oci-onboarding"}'::jsonb
  AND h.actor_snapshot=r.actor_snapshot AND f.actor_snapshot=r.actor_snapshot AND g.actor_snapshot=r.actor_snapshot
$$;

-- Preserve the creation proof path and bind import deletion to its exact proven source.
CREATE OR REPLACE FUNCTION public.otm_termination_intent(w text, t uuid, o_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT e.data->'intent' FROM public.otm_tenancy child
 JOIN public.otm_operation o ON o.workspace_id=child.workspace_id AND o.id=o_id
 JOIN public.audit_event e ON e.workspace_id=o.workspace_id AND e.operation_id=o.id
  AND e.id=o.current_intent_event_id AND e.intent_revision=o.current_intent_revision
  AND e.kind='operation_intent'
 JOIN public.otm_operation source ON source.workspace_id=o.workspace_id
  AND source.id::text=e.data->'intent'->>'oci_termination_source' AND source.state='succeeded'
 LEFT JOIN public.otm_operation_step cs ON cs.workspace_id=source.workspace_id
  AND cs.operation_id=source.id AND cs.intent_revision=source.current_intent_revision
  AND cs.intent_event_id=source.current_intent_event_id
  AND cs.step_key='oci:create_child' AND cs.state='verified' AND cs.effect_knowledge='known'
 LEFT JOIN public.audit_event ce ON ce.workspace_id=cs.workspace_id AND ce.operation_id=cs.operation_id
  AND ce.id=cs.evidence_event_id AND ce.data=cs.last_outcome
  AND ce.kind='onboarding_outcome' AND ce.contract_version='oci-creation-1'
  AND ce.actor_subject='otm-worker:oci-onboarding'
 WHERE child.workspace_id=w AND child.id=t AND child.provider_mode='oci'
  AND o.kind='organization_action'
  AND e.data->'intent'->>'action'='delete_tenancy'
  AND e.data->'intent'->>'whole_tenancy_deletion'='true'
  AND e.data->'intent'->>'pending_tenancy_id'=child.id::text
  AND e.data->'intent'->>'parent_tenancy_ocid'=child.parent_tenancy_ocid
  AND e.data->'intent'->>'organization_id'=child.organization_id
  AND e.data->'intent'->'target'->>'tenancy_ocid'=child.tenancy_ocid
  AND ((child.origin='create' AND ce.data->>'safe_code'='OCI_CREATE_VERIFIED'
  AND ce.data->'child'->>'tenancy_ocid'=child.tenancy_ocid
  AND ce.data->'child'->>'parent_tenancy_ocid'=child.parent_tenancy_ocid
  AND ce.data->'child'->>'organization_id'=child.organization_id)
   OR (child.origin='import' AND source.id=public.otm_termination_import_source(w,t,o_id)))
$$;
