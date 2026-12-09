-- Attach the verified replacement to Vault CURRENT without changing its version.
CREATE FUNCTION public.otm_recovery_same_password_proof(w text, t uuid, job_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT e.data FROM public.otm_operation o
 JOIN public.otm_tenancy child ON child.workspace_id=o.workspace_id AND child.id=t
  AND child.operation_id=o.id AND child.provider_mode='oci' AND child.status='active'
 JOIN public.audit_event i ON i.workspace_id=o.workspace_id AND i.operation_id=o.id
  AND i.id=o.current_intent_event_id AND i.intent_revision=o.current_intent_revision
  AND i.kind='operation_intent' AND i.contract_version='recovery-network-repair-1'
  AND i.actor_subject=o.initiating_actor_subject
 JOIN public.audit_event e ON e.workspace_id=o.workspace_id AND e.operation_id=o.id
  AND e.kind='onboarding_outcome' AND e.contract_version='oci-recovery-replacement-1'
  AND e.actor_subject='otm-worker:recovery-replacement'
  AND e.actor_snapshot='{"kind":"worker","subject":"recovery-replacement"}'::jsonb
 JOIN public.otm_operation_step s ON s.workspace_id=o.workspace_id AND s.operation_id=o.id
  AND s.intent_revision=o.current_intent_revision AND s.intent_event_id=i.id
  AND s.step_key='oci:recovery_replace:authenticate' AND s.command_kind='oci_onboarding'
  AND s.state='verified' AND s.effect_knowledge='known'
 JOIN public.audit_event a ON a.workspace_id=o.workspace_id AND a.operation_id=o.id
  AND a.id=s.evidence_event_id AND a.data=s.last_outcome
  AND a.kind='onboarding_outcome' AND a.contract_version='oci-recovery-replacement-step-1'
  AND a.actor_subject=e.actor_subject AND a.actor_snapshot=e.actor_snapshot
 WHERE o.workspace_id=w AND o.id=job_id
  AND o.kind='recovery_network_repair' AND o.state IN ('running','succeeded') AND o.effect_knowledge='known'
  AND i.data->'intent'->'full_replacement'='true'::jsonb
  AND i.data->'intent'->'snapshot'->>'tenancy_id'=child.id::text
  AND i.data->'intent'->'snapshot'->'subjects'->1=e.data->'prior'->'location'->'target'
  AND e.data->'next'->'location'->'target'->>'tenancy_id'=child.id::text
  AND e.data->'next'->>'operation_id'=o.id::text
  AND e.data->'result'->'authentication'=a.data->'receipt'
  AND a.data->'receipt'->'reference'=e.data->'result'->'current'
  AND e.data->'plan'->'previous'=e.data->'result'->'current'
  AND e.data->'next'->>'version'=e.data->'prior'->>'version'
  AND e.data->'result'->'current'->>'version_number'=e.data->'next'->>'version'
  AND e.data->'result'->'current'->>'secret_ocid'=e.data->'prior'->'location'->>'secret_reference'
  AND e.data->'next'->'location'->>'secret_reference'=e.data->'prior'->'location'->>'secret_reference'
  AND a.data->>'attempt_id'=s.current_attempt_id::text
  AND NOT EXISTS (
   SELECT 1 FROM (VALUES
    ('create','subject'),('grant_group','group'),('grant_role','role'),
    ('install','installation'),('console_policy','console')
   ) AS required(phase, field)
   WHERE NOT EXISTS (SELECT 1 FROM public.otm_operation_step verified
    JOIN public.audit_event proof ON proof.workspace_id=verified.workspace_id
     AND proof.operation_id=verified.operation_id AND proof.id=verified.evidence_event_id
     AND proof.kind='onboarding_outcome' AND proof.contract_version='oci-recovery-replacement-step-1'
     AND proof.actor_subject=e.actor_subject AND proof.actor_snapshot=e.actor_snapshot
     AND proof.data=verified.last_outcome AND proof.data->'verified'='true'::jsonb
    WHERE verified.workspace_id=o.workspace_id AND verified.operation_id=o.id
     AND verified.intent_event_id=i.id AND verified.intent_revision=o.current_intent_revision
     AND verified.step_key='oci:recovery_replace:'||required.phase
     AND verified.state='verified' AND verified.effect_knowledge='known'
     AND proof.data->'receipt'=e.data->'result'->required.field)
  )
  AND e.at=(e.data->>'verified_at')::timestamptz
  AND pg_catalog.has_table_privilege(current_user,'public.otm_managed_object_binding','INSERT')
$$;

ALTER FUNCTION public.otm_recovery_replacement_proof(text,uuid,uuid)
 RENAME TO otm_recovery_rotated_password_proof;
CREATE FUNCTION public.otm_recovery_replacement_proof(w text,t uuid,job_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT coalesce(public.otm_recovery_same_password_proof(w,t,job_id),
                 public.otm_recovery_rotated_password_proof(w,t,job_id))
$$;


-- A replacement preserves every exposure field and can rebind only an unused original rotation.
CREATE FUNCTION public.otm_repair_preserves_recovery_window(c public.otm_credential)
RETURNS boolean LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT c.first_disclosure_at IS NULL OR EXISTS(
  SELECT 1 FROM public.otm_operation o
  JOIN public.audit_event e ON e.workspace_id=o.workspace_id AND e.operation_id=o.id
    AND e.id=o.current_intent_event_id AND e.intent_revision=o.current_intent_revision
    AND e.kind='operation_intent' AND e.actor_subject=o.initiating_actor_subject
  JOIN public.otm_credential_version v ON v.workspace_id=c.workspace_id
   AND v.credential_id=c.id AND v.id=c.current_version_id
  WHERE o.workspace_id=c.workspace_id AND o.id=c.rotation_operation_id
   AND o.kind='recovery_password' AND o.state IN ('queued','waiting') AND o.effect_knowledge='none'
   AND e.data->'intent'->>'phase'='rotation'
   AND e.data->'intent'->>'credential_id'=c.id::text
   AND e.data->'intent'->'location'->>'secret_reference'=c.location->>'secret_reference'
   AND e.data->'intent'->>'exposure_generation'=c.exposure_generation::text
   AND e.data->'intent'->>'expected_current'=v.reference->>'version'
   AND (e.data->'intent'->>'due_at')::timestamptz=c.rotation_due_at
   AND NOT EXISTS(SELECT 1 FROM public.otm_operation_step s
    WHERE s.workspace_id=o.workspace_id AND s.operation_id=o.id)
 )
$$;

CREATE OR REPLACE FUNCTION public.otm_credential_guard() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
 DECLARE replacement jsonb; repair uuid;
 BEGIN
  IF TG_OP='UPDATE' AND NEW.principal_binding_id IS DISTINCT FROM OLD.principal_binding_id THEN
   SELECT b.created_operation_id INTO repair FROM public.otm_managed_object_binding b
    WHERE b.workspace_id=NEW.workspace_id AND b.tenancy_id=NEW.tenancy_id AND b.id=NEW.principal_binding_id
     AND b.state='active' AND b.logical_key='identity/user/recovery';
   replacement:=public.otm_recovery_same_password_proof(OLD.workspace_id,OLD.tenancy_id,repair);
   IF replacement IS NOT NULL AND OLD.state='usable' AND OLD.staged_version_id IS NULL
    AND public.otm_repair_preserves_recovery_window(OLD)
    AND NEW.rotation_operation_id=(CASE WHEN OLD.first_disclosure_at IS NULL THEN repair ELSE OLD.rotation_operation_id END)
    AND OLD.location=replacement->'prior'->'location' AND OLD.generation::text=replacement->>'prior_generation'
    AND NEW.location=replacement->'next'->'location'
    AND OLD.location->>'secret_reference'=NEW.location->>'secret_reference'
    AND NEW.principal_binding_id::text=NEW.location->'target'->>'subject_binding_id'
    AND NEW.generation=OLD.generation+1 AND NEW.updated_at=(replacement->>'verified_at')::timestamptz
    AND NEW.updated_at>=OLD.updated_at
    AND (to_jsonb(NEW)-'principal_binding_id'-'location'-'location_hash'-'generation'-'rotation_operation_id'-'current_version_id'-'updated_at')
     =(to_jsonb(OLD)-'principal_binding_id'-'location'-'location_hash'-'generation'-'rotation_operation_id'-'current_version_id'-'updated_at')
    AND EXISTS(SELECT 1 FROM public.otm_credential_version v WHERE v.workspace_id=NEW.workspace_id
      AND v.credential_id=NEW.id AND v.id=NEW.current_version_id AND v.reference=replacement->'next')
    AND EXISTS(SELECT 1 FROM public.otm_credential_version v WHERE v.workspace_id=OLD.workspace_id
      AND v.credential_id=OLD.id AND v.id=OLD.current_version_id AND v.reference=replacement->'prior')
    AND EXISTS(SELECT 1 FROM public.otm_managed_object_binding b WHERE b.workspace_id=NEW.workspace_id
      AND b.tenancy_id=NEW.tenancy_id AND b.id=NEW.principal_binding_id AND b.state='active'
      AND b.logical_key='identity/user/recovery' AND b.created_operation_id=repair)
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
     AND public.otm_repair_preserves_recovery_window(c)
     AND NEW.version_number=c.generation+1 THEN
   replacement:=public.otm_recovery_same_password_proof(c.workspace_id,c.tenancy_id,NEW.created_operation_id);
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

-- Re-disclosure can use the same physical Vault version under the replacement binding.
CREATE OR REPLACE FUNCTION public.otm_recovery_window_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NOT EXISTS(SELECT 1 FROM public.otm_human_access_grant g
  WHERE g.workspace_id=NEW.workspace_id AND g.credential_id=NEW.credential_id
   AND g.id=NEW.window_root_grant_id AND g.window_root_grant_id=g.id
   AND (g.disclosed_version_id=NEW.disclosed_version_id OR EXISTS(
    SELECT 1 FROM public.otm_credential_version original
    JOIN public.otm_credential_version rebound
     ON rebound.workspace_id=original.workspace_id AND rebound.credential_id=original.credential_id
    WHERE original.workspace_id=NEW.workspace_id AND original.credential_id=NEW.credential_id
     AND original.id=g.disclosed_version_id AND rebound.id=NEW.disclosed_version_id
     AND original.reference->>'version'=rebound.reference->>'version'
     AND original.reference->'location'->>'secret_reference'=rebound.reference->'location'->>'secret_reference'
   ))
   AND g.exposure_generation=NEW.exposure_generation
   AND g.first_disclosure_attempt_at=NEW.first_disclosure_attempt_at AND g.due_at=NEW.due_at
   AND g.accepted_operation_id=NEW.accepted_operation_id)
 THEN RAISE EXCEPTION 'RECOVERY_DISCLOSURE_ROOT_INVALID'; END IF;
 RETURN NEW;
END $$;

-- Reserve and release the original rotation against the proved replacement binding.
CREATE OR REPLACE FUNCTION public.otm_oci_credential_reservation(p_workspace text,p_tenancy uuid,p_old uuid,p_new uuid)
 RETURNS boolean LANGUAGE plpgsql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE job public.otm_operation%ROWTYPE; frozen jsonb; valid boolean:=false;
BEGIN
 IF NOT pg_catalog.has_table_privilege(current_user,'public.otm_managed_object_binding','INSERT')
 THEN RAISE EXCEPTION 'OCI_WORKER_REQUIRED'; END IF;
 IF p_new IS NOT NULL AND p_old IS NOT NULL AND p_new<>p_old THEN RETURN false; END IF;
 IF p_old IS NULL AND p_new IS NULL THEN RETURN false; END IF;
 SELECT * INTO job FROM public.otm_operation WHERE workspace_id=p_workspace AND id=coalesce(p_new,p_old);
 SELECT e.data->'intent' INTO frozen FROM public.audit_event e WHERE e.workspace_id=p_workspace
  AND e.operation_id=job.id AND e.id=job.current_intent_event_id AND e.intent_revision=job.current_intent_revision AND e.kind='operation_intent';
 IF frozen IS NULL OR frozen->>'phase' IS DISTINCT FROM 'rotation' OR frozen->>'workspace_id' IS DISTINCT FROM p_workspace
 THEN RETURN false; END IF;
 IF job.kind='signing_key' THEN
  SELECT EXISTS(SELECT 1 FROM public.otm_signing_credential h JOIN public.audit_event g
   ON g.workspace_id=h.workspace_id AND g.operation_id=h.source_operation_id AND g.id=h.source_evidence_event_id
   WHERE h.workspace_id=p_workspace AND h.tenancy_id=p_tenancy AND h.id::text=frozen->>'credential_id'
    AND h.target=frozen->'subject' AND h.connection_id::text=frozen->>'connection_id'
    AND h.source_operation_id::text=frozen->>'source_operation_id' AND h.source_evidence_event_id::text=frozen->>'source_evidence_event_id'
    AND g.kind='onboarding_outcome' AND g.contract_version='oci-management-1' AND g.actor_subject='otm-worker:oci-onboarding'
    AND g.actor_snapshot='{"kind":"worker","subject":"oci-onboarding"}'::jsonb
    AND ((p_new IS NOT NULL AND h.rotation_operation_id=job.id AND h.state IN ('usable','rotating') AND job.state IN ('queued','waiting','running'))
     OR (p_new IS NULL AND job.state='succeeded' AND h.state='usable' AND EXISTS(
      SELECT 1 FROM public.audit_event e WHERE e.workspace_id=p_workspace AND e.operation_id=job.id
       AND e.kind='signing_key_outcome' AND e.contract_version='signer-1' AND e.actor_subject='otm-worker:signing-key'
       AND e.actor_snapshot='{"kind":"worker","subject":"signing-key"}'::jsonb
       AND e.data->>'operation_id'=job.id::text AND e.data->>'credential_id'=h.id::text
       AND e.data->>'tenancy_id'=p_tenancy::text AND e.data->>'state'='verified'
       AND e.data->>'safe_code'='SIGNING_KEY_ROTATED' AND e.data->'current'=h.current_key
       AND e.data->>'phase'='rotation' AND e.data->'checkpoint'->>'phase'='complete'
       AND h.generation=(frozen->>'expected_generation')::integer+1
       AND h.current_key->'version'->>'created_operation_id'=job.id::text
       AND h.rotation_operation_id<>job.id
       AND EXISTS(SELECT 1 FROM public.otm_operation_step s WHERE s.workspace_id=e.workspace_id
        AND s.operation_id=e.operation_id AND s.intent_event_id=job.current_intent_event_id
        AND s.intent_revision=job.current_intent_revision AND s.state='verified'
        AND s.evidence_event_id=e.id AND s.last_outcome=e.data))))) INTO valid;
 ELSIF job.kind='recovery_password' THEN
  SELECT EXISTS(SELECT 1 FROM public.otm_credential h JOIN public.otm_managed_object_binding b
   ON b.workspace_id=h.workspace_id AND b.tenancy_id=h.tenancy_id AND b.id=h.principal_binding_id
   JOIN public.audit_event g ON g.workspace_id=b.workspace_id AND g.operation_id=b.created_operation_id AND g.id=b.source_evidence_event_id
   WHERE h.workspace_id=p_workspace AND h.tenancy_id=p_tenancy AND h.id::text=frozen->>'credential_id'
    AND h.source_operation_id::text=frozen->>'onboarding_operation_id'
    AND h.rotation_operation_id=job.id AND g.kind='onboarding_outcome'
    AND ((g.contract_version='oci-management-1' AND h.location=frozen->'location'
          AND g.actor_subject='otm-worker:oci-onboarding'
          AND g.actor_snapshot='{"kind":"worker","subject":"oci-onboarding"}'::jsonb)
      OR (g.contract_version='oci-recovery-replacement-1' AND b.state='active'
          AND b.logical_key='identity/user/recovery'
          AND g.actor_subject='otm-worker:recovery-replacement'
          AND g.actor_snapshot='{"kind":"worker","subject":"recovery-replacement"}'::jsonb
          AND g.data->'next'->'location'=h.location
          AND g.data->'plan'->>'registration_id'=h.source_operation_id::text
          AND EXISTS(SELECT 1 FROM public.otm_operation repair
            WHERE repair.workspace_id=g.workspace_id AND repair.id=g.operation_id
             AND repair.kind='recovery_network_repair' AND repair.state='succeeded')
          AND (h.location=frozen->'location'
            OR (g.data->'next'->>'version'=frozen->>'expected_current'
             AND g.data->'prior'->>'version'=frozen->>'expected_current'
             AND h.location->>'secret_reference'=frozen->'location'->>'secret_reference'
             AND h.exposure_generation=(frozen->>'exposure_generation')::integer
             AND EXISTS(SELECT 1 FROM public.otm_human_access_grant grant_root
              WHERE grant_root.workspace_id=h.workspace_id AND grant_root.credential_id=h.id
               AND grant_root.id=grant_root.window_root_grant_id AND grant_root.accepted_operation_id=job.id
               AND grant_root.exposure_generation=h.exposure_generation
               AND grant_root.due_at=(frozen->>'due_at')::timestamptz)))))
    AND ((p_new IS NOT NULL AND job.state IN ('queued','waiting','running') AND h.state IN ('usable','rotating'))
     OR (p_new IS NULL AND job.state IN ('succeeded','needs_attention') AND h.state IN ('usable','unknown') AND EXISTS(
      SELECT 1 FROM public.audit_event e WHERE e.workspace_id=p_workspace AND e.operation_id=job.id
       AND e.kind='recovery_password_outcome' AND e.contract_version='recovery-password-1'
       AND e.actor_subject='otm-worker:recovery-password' AND e.actor_snapshot='{"kind":"worker","subject":"recovery-password"}'::jsonb
       AND e.data->>'operation_id'=job.id::text AND e.data->>'credential_id'=h.id::text AND e.data->>'tenancy_id'=p_tenancy::text
       AND e.data->>'origin' IS DISTINCT FROM 'api_safety_hold' AND e.data->>'phase'='rotation'
       AND ((job.state='succeeded' AND h.state='usable' AND e.data->>'state'='verified'
        AND h.generation=(CASE WHEN h.location=frozen->'location' THEN (frozen->>'generation')::integer+1
           ELSE (g.data->>'prior_generation')::integer+2 END) AND h.staged_version_id IS NULL
        AND h.first_disclosure_at IS NULL AND h.rotation_due_at IS NULL AND h.active_window_grant_id IS NULL
        AND EXISTS(SELECT 1 FROM public.otm_credential_version v WHERE v.workspace_id=h.workspace_id
         AND v.credential_id=h.id AND v.id=h.current_version_id AND v.created_operation_id=job.id
         AND v.reference=e.data->'version'))
        OR (job.state='needs_attention' AND h.state='unknown' AND e.data->>'state' IN ('unknown','blocked','superseded')))
       AND EXISTS(SELECT 1 FROM public.otm_operation_step s WHERE s.workspace_id=e.workspace_id
        AND s.operation_id=e.operation_id AND s.intent_event_id=job.current_intent_event_id
        AND s.intent_revision=job.current_intent_revision AND s.evidence_event_id=e.id AND s.last_outcome=e.data))))) INTO valid;
 END IF;
 RETURN valid;
END $$;
