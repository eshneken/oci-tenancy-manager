-- A replacement can clear only a window whose exact unused deadline was cancelled
-- in the same verified publication. Ordinary disclosure and rotation guards stay in force.
CREATE FUNCTION public.otm_repair_can_close_recovery_window(c public.otm_credential, verified_at timestamptz)
RETURNS boolean LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT c.first_disclosure_at IS NULL OR EXISTS(
  SELECT 1 FROM public.otm_operation o
  JOIN public.audit_event e ON e.workspace_id=o.workspace_id AND e.operation_id=o.id
   AND e.id=o.current_intent_event_id AND e.intent_revision=o.current_intent_revision
   AND e.kind='operation_intent' AND e.actor_subject=o.initiating_actor_subject
  JOIN public.otm_credential_version v ON v.workspace_id=c.workspace_id
   AND v.credential_id=c.id AND v.id=c.current_version_id
  WHERE o.workspace_id=c.workspace_id AND o.id=c.rotation_operation_id
   AND o.kind='recovery_password' AND o.state='cancelled' AND o.effect_knowledge='none'
   AND o.completed_at=verified_at AND o.updated_at=verified_at
   AND e.data->'intent'->>'phase'='rotation'
   AND e.data->'intent'->>'credential_id'=c.id::text
   AND e.data->'intent'->'location'=c.location
   AND e.data->'intent'->>'generation'=c.generation::text
   AND e.data->'intent'->>'exposure_generation'=c.exposure_generation::text
   AND e.data->'intent'->>'expected_current'=v.reference->>'version'
   AND (e.data->'intent'->>'due_at')::timestamptz=c.rotation_due_at
   AND NOT EXISTS(SELECT 1 FROM public.otm_operation_step s
    WHERE s.workspace_id=o.workspace_id AND s.operation_id=o.id)
 )
$$;

CREATE OR REPLACE FUNCTION public.otm_credential_guard() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
 DECLARE replacement jsonb;
 BEGIN
  IF TG_OP='UPDATE' AND NEW.principal_binding_id IS DISTINCT FROM OLD.principal_binding_id THEN
   replacement:=public.otm_recovery_replacement_proof(OLD.workspace_id,OLD.tenancy_id,NEW.rotation_operation_id);
   IF replacement IS NOT NULL AND OLD.state='usable' AND OLD.staged_version_id IS NULL
    AND public.otm_repair_can_close_recovery_window(OLD,NEW.updated_at)
    AND NEW.first_disclosure_at IS NULL AND NEW.active_window_grant_id IS NULL AND NEW.rotation_due_at IS NULL
    AND OLD.location=replacement->'prior'->'location' AND OLD.generation::text=replacement->>'prior_generation'
    AND NEW.location=replacement->'next'->'location'
    AND OLD.location->>'secret_reference'=NEW.location->>'secret_reference'
    AND NEW.principal_binding_id::text=NEW.location->'target'->>'subject_binding_id'
    AND NEW.generation=OLD.generation+1 AND NEW.updated_at=(replacement->>'verified_at')::timestamptz
    AND NEW.updated_at>=OLD.updated_at
    AND (to_jsonb(NEW)-'principal_binding_id'-'location'-'location_hash'-'generation'-'rotation_operation_id'-'current_version_id'-'updated_at'
      -'first_disclosure_at'-'active_window_grant_id'-'rotation_due_at')
     =(to_jsonb(OLD)-'principal_binding_id'-'location'-'location_hash'-'generation'-'rotation_operation_id'-'current_version_id'-'updated_at'
      -'first_disclosure_at'-'active_window_grant_id'-'rotation_due_at')
    AND EXISTS(SELECT 1 FROM public.otm_credential_version v WHERE v.workspace_id=NEW.workspace_id
      AND v.credential_id=NEW.id AND v.id=NEW.current_version_id AND v.reference=replacement->'next')
    AND EXISTS(SELECT 1 FROM public.otm_credential_version v WHERE v.workspace_id=OLD.workspace_id
      AND v.credential_id=OLD.id AND v.id=OLD.current_version_id AND v.reference=replacement->'prior')
    AND EXISTS(SELECT 1 FROM public.otm_managed_object_binding b WHERE b.workspace_id=NEW.workspace_id
      AND b.tenancy_id=NEW.tenancy_id AND b.id=NEW.principal_binding_id AND b.state='active'
      AND b.logical_key='identity/user/recovery' AND b.created_operation_id=NEW.rotation_operation_id)
   THEN RETURN NEW; END IF;
  END IF;
 END;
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

CREATE OR REPLACE FUNCTION public.otm_recovery_version_guard() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
 DECLARE c public.otm_credential%ROWTYPE; b public.otm_managed_object_binding%ROWTYPE; g jsonb; replacement jsonb;
 BEGIN
  SELECT * INTO c FROM public.otm_credential WHERE workspace_id=NEW.workspace_id AND id=NEW.credential_id;
  IF c.state='usable' AND c.staged_version_id IS NULL
     AND public.otm_repair_can_close_recovery_window(c,NEW.created_at)
     AND NEW.version_number=c.generation+1 THEN
   replacement:=public.otm_recovery_replacement_proof(c.workspace_id,c.tenancy_id,NEW.created_operation_id);
   IF replacement IS NOT NULL AND NEW.reference=replacement->'next'
    AND replacement->'prior'->'location'=c.location AND NEW.created_at=(replacement->>'verified_at')::timestamptz
    AND NEW.reference->'location'->>'credential_id'=NEW.credential_id::text
   THEN RETURN NEW; END IF;
  END IF;
  IF EXISTS(SELECT 1 FROM public.otm_tenancy t WHERE t.workspace_id=c.workspace_id AND t.id=c.tenancy_id AND t.provider_mode='oci')
   AND c.state='usable' AND c.generation=1 AND c.current_version_id=NEW.id THEN
   SELECT * INTO b FROM public.otm_managed_object_binding WHERE workspace_id=c.workspace_id AND tenancy_id=c.tenancy_id AND id=c.principal_binding_id;
   g:=public.otm_oci_management_source(c.workspace_id,c.tenancy_id,c.source_operation_id,b.source_evidence_event_id);
   IF NEW.version_number<>1 OR c.exposure_generation<>0 OR c.first_disclosure_at IS NOT NULL
    OR c.staged_version_id IS NOT NULL OR c.rotation_due_at IS NOT NULL OR c.active_window_grant_id IS NOT NULL
    OR NEW.created_operation_id IS DISTINCT FROM c.source_operation_id OR NEW.created_at IS DISTINCT FROM c.created_at
    OR c.rotation_operation_id IS DISTINCT FROM c.source_operation_id
    OR NEW.reference IS DISTINCT FROM jsonb_build_object('location',c.location,
     'version',g->'recovery'->'reference'->>'version_number','operation_id',c.source_operation_id::text)
   THEN RAISE EXCEPTION 'RECOVERY_VERSION_SCOPE_INVALID'; END IF;
   RETURN NEW;
  END IF;
 END;
 IF NOT EXISTS(SELECT 1 FROM public.otm_credential c
  WHERE c.workspace_id=NEW.workspace_id AND c.id=NEW.credential_id
   AND (c.location=NEW.reference->'location' OR (
        c.current_version_id IS NULL AND c.staged_version_id IS NULL
        AND c.location->>'secret_reference' IS NULL
        AND NEW.reference->'location'->>'secret_reference' IS NOT NULL
        AND (c.location-'secret_reference')=((NEW.reference->'location')-'secret_reference')
   ))
   AND NEW.reference->>'operation_id'=NEW.created_operation_id::text
   AND c.rotation_operation_id=NEW.created_operation_id
   AND c.state='rotating')
 THEN RAISE EXCEPTION 'RECOVERY_VERSION_SCOPE_INVALID'; END IF;
 RETURN NEW;
END $$;
