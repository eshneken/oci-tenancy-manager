-- Support the cutover as individually fenced steps of one reserved recovery repair.
ALTER TABLE public.otm_operation_step DROP CONSTRAINT ck_inspection_step_kind;
ALTER TABLE public.otm_operation_step ADD CONSTRAINT ck_inspection_step_kind CHECK ((step_key='inspect_target' AND command_kind='inspect_tenancy') OR (command_kind='organization_action' AND (step_key='apply_lifecycle' OR step_key ~ '^(remove_member_groups|delete_member_user):[0-9a-f-]{36}$')) OR (command_kind='oci_onboarding' AND (step_key ~ '^oci:recovery_replace:(stage|retire|create|grant_group|grant_role|install|authenticate|promote|console_(group|group_ownership|perimeter|subject|network|allow_conditions|deny_conditions|allow|deny|policy))$' OR step_key IN ('oci:create_child','oci:terminate_tenancy','oci:prepare_bootstrap','oci:prepare_automation','oci:prepare_recovery','oci:observe_child','oci:verify_handoff') OR step_key ~ '^oci:(user:(automation|recovery|owner)|access:(automation|recovery|owner):(group|role|key)|baseline:[a-f0-9]{64}|verify_recovery|set_recovery_password|retire:(bootstrap_key|bootstrap_user|activation_user|bootstrap_secret)|console:(group|group_ownership|perimeter|subject|network|allow_conditions|deny_conditions|allow|deny|policy))$')) OR (command_kind='onboarding' AND step_key IN ('handoff','inspect_bootstrap','establish_automation','verify_automation','configure_required','verify_required','retire_temporary','configure_baseline','verify_configured_access','capture_required_users','prepare_automation_signer','prepare_recovery_password')) OR (command_kind='configuration_update' AND step_key ~ '^configuration:[0-9a-f-]{36}$') OR (command_kind='configuration_check' AND step_key ~ '^configuration_check:[0-9a-f-]{36}$') OR (command_kind='cost_collection' AND step_key ~ '^cost:[0-9a-f-]{36}$') OR (command_kind='required_user_check' AND step_key ~ '^required_users:[0-9a-f-]{36}$') OR (command_kind='recovery_network_repair' AND step_key ~ '^recovery_network:[0-9a-f-]{36}$') OR (command_kind='recovery_password' AND step_key ~ '^recovery_password:[0-9a-f-]{36}$') OR (command_kind='signing_key' AND step_key ~ '^signing_key:[0-9a-f-]{36}$'));

-- Only the worker can publish a replacement that has independently confirmed Vault CURRENT.
CREATE FUNCTION public.otm_recovery_replacement_proof(w text, t uuid, job_id uuid)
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
  AND s.step_key='oci:recovery_replace:promote' AND s.command_kind='oci_onboarding'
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
  AND e.data->'result'->'current'=a.data->'receipt'
  AND a.data->>'attempt_id'=s.current_attempt_id::text
  AND NOT EXISTS (
   SELECT 1 FROM (VALUES
    ('stage','current'),('create','subject'),('grant_group','group'),('grant_role','role'),
    ('install','installation'),('authenticate','authentication'),('console_policy','console')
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


CREATE OR REPLACE FUNCTION public.otm_oci_recovery_network_transition(old_row public.otm_tenancy, new_row public.otm_tenancy)
 RETURNS boolean LANGUAGE plpgsql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE job public.otm_operation%ROWTYPE; frozen jsonb;
BEGIN
 IF old_row.provider_mode<>'oci' OR new_row.provider_mode<>'oci'
  OR old_row.status<>'active' OR new_row.status<>'active'
  OR (to_jsonb(old_row)-'operation_id') IS DISTINCT FROM (to_jsonb(new_row)-'operation_id')
  OR (old_row.operation_id IS NULL)=(new_row.operation_id IS NULL)
 THEN RETURN false; END IF;

 SELECT o.* INTO job FROM public.otm_operation o
 WHERE o.workspace_id=old_row.workspace_id
  AND o.id=coalesce(new_row.operation_id,old_row.operation_id)
  AND o.kind='recovery_network_repair';
 IF NOT FOUND THEN RETURN false; END IF;

 SELECT a.data->'intent' INTO frozen FROM public.audit_event a
 WHERE a.workspace_id=job.workspace_id AND a.operation_id=job.id
  AND a.id=job.current_intent_event_id AND a.intent_revision=job.current_intent_revision
  AND a.kind='operation_intent' AND a.actor_subject=job.initiating_actor_subject
  AND a.contract_version='recovery-network-repair-1';
 IF frozen IS NULL OR frozen->>'kind' IS DISTINCT FROM 'recovery_network_repair'
  OR frozen->>'workspace_id' IS DISTINCT FROM old_row.workspace_id
  OR frozen->'snapshot'->>'provider_mode' IS DISTINCT FROM 'oci'
  OR frozen->'snapshot'->>'tenancy_id' IS DISTINCT FROM old_row.id::text
  OR frozen->'snapshot'->>'tenancy_revision' IS DISTINCT FROM old_row.revision::text
  OR frozen->'target'->>'tenancy_ocid' IS DISTINCT FROM old_row.tenancy_ocid
 THEN RETURN false; END IF;

 IF old_row.operation_id IS NULL THEN
  RETURN job.state='queued' AND job.effect_knowledge='none' AND EXISTS(
   SELECT 1 FROM public.otm_user_presence_check q
   JOIN public.audit_event e ON e.workspace_id=q.workspace_id AND e.operation_id=q.operation_id
    AND e.id=q.evidence_event_id AND e.kind='required_user_check_outcome'
   JOIN public.otm_user_presence_connection c ON c.workspace_id=q.workspace_id AND c.tenancy_id=q.tenancy_id
    AND c.id::text=q.context->>'connection_id' AND c.provider_mode='oci' AND c.state='active'
   WHERE q.workspace_id=old_row.workspace_id AND q.tenancy_id=old_row.id
    AND q.operation_id::text=frozen->>'source_check_id' AND q.context=frozen->'snapshot'
    AND q.state IN ('complete','unavailable') AND q.checked_at<=job.accepted_at
    AND q.checked_at+interval '24 hours'>job.accepted_at
    AND c.id::text=frozen->'snapshot'->>'connection_id'
    AND c.revision::text=frozen->'snapshot'->>'connection_revision'
    AND (
     (coalesce(frozen->>'full_replacement','false')='false'
      AND e.data->'recovery_console'->'result'->>'state'='drift'
      AND e.data->'recovery_console'->'result'->>'mfa_exemption'='verified'
      AND e.data->'recovery_console'->'result'->>'network_boundary'='drift'
      AND e.data->'recovery_console'->'result'->>'observed_fingerprint'=frozen->>'observed_fingerprint')
     OR (frozen->>'full_replacement'='true' AND (
       (frozen->>'replacement_condition'='user_absent' AND e.data->'results'->1->>'state'='missing'
        AND e.data->'results'->1->>'authorized'='true' AND e.data->'results'->1->>'complete'='true')
       OR (frozen->>'replacement_condition'='console' AND e.data->'recovery_console'->'result'->>'state'='drift')
       OR (frozen->>'replacement_condition'='grants' AND
        'missing' IN (e.data->'recovery_administrator_access'->'result'->>'group',
                      e.data->'recovery_administrator_access'->'result'->>'domain_role'))
     ))
    )
    AND NOT EXISTS(SELECT 1 FROM public.otm_user_presence_check newer
     WHERE newer.workspace_id=q.workspace_id AND newer.tenancy_id=q.tenancy_id
      AND newer.acquisition_sequence>q.acquisition_sequence)
  );
 END IF;
 IF frozen->>'full_replacement'='true' AND job.state='succeeded' THEN
  RETURN public.otm_recovery_replacement_proof(old_row.workspace_id,old_row.id,job.id) IS NOT NULL;
 END IF;
 RETURN pg_catalog.has_table_privilege(current_user,'public.otm_managed_object_binding','INSERT')
  AND EXISTS(
   SELECT 1 FROM public.audit_event e WHERE e.workspace_id=job.workspace_id AND e.operation_id=job.id
    AND e.kind='recovery_network_outcome' AND e.contract_version='recovery-network-repair-1'
    AND e.actor_subject='otm-worker:recovery-network'
    AND e.actor_snapshot='{"kind":"worker","subject":"recovery-network"}'::jsonb
    AND e.data->>'tenancy_id'=old_row.id::text AND e.data->>'operation_id'=job.id::text
    AND e.data->'snapshot'=frozen->'snapshot'
    AND ((job.state='succeeded' AND job.effect_knowledge='known'
      AND e.data->>'state'='verified' AND e.data->>'effect'='known')
     OR (job.state='failed' AND job.effect_knowledge='none'
      AND e.data->>'state'='blocked' AND e.data->>'effect'='none')
     OR (job.state='failed' AND job.effect_knowledge='known'
      AND e.data->>'state'='superseded' AND e.data->>'effect'='known'))
  );
END $$;

CREATE OR REPLACE FUNCTION public.otm_managed_binding_guard() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE facts jsonb; subject jsonb; domain public.otm_managed_object_binding%ROWTYPE;
BEGIN
 DECLARE replacement jsonb; planned jsonb;
 BEGIN
  IF TG_OP='UPDATE' THEN
   replacement:=public.otm_recovery_replacement_proof(OLD.workspace_id,OLD.tenancy_id,NEW.retired_operation_id);
   IF replacement IS NOT NULL AND OLD.logical_key='identity/user/recovery'
    AND OLD.id::text=replacement->'prior'->'location'->'target'->>'subject_binding_id'
    AND OLD.state='active' AND NEW.state='retired'
    AND NEW.updated_at=(replacement->>'verified_at')::timestamptz AND NEW.updated_at>=OLD.updated_at
    AND (to_jsonb(NEW)-'state'-'retired_operation_id'-'updated_at')
     =(to_jsonb(OLD)-'state'-'retired_operation_id'-'updated_at')
   THEN RETURN NEW; END IF;
  ELSE
   replacement:=public.otm_recovery_replacement_proof(NEW.workspace_id,NEW.tenancy_id,NEW.created_operation_id);
   planned:=replacement->'next'->'location'->'target';
   IF planned IS NOT NULL AND NEW.logical_key='identity/user/recovery'
    AND NEW.kind='managed_user' AND NEW.ownership_mode='managed' AND NEW.state='active'
    AND NEW.retired_operation_id IS NULL AND NEW.updated_at=NEW.created_at
    AND NEW.created_at=(replacement->>'verified_at')::timestamptz
    AND NEW.id::text=planned->>'subject_binding_id' AND NEW.generation::text=planned->>'binding_generation'
    AND NEW.provider_ocid=planned->>'provider_ocid' AND NEW.scim_resource_id=planned->>'scim_resource_id'
    AND NEW.user_name=planned->>'user_name' AND NEW.identity_domain_binding_id::text=planned->>'identity_domain_binding_id'
    AND EXISTS (SELECT 1 FROM public.audit_event e WHERE e.workspace_id=NEW.workspace_id
      AND e.id=NEW.source_evidence_event_id AND e.operation_id=NEW.created_operation_id AND e.data=replacement)
    AND EXISTS (SELECT 1 FROM public.otm_managed_object_binding prior WHERE prior.workspace_id=NEW.workspace_id
      AND prior.tenancy_id=NEW.tenancy_id AND prior.id::text=replacement->'prior'->'location'->'target'->>'subject_binding_id'
      AND prior.logical_key=NEW.logical_key AND prior.state='retired' AND prior.retired_operation_id=NEW.created_operation_id
      AND prior.identity_domain_binding_id=NEW.identity_domain_binding_id AND prior.generation+1=NEW.generation)
   THEN RETURN NEW; END IF;
  END IF;
 END;
 DECLARE g jsonb; wanted jsonb; d public.otm_managed_object_binding%ROWTYPE;
 BEGIN
  IF TG_OP='INSERT' AND EXISTS(SELECT 1 FROM public.otm_tenancy t
   WHERE t.workspace_id=NEW.workspace_id AND t.id=NEW.tenancy_id AND t.provider_mode='oci') THEN
   g:=public.otm_oci_management_source(NEW.workspace_id,NEW.tenancy_id,NEW.created_operation_id,NEW.source_evidence_event_id);
   IF NEW.state<>'active' OR NEW.generation<>1 OR NEW.retired_operation_id IS NOT NULL OR NEW.created_at<>NEW.updated_at
   THEN RAISE EXCEPTION 'MANAGED_BINDING_INITIAL_REQUIRED'; END IF;
   IF NEW.kind='identity_domain' THEN
    IF NEW.provider_ocid IS DISTINCT FROM g->'required_users'->>'domain_ocid'
    THEN RAISE EXCEPTION 'MANAGED_BINDING_SOURCE_UNVERIFIED'; END IF;
   ELSE
    wanted:=g->'required_users'->split_part(NEW.logical_key,'/',3);
    SELECT * INTO d FROM public.otm_managed_object_binding WHERE workspace_id=NEW.workspace_id
     AND tenancy_id=NEW.tenancy_id AND id=NEW.identity_domain_binding_id;
    IF wanted IS NULL OR d.kind IS DISTINCT FROM 'identity_domain' OR d.state IS DISTINCT FROM 'active'
     OR d.created_operation_id IS DISTINCT FROM NEW.created_operation_id
     OR d.source_evidence_event_id IS DISTINCT FROM NEW.source_evidence_event_id OR d.created_at IS DISTINCT FROM NEW.created_at
     OR d.provider_ocid IS DISTINCT FROM wanted->>'domain_ocid'
     OR NEW.provider_ocid IS DISTINCT FROM wanted->>'provider_ocid'
     OR NEW.scim_resource_id IS DISTINCT FROM wanted->>'scim_resource_id'
     OR NEW.user_name IS DISTINCT FROM wanted->>'user_name'
    THEN RAISE EXCEPTION 'MANAGED_BINDING_SOURCE_UNVERIFIED'; END IF;
   END IF;
   RETURN NEW;
  END IF;
 END;
 IF TG_OP='UPDATE' THEN
  IF (to_jsonb(NEW)-'state'-'retired_operation_id'-'updated_at') IS DISTINCT FROM
     (to_jsonb(OLD)-'state'-'retired_operation_id'-'updated_at')
    OR OLD.state<>'active' OR NEW.state<>'retired'
    OR NEW.retired_operation_id IS NULL OR NEW.updated_at<OLD.updated_at
  THEN RAISE EXCEPTION 'MANAGED_BINDING_IMMUTABLE'; END IF;
  IF NOT EXISTS(SELECT 1 FROM public.otm_tenancy t
    JOIN public.otm_operation o ON o.workspace_id=t.workspace_id AND o.id=t.operation_id
    JOIN public.audit_event e ON e.workspace_id=o.workspace_id AND e.id=o.current_intent_event_id
     AND e.operation_id=o.id AND e.kind='operation_intent'
    WHERE t.workspace_id=NEW.workspace_id AND t.id=NEW.tenancy_id
     AND o.id=NEW.retired_operation_id AND o.kind='organization_action'
     AND ((t.provider_mode='simulated' AND o.state='queued')
       OR (t.provider_mode='oci' AND
           public.otm_termination_verified(t.workspace_id,t.id,o.id)=NEW.updated_at))
     AND EXISTS(SELECT 1 FROM jsonb_array_elements(e.data->'intent'->'associations') a
       WHERE a->>'tenancy_id'=NEW.tenancy_id::text AND a->>'action'='delete'))
  THEN RAISE EXCEPTION 'MANAGED_BINDING_RETIREMENT_UNVERIFIED'; END IF;
  RETURN NEW;
 END IF;
 IF NEW.state<>'active' OR NEW.generation<>1 OR NEW.retired_operation_id IS NOT NULL
    OR NEW.updated_at<>NEW.created_at
 THEN RAISE EXCEPTION 'MANAGED_BINDING_INITIAL_REQUIRED'; END IF;
 SELECT e.data->'required_users' INTO facts FROM public.audit_event e
 JOIN public.otm_operation_step s ON s.workspace_id=e.workspace_id AND s.operation_id=e.operation_id
  AND s.evidence_event_id=e.id AND s.step_key='capture_required_users' AND s.state='verified'
 JOIN public.otm_operation o ON o.workspace_id=s.workspace_id AND o.id=s.operation_id
  AND o.current_intent_revision=s.intent_revision
 JOIN public.otm_tenancy t ON t.workspace_id=NEW.workspace_id AND t.id=NEW.tenancy_id
 WHERE e.workspace_id=NEW.workspace_id AND e.id=NEW.source_evidence_event_id
  AND e.operation_id=NEW.created_operation_id AND e.kind='onboarding_outcome'
  AND (SELECT count(*) FROM public.otm_operation_step p
    WHERE p.workspace_id=s.workspace_id AND p.operation_id=s.operation_id
     AND p.intent_revision=s.intent_revision AND p.state='verified'
     AND p.step_key IN ('establish_automation','verify_automation','configure_required',
       'verify_required','configure_baseline','verify_configured_access'))=6
  AND e.at=NEW.created_at
  AND e.data->>'step'='capture_required_users' AND e.data->>'outcome'='verified'
  AND t.status='pending' AND t.operation_id=NEW.created_operation_id
  AND e.data->'required_users'->>'workspace_id'=NEW.workspace_id
  AND e.data->'required_users'->>'tenancy_ocid'=t.tenancy_ocid
  AND e.data->'required_users'->>'parent_tenancy_ocid'=t.parent_tenancy_ocid
  AND e.data->'required_users'->>'organization_id'=t.organization_id;
 IF facts IS NULL THEN RAISE EXCEPTION 'MANAGED_BINDING_SOURCE_UNVERIFIED'; END IF;
 IF NEW.kind='identity_domain' THEN
  IF NEW.provider_ocid IS DISTINCT FROM facts->>'domain_ocid'
  THEN RAISE EXCEPTION 'MANAGED_BINDING_SOURCE_UNVERIFIED'; END IF;
 ELSE
  SELECT * INTO domain FROM public.otm_managed_object_binding
   WHERE workspace_id=NEW.workspace_id AND tenancy_id=NEW.tenancy_id
    AND id=NEW.identity_domain_binding_id;
  subject := facts->split_part(NEW.logical_key,'/',3);
  IF domain.kind IS DISTINCT FROM 'identity_domain' OR domain.state IS DISTINCT FROM 'active'
    OR domain.source_evidence_event_id IS DISTINCT FROM NEW.source_evidence_event_id
    OR domain.provider_ocid IS DISTINCT FROM subject->>'domain_ocid'
    OR NEW.provider_ocid IS DISTINCT FROM subject->>'provider_ocid'
    OR NEW.scim_resource_id IS DISTINCT FROM subject->>'scim_resource_id'
    OR NEW.user_name IS DISTINCT FROM subject->>'user_name'
  THEN RAISE EXCEPTION 'MANAGED_BINDING_SOURCE_UNVERIFIED'; END IF;
 END IF;
 RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION public.otm_credential_guard() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
 DECLARE replacement jsonb;
 BEGIN
  IF TG_OP='UPDATE' AND NEW.principal_binding_id IS DISTINCT FROM OLD.principal_binding_id THEN
   replacement:=public.otm_recovery_replacement_proof(OLD.workspace_id,OLD.tenancy_id,NEW.rotation_operation_id);
   IF replacement IS NOT NULL AND OLD.state='usable' AND OLD.first_disclosure_at IS NULL
    AND OLD.staged_version_id IS NULL AND OLD.active_window_grant_id IS NULL AND OLD.rotation_due_at IS NULL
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
  IF c.state='usable' AND c.first_disclosure_at IS NULL AND c.staged_version_id IS NULL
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
