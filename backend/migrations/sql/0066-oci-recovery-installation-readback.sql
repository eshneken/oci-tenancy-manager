-- Reopen only the acknowledged password write; the retained fence forces readback.
CREATE FUNCTION public.otm_oci_recovery_installation_reopen(
 previous public.otm_credential, changed public.otm_credential
) RETURNS boolean LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT pg_catalog.has_table_privilege(current_user,'public.otm_managed_object_binding','INSERT')
  AND previous.state='unknown' AND changed.state='rotating'
  AND changed.updated_at>=previous.updated_at
  AND (to_jsonb(previous)-'state'-'updated_at')=(to_jsonb(changed)-'state'-'updated_at')
  AND previous.first_disclosure_at IS NOT NULL AND previous.rotation_due_at<=changed.updated_at
  AND previous.current_version_id IS NOT NULL AND previous.staged_version_id IS NOT NULL
  AND EXISTS(
   SELECT 1 FROM public.otm_operation o
   JOIN public.otm_tenancy t ON t.workspace_id=o.workspace_id AND t.id=previous.tenancy_id
   JOIN public.otm_operation_step s ON s.workspace_id=o.workspace_id AND s.operation_id=o.id
    AND s.intent_revision=o.current_intent_revision AND s.intent_event_id=o.current_intent_event_id
   JOIN public.audit_event i ON i.workspace_id=o.workspace_id AND i.operation_id=o.id
    AND i.id=o.current_intent_event_id AND i.kind='operation_intent'
   JOIN public.audit_event a ON a.workspace_id=o.workspace_id AND a.operation_id=o.id
    AND a.id::text=s.inputs->>'installation_event_id' AND a.kind='onboarding_outcome'
    AND a.contract_version='oci-password-install-1'
    AND a.actor_subject='otm-worker:recovery-password'
   JOIN public.audit_event e ON e.workspace_id=o.workspace_id AND e.operation_id=o.id
    AND e.id=s.evidence_event_id AND e.kind='recovery_password_outcome' AND e.data=s.last_outcome
    AND e.actor_subject='otm-worker:recovery-password'
   JOIN public.otm_credential_version v ON v.workspace_id=o.workspace_id AND v.credential_id=previous.id
    AND v.id=previous.staged_version_id AND v.created_operation_id=o.id
   WHERE o.workspace_id=previous.workspace_id AND o.id=previous.rotation_operation_id
    AND o.kind='recovery_password' AND o.state='needs_attention' AND o.effect_knowledge='unknown'
    AND t.provider_mode='oci' AND t.status='active' AND t.operation_id IS NULL
    AND i.data->'intent'->>'phase'='rotation'
    AND i.data->'intent'->>'credential_id'=previous.id::text
    AND (i.data->'intent'->>'due_at')::timestamptz=previous.rotation_due_at
    AND s.command_kind='recovery_password' AND s.step_key='recovery_password:'||previous.id::text
    AND s.state='needs_attention' AND s.effect_knowledge='unknown'
    AND s.attempt_number=1 AND s.execution_generation=1 AND s.current_attempt_id IS NOT NULL
    AND s.inputs->>'oci_rotation_phase'='password_sent'
    AND NOT (s.inputs ? 'oci_installation_reopened_at')
    AND s.inputs->'candidate'=v.reference AND a.data->'version'=v.reference
    AND a.data->'context'=s.inputs->'machine_context'
    AND a.data->'context'->>'attempt_id'=s.current_attempt_id::text
    AND a.data->'receipt'->>'revision' IS NULL AND a.data->'receipt'->>'password_set_at' IS NULL
    AND e.data->>'safe_code'='RECOVERY_PASSWORD_UNKNOWN'
    AND e.data->>'credential_id'=previous.id::text
  );
$$;

-- Preserve preflight reconciliation and all immutable credential guards.
CREATE OR REPLACE FUNCTION public.otm_credential_guard() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
 DECLARE g jsonb; b public.otm_managed_object_binding%ROWTYPE; wanted jsonb;
 BEGIN
  IF TG_OP='INSERT' AND EXISTS(SELECT 1 FROM public.otm_tenancy t WHERE t.workspace_id=NEW.workspace_id AND t.id=NEW.tenancy_id AND t.provider_mode='oci') THEN
   SELECT * INTO b FROM public.otm_managed_object_binding WHERE workspace_id=NEW.workspace_id AND tenancy_id=NEW.tenancy_id AND id=NEW.principal_binding_id;
   g:=public.otm_oci_management_source(NEW.workspace_id,NEW.tenancy_id,NEW.source_operation_id,b.source_evidence_event_id);
   wanted:=jsonb_build_object('credential_id',NEW.id::text,'secret_reference',g->'recovery'->'reference'->>'secret_ocid',
    'target',public.otm_oci_bound_target(NEW.workspace_id,NEW.tenancy_id,NEW.principal_binding_id));
   IF NEW.state<>'usable' OR NEW.generation<>1 OR NEW.exposure_generation<>0 OR NEW.current_version_id IS NULL
    OR NEW.staged_version_id IS NOT NULL OR NEW.first_disclosure_at IS NOT NULL OR NEW.rotation_due_at IS NOT NULL
    OR NEW.active_window_grant_id IS NOT NULL OR NEW.rotation_operation_id IS DISTINCT FROM NEW.source_operation_id
    OR NEW.created_at<>NEW.updated_at OR b.logical_key IS DISTINCT FROM 'identity/user/recovery'
    OR NEW.id::text IS DISTINCT FROM g->'recovery'->'reference'->'binding'->>'credential_id'
    OR NEW.location IS DISTINCT FROM wanted OR wanted->'target' IS NULL OR wanted->'target'='null'::jsonb
   THEN RAISE EXCEPTION 'RECOVERY_CREDENTIAL_SCOPE_INVALID'; END IF;
   RETURN NEW;
  END IF;
 END;
 IF TG_OP='INSERT' THEN
  IF NEW.state<>'staging' OR NEW.generation<>1 OR NEW.exposure_generation<>0
     OR NEW.current_version_id IS NOT NULL OR NEW.staged_version_id IS NOT NULL
     OR NEW.first_disclosure_at IS NOT NULL
  THEN RAISE EXCEPTION 'RECOVERY_CREDENTIAL_INITIAL_REQUIRED'; END IF;
  IF NOT EXISTS(
   SELECT 1 FROM public.otm_managed_object_binding b JOIN public.otm_tenancy t
    ON t.workspace_id=b.workspace_id AND t.id=b.tenancy_id
   WHERE b.workspace_id=NEW.workspace_id AND b.tenancy_id=NEW.tenancy_id
    AND b.id=NEW.principal_binding_id AND b.logical_key='identity/user/recovery'
    AND b.state='active' AND b.created_operation_id=NEW.source_operation_id
    AND t.status='pending' AND t.operation_id=NEW.source_operation_id
    AND NEW.location->>'credential_id'=NEW.id::text
    AND NEW.location->'target'->>'workspace_id'=NEW.workspace_id
    AND NEW.location->'target'->>'tenancy_id'=NEW.tenancy_id::text
    AND NEW.location->'target'->>'subject_binding_id'=b.id::text
    AND NEW.location->'target'->>'purpose'='recovery'
    AND NEW.location->'target'->>'scim_resource_id'=b.scim_resource_id
    AND NEW.location->'target'->>'provider_ocid'=b.provider_ocid
    AND NEW.location->'target'->>'tenancy_ocid'=t.tenancy_ocid
  ) THEN RAISE EXCEPTION 'RECOVERY_CREDENTIAL_SCOPE_INVALID'; END IF;
  RETURN NEW;
 END IF;
 IF (to_jsonb(NEW)-'location'-'location_hash'-'state'-'generation'-'current_version_id'-'staged_version_id'
      -'exposure_generation'-'first_disclosure_at'-'rotation_due_at'-'active_window_grant_id'
      -'rotation_operation_id'-'updated_at')
    IS DISTINCT FROM
    (to_jsonb(OLD)-'location'-'location_hash'-'state'-'generation'-'current_version_id'-'staged_version_id'
      -'exposure_generation'-'first_disclosure_at'-'rotation_due_at'-'active_window_grant_id'
      -'rotation_operation_id'-'updated_at')
 THEN RAISE EXCEPTION 'RECOVERY_CREDENTIAL_BINDING_IMMUTABLE'; END IF;
 IF NEW.location IS DISTINCT FROM OLD.location OR NEW.location_hash<>OLD.location_hash THEN
  IF OLD.state<>'rotating' OR OLD.current_version_id IS NOT NULL
    OR OLD.location->>'secret_reference' IS NOT NULL
    OR NEW.location->>'secret_reference' IS NULL
    OR (OLD.location-'secret_reference') IS DISTINCT FROM (NEW.location-'secret_reference')
    OR NOT EXISTS(SELECT 1 FROM public.otm_credential_version v
      WHERE v.workspace_id=OLD.workspace_id AND v.credential_id=OLD.id
       AND v.created_operation_id=OLD.rotation_operation_id AND v.id=NEW.staged_version_id
       AND v.reference->'location'=NEW.location)
  THEN RAISE EXCEPTION 'RECOVERY_ALLOCATION_BINDING_INVALID'; END IF;
 END IF;
 IF OLD.state='unknown' AND NEW.state NOT IN ('unknown','usable','retired')
    AND NOT public.otm_oci_recovery_preflight_reopen(OLD,NEW)
    AND NOT public.otm_oci_recovery_installation_reopen(OLD,NEW)
 THEN RAISE EXCEPTION 'RECOVERY_RECONCILIATION_REQUIRED'; END IF;
 IF NEW.rotation_operation_id<>OLD.rotation_operation_id
    AND NOT (OLD.first_disclosure_at IS NULL AND NEW.first_disclosure_at IS NOT NULL)
 THEN RAISE EXCEPTION 'RECOVERY_OPERATION_IMMUTABLE'; END IF;
 IF NEW.exposure_generation<>OLD.exposure_generation
    AND NOT (OLD.first_disclosure_at IS NULL AND NEW.first_disclosure_at IS NOT NULL)
 THEN RAISE EXCEPTION 'RECOVERY_EXPOSURE_GENERATION_IMMUTABLE'; END IF;
 IF OLD.first_disclosure_at IS NOT NULL AND NEW.first_disclosure_at IS NOT NULL
   AND (NEW.first_disclosure_at<>OLD.first_disclosure_at OR NEW.rotation_due_at<>OLD.rotation_due_at
        OR NEW.active_window_grant_id<>OLD.active_window_grant_id
        OR NEW.exposure_generation<>OLD.exposure_generation
        OR NEW.rotation_operation_id<>OLD.rotation_operation_id)
 THEN RAISE EXCEPTION 'RECOVERY_DEADLINE_IMMUTABLE'; END IF;
 IF OLD.first_disclosure_at IS NULL AND NEW.first_disclosure_at IS NOT NULL THEN
  IF OLD.state<>'usable' OR NEW.state<>'usable' OR NEW.generation<>OLD.generation
    OR NEW.current_version_id IS DISTINCT FROM OLD.current_version_id
    OR NEW.exposure_generation<>OLD.exposure_generation+1
    OR NOT EXISTS(
     SELECT 1 FROM public.otm_operation o JOIN public.audit_event e
      ON e.workspace_id=o.workspace_id AND e.operation_id=o.id AND e.id=o.current_intent_event_id
     WHERE o.workspace_id=NEW.workspace_id AND o.id=NEW.rotation_operation_id
      AND o.kind='recovery_password' AND o.state IN ('queued','waiting')
      AND e.kind='operation_intent' AND e.data->'intent'->>'phase'='rotation'
      AND e.data->'intent'->>'credential_id'=NEW.id::text
      AND (e.data->'intent'->>'due_at')::timestamptz=NEW.rotation_due_at
      AND (e.data->'intent'->>'exposure_generation')::integer=NEW.exposure_generation
    )
  THEN RAISE EXCEPTION 'RECOVERY_EXPOSURE_OPERATION_REQUIRED'; END IF;
 END IF;
 IF NEW.current_version_id IS DISTINCT FROM OLD.current_version_id
    OR NEW.state='usable' AND OLD.state<>'usable'
    OR NEW.generation<>OLD.generation
    OR OLD.first_disclosure_at IS NOT NULL AND NEW.first_disclosure_at IS NULL
 THEN
  IF NEW.state<>'usable' OR NEW.current_version_id IS NULL
    OR NEW.current_version_id IS DISTINCT FROM OLD.staged_version_id
    OR NEW.generation<>OLD.generation+(CASE WHEN OLD.first_disclosure_at IS NULL THEN 0 ELSE 1 END)
    OR NOT EXISTS(
     SELECT 1 FROM public.audit_event e JOIN public.otm_credential_version v
       ON v.workspace_id=e.workspace_id AND v.created_operation_id=e.operation_id
     WHERE e.workspace_id=NEW.workspace_id AND e.operation_id=OLD.rotation_operation_id
      AND e.kind='recovery_password_outcome' AND e.data->>'state'='verified'
      AND e.data->>'credential_id'=NEW.id::text AND e.data->>'effect'='known'
      AND v.credential_id=NEW.id AND v.id=NEW.current_version_id
      AND v.reference=e.data->'version'
    )
  THEN RAISE EXCEPTION 'RECOVERY_VERIFIED_ROTATION_REQUIRED'; END IF;
 END IF;
 RETURN NEW;
END $$;
