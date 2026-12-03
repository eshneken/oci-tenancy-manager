-- Qualify real OCI enrollment and activation without weakening legacy simulation or updates.
-- These helpers are invoker functions: no SECURITY DEFINER, trigger disabling or raw credential material.
-- Read only the current intent's exact verified worker event and matching step.
CREATE FUNCTION public.otm_oci_verified_setup(p_workspace text,p_operation uuid,p_key text)
 RETURNS jsonb LANGUAGE plpgsql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE result jsonb;
BEGIN
 SELECT e.data INTO result FROM public.otm_operation o
 JOIN public.otm_operation_step s ON s.workspace_id=o.workspace_id AND s.operation_id=o.id
  AND s.intent_revision=o.current_intent_revision AND s.intent_event_id=o.current_intent_event_id
 JOIN public.audit_event e ON e.workspace_id=s.workspace_id AND e.operation_id=s.operation_id
  AND e.id=s.evidence_event_id AND e.kind='onboarding_outcome' AND e.contract_version='oci-setup-1'
 WHERE o.workspace_id=p_workspace AND o.id=p_operation AND s.step_key=p_key
  AND s.command_kind='oci_onboarding' AND s.contract_version='oci-setup-1'
  AND s.state='verified' AND s.effect_knowledge='known' AND e.data=s.last_outcome
  AND e.data->'plan'=s.inputs AND e.data->'plan'->>'step_key'=p_key
  AND e.data->>'operation_id'=o.id::text AND e.data->>'attempt_id'=s.current_attempt_id::text
  AND e.data->>'safe_code'='OCI_SETUP_VERIFIED'
  AND e.actor_subject='otm-worker:oci-onboarding'
  AND e.actor_snapshot='{"kind":"worker","subject":"oci-onboarding"}'::jsonb;
 IF result IS NULL THEN RAISE EXCEPTION 'OCI_SETUP_SOURCE_UNVERIFIED'; END IF;
 RETURN result;
END $$;

-- One exact protected genesis authorizes only this reserved child's initial management rows.
CREATE FUNCTION public.otm_oci_management_source(p_workspace text,p_tenancy uuid,p_operation uuid,p_event uuid)
 RETURNS jsonb LANGUAGE plpgsql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE g jsonb; frozen jsonb; scope jsonb; proof jsonb; prepared jsonb; item record; key text;
BEGIN
 IF NOT pg_catalog.has_table_privilege(current_user,'public.otm_managed_object_binding','INSERT')
 THEN RAISE EXCEPTION 'OCI_WORKER_REQUIRED'; END IF;
 SELECT e.data,i.data->'intent' INTO g,frozen FROM public.audit_event e
 JOIN public.otm_operation o ON o.workspace_id=e.workspace_id AND o.id=e.operation_id
 JOIN public.audit_event i ON i.workspace_id=o.workspace_id AND i.operation_id=o.id
  AND i.id=o.current_intent_event_id AND i.intent_revision=o.current_intent_revision AND i.kind='operation_intent'
 JOIN public.otm_tenancy t ON t.workspace_id=o.workspace_id AND t.id=p_tenancy
 JOIN public.org_person p ON p.workspace_id=o.workspace_id
  AND p.id::text=i.data->'intent'->'target'->>'person_id' AND p.pending_operation_id=o.id
 WHERE e.workspace_id=p_workspace AND e.operation_id=p_operation AND e.id=p_event
  AND e.kind='onboarding_outcome' AND e.contract_version='oci-management-1'
  AND e.actor_subject='otm-worker:oci-onboarding'
  AND e.actor_snapshot='{"kind":"worker","subject":"oci-onboarding"}'::jsonb
  AND e.data->>'safe_code'='OCI_MANAGEMENT_REGISTERED'
  AND e.data->>'operation_id'=o.id::text AND e.data->>'intent_event_id'=i.id::text
  AND e.data->>'tenancy_id'=t.id::text
  AND o.kind='organization_action' AND o.state='queued' AND o.wait_reason='oci_finalize'
  AND i.data->'intent'->>'onboarding_version'='5' AND i.data->'intent'->>'action'='create_tenancy'
  AND t.provider_mode='oci' AND t.status='pending' AND t.operation_id=o.id
  AND i.data->'intent'->>'pending_tenancy_id'=t.id::text
  AND t.parent_tenancy_ocid=i.data->'intent'->>'parent_tenancy_ocid'
  AND t.organization_id=i.data->'intent'->>'organization_id'
  AND t.baseline_version_id::text=i.data->'intent'->'baseline'->>'id'
  AND e.data->'required_users'->>'workspace_id'=t.workspace_id
  AND e.data->'required_users'->>'tenancy_ocid'=t.tenancy_ocid
  AND e.data->'required_users'->>'parent_tenancy_ocid'=t.parent_tenancy_ocid
  AND e.data->'required_users'->>'organization_id'=t.organization_id;
 IF g IS NULL OR jsonb_typeof(g->'source_event_ids') IS DISTINCT FROM 'array'
 THEN RAISE EXCEPTION 'OCI_MANAGEMENT_SOURCE_UNVERIFIED'; END IF;
 scope:=g->'signer'->'subject'->'scope';
 IF scope->>'tenancy_ocid' IS DISTINCT FROM g->'required_users'->>'tenancy_ocid'
  OR scope->>'parent_tenancy_ocid' IS DISTINCT FROM g->'required_users'->>'parent_tenancy_ocid'
  OR scope->>'domain_ocid' IS DISTINCT FROM g->'required_users'->>'domain_ocid'
  OR (SELECT count(*) FROM jsonb_array_elements_text(g->'source_event_ids'))<12
  OR (SELECT count(*) FROM jsonb_array_elements_text(g->'source_event_ids'))<>
     (SELECT count(DISTINCT value) FROM jsonb_array_elements_text(g->'source_event_ids'))
 THEN RAISE EXCEPTION 'OCI_MANAGEMENT_SOURCE_UNVERIFIED'; END IF;
 FOR item IN SELECT value FROM jsonb_array_elements_text(g->'source_event_ids') LOOP
  SELECT e.data INTO proof FROM public.audit_event e JOIN public.otm_operation_step s
   ON s.workspace_id=e.workspace_id AND s.operation_id=e.operation_id AND s.evidence_event_id=e.id
   JOIN public.otm_operation o ON o.workspace_id=s.workspace_id AND o.id=s.operation_id
    AND o.current_intent_event_id=s.intent_event_id AND o.current_intent_revision=s.intent_revision
   WHERE e.workspace_id=p_workspace AND e.operation_id=p_operation AND e.id::text=item.value
    AND s.state='verified' AND s.effect_knowledge='known' AND s.command_kind='oci_onboarding'
    AND e.contract_version='oci-setup-1' AND e.kind='onboarding_outcome' AND e.data=s.last_outcome
    AND e.data->'plan'=s.inputs AND e.data->>'safe_code'='OCI_SETUP_VERIFIED'
    AND e.data->'plan'->'scope'=scope AND e.data->>'operation_id'=p_operation::text
    AND e.actor_subject='otm-worker:oci-onboarding'
    AND e.actor_snapshot='{"kind":"worker","subject":"oci-onboarding"}'::jsonb;
  IF proof IS NULL THEN RAISE EXCEPTION 'OCI_MANAGEMENT_SOURCE_UNVERIFIED'; END IF;
 END LOOP;
 FOREACH key IN ARRAY ARRAY['oci:user:automation','oci:user:recovery','oci:user:owner',
  'oci:access:automation:group','oci:access:automation:role','oci:access:recovery:group',
  'oci:access:recovery:role','oci:access:owner:group','oci:access:owner:role',
  'oci:access:automation:key','oci:set_recovery_password','oci:console:policy'] LOOP
  PERFORM public.otm_oci_verified_setup(p_workspace,p_operation,key);
  IF NOT EXISTS(SELECT 1 FROM public.otm_operation_step s WHERE s.workspace_id=p_workspace
   AND s.operation_id=p_operation AND s.step_key=key
   AND g->'source_event_ids' ? s.evidence_event_id::text)
  THEN RAISE EXCEPTION 'OCI_MANAGEMENT_SOURCE_UNVERIFIED'; END IF;
 END LOOP;
 IF EXISTS(SELECT 1 FROM public.otm_operation_step s WHERE s.workspace_id=p_workspace
  AND s.operation_id=p_operation AND s.step_key LIKE 'oci:baseline:%'
  AND (NOT (g->'source_event_ids' ? s.evidence_event_id::text)
   OR s.inputs->>'baseline_id' IS DISTINCT FROM frozen->'baseline'->>'id'))
 THEN RAISE EXCEPTION 'OCI_MANAGEMENT_SOURCE_UNVERIFIED'; END IF;
 -- Every fixed and tag-derived baseline object must have a verified source, including empty tag lists.
 IF (SELECT array_agg(value ORDER BY value) FROM (
      SELECT unnest(ARRAY['policy','quota','budget','namespace']) AS value
      UNION ALL SELECT prefix||(tag->>'key') FROM jsonb_array_elements(frozen->'baseline'->'content'->'tag_defaults') tag
       CROSS JOIN unnest(ARRAY['tag:','default:']) prefix
     ) expected) IS DISTINCT FROM
    (SELECT array_agg(s.inputs->'inputs'->>'logical_key' ORDER BY s.inputs->'inputs'->>'logical_key')
     FROM public.otm_operation_step s WHERE s.workspace_id=p_workspace AND s.operation_id=p_operation
      AND s.step_key LIKE 'oci:baseline:%' AND s.state='verified' AND s.effect_knowledge='known'
      AND s.intent_event_id=(g->>'intent_event_id')::uuid AND g->'source_event_ids' ? s.evidence_event_id::text)
 THEN RAISE EXCEPTION 'OCI_MANAGEMENT_BASELINE_INCOMPLETE'; END IF;
 proof:=public.otm_oci_verified_setup(p_workspace,p_operation,'oci:user:automation');
 IF g->'signer'->'subject' IS DISTINCT FROM proof->'receipt'
  OR g->'signer'->'request' IS DISTINCT FROM proof->'plan'->'inputs'->'request'
 THEN RAISE EXCEPTION 'OCI_MANAGEMENT_SOURCE_UNVERIFIED'; END IF;
 FOREACH key IN ARRAY ARRAY['group','role','key'] LOOP
  proof:=public.otm_oci_verified_setup(p_workspace,p_operation,'oci:access:automation:'||key);
  IF g->'signer'->key IS DISTINCT FROM proof->'receipt'
  THEN RAISE EXCEPTION 'OCI_MANAGEMENT_SOURCE_UNVERIFIED'; END IF;
 END LOOP;
 proof:=public.otm_oci_verified_setup(p_workspace,p_operation,'oci:set_recovery_password');
 IF g->'recovery' IS DISTINCT FROM proof->'receipt'
  OR g->'recovery_input' IS DISTINCT FROM proof->'plan'->'inputs'->'user'
  OR g->'recovery'->'subject' IS DISTINCT FROM
    public.otm_oci_verified_setup(p_workspace,p_operation,'oci:user:recovery')->'receipt'
 THEN RAISE EXCEPTION 'OCI_MANAGEMENT_SOURCE_UNVERIFIED'; END IF;
 SELECT e.data INTO prepared FROM public.otm_operation_step s JOIN public.audit_event e
  ON e.workspace_id=s.workspace_id AND e.operation_id=s.operation_id AND e.id=s.evidence_event_id
  JOIN public.otm_operation o ON o.workspace_id=s.workspace_id AND o.id=s.operation_id
   AND o.current_intent_event_id=s.intent_event_id AND o.current_intent_revision=s.intent_revision
  WHERE s.workspace_id=p_workspace AND s.operation_id=p_operation AND s.step_key='oci:prepare_automation'
   AND s.state='verified' AND s.effect_knowledge='known' AND e.data=s.last_outcome
   AND e.kind='onboarding_outcome' AND e.contract_version='oci-bootstrap-1'
   AND e.data->>'safe_code'='OCI_BOOTSTRAP_VERIFIED' AND e.actor_subject='otm-worker:oci-onboarding'
   AND e.actor_snapshot='{"kind":"worker","subject":"oci-onboarding"}'::jsonb;
 IF prepared IS NULL OR prepared->'reference' IS DISTINCT FROM g->'signer'->'credential'
  OR prepared->'preparation'->>'material_created_at' IS DISTINCT FROM g->'signer'->>'material_created_at'
  OR prepared->'preparation'->>'material_digest' IS DISTINCT FROM g->'signer'->>'material_digest'
 THEN RAISE EXCEPTION 'OCI_MANAGEMENT_SOURCE_UNVERIFIED'; END IF;
 FOREACH key IN ARRAY ARRAY['automation','recovery'] LOOP
  proof:=public.otm_oci_verified_setup(p_workspace,p_operation,'oci:user:'||key);
  IF g->'required_users'->key IS DISTINCT FROM jsonb_build_object(
   'domain_ocid',scope->>'domain_ocid','scim_resource_id',proof->'receipt'->>'scim_id',
   'provider_ocid',proof->'receipt'->>'user_ocid','user_name',proof->'receipt'->>'user_name')
  THEN RAISE EXCEPTION 'OCI_MANAGEMENT_SOURCE_UNVERIFIED'; END IF;
 END LOOP;
 IF NOT EXISTS(SELECT 1 FROM public.otm_operation_step s JOIN public.audit_event e
  ON e.workspace_id=s.workspace_id AND e.operation_id=s.operation_id AND e.id=s.evidence_event_id
  WHERE s.workspace_id=p_workspace AND s.operation_id=p_operation AND s.step_key='oci:create_child'
   AND s.state='verified' AND s.effect_knowledge='known' AND e.data=s.last_outcome
   AND e.contract_version='oci-creation-1' AND e.kind='onboarding_outcome'
   AND e.actor_subject='otm-worker:oci-onboarding'
   AND e.actor_snapshot='{"kind":"worker","subject":"oci-onboarding"}'::jsonb
   AND e.data->>'safe_code'='OCI_CREATE_VERIFIED' AND e.data->'child'=g->'signer'->'child')
 THEN RAISE EXCEPTION 'OCI_MANAGEMENT_SOURCE_UNVERIFIED'; END IF;
 RETURN g;
END $$;

-- Build the same complete immutable subject from already-qualified bindings, never input names.
CREATE FUNCTION public.otm_oci_bound_target(p_workspace text,p_tenancy uuid,p_binding uuid)
 RETURNS jsonb LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT jsonb_build_object('workspace_id',b.workspace_id,'tenancy_id',b.tenancy_id::text,
 'purpose',split_part(b.logical_key,'/',3),'subject_binding_id',b.id::text,
 'binding_generation',b.generation,'identity_domain_binding_id',d.id::text,
 'domain_ocid',d.provider_ocid,'scim_resource_id',b.scim_resource_id,'provider_ocid',b.provider_ocid,
 'user_name',b.user_name,'organization_id',t.organization_id,
 'parent_tenancy_ocid',t.parent_tenancy_ocid,'tenancy_ocid',t.tenancy_ocid)
 FROM public.otm_managed_object_binding b JOIN public.otm_managed_object_binding d
  ON d.workspace_id=b.workspace_id AND d.tenancy_id=b.tenancy_id AND d.id=b.identity_domain_binding_id
 JOIN public.otm_tenancy t ON t.workspace_id=b.workspace_id AND t.id=b.tenancy_id
 WHERE b.workspace_id=p_workspace AND b.tenancy_id=p_tenancy AND b.id=p_binding
  AND b.kind='managed_user' AND b.state='active' AND d.kind='identity_domain' AND d.state='active';
$$;


-- Extend otm_managed_binding_guard with a qualified OCI branch; retain the original guard below.
CREATE OR REPLACE FUNCTION public.otm_managed_binding_guard() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE facts jsonb; subject jsonb; domain public.otm_managed_object_binding%ROWTYPE;
BEGIN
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
     AND o.id=NEW.retired_operation_id AND o.kind='organization_action' AND o.state='queued'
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


-- Extend otm_presence_connection_guard with a qualified OCI branch; retain the original guard below.
CREATE OR REPLACE FUNCTION public.otm_presence_connection_guard() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE signer public.otm_managed_object_binding%ROWTYPE;
        domain public.otm_managed_object_binding%ROWTYPE;
BEGIN
 DECLARE g jsonb; a public.otm_managed_object_binding%ROWTYPE; d public.otm_managed_object_binding%ROWTYPE;
 BEGIN
  IF TG_OP='INSERT' AND NEW.provider_mode='oci' THEN
   g:=public.otm_oci_management_source(NEW.workspace_id,NEW.tenancy_id,NEW.created_operation_id,NEW.source_evidence_event_id);
   SELECT * INTO a FROM public.otm_managed_object_binding WHERE workspace_id=NEW.workspace_id AND tenancy_id=NEW.tenancy_id AND id=NEW.automation_binding_id;
   SELECT * INTO d FROM public.otm_managed_object_binding WHERE workspace_id=NEW.workspace_id AND tenancy_id=NEW.tenancy_id AND id=NEW.domain_binding_id;
   IF NEW.id::text IS DISTINCT FROM g->>'connection_id' OR NEW.state<>'active' OR NEW.retired_operation_id IS NOT NULL OR NEW.created_at<>NEW.updated_at
    OR a.logical_key IS DISTINCT FROM 'identity/user/automation' OR a.state IS DISTINCT FROM 'active'
    OR d.logical_key IS DISTINCT FROM 'identity/domain' OR d.state IS DISTINCT FROM 'active'
    OR a.identity_domain_binding_id IS DISTINCT FROM d.id
    OR a.created_operation_id IS DISTINCT FROM NEW.created_operation_id OR d.created_operation_id IS DISTINCT FROM NEW.created_operation_id
    OR a.source_evidence_event_id IS DISTINCT FROM NEW.source_evidence_event_id OR d.source_evidence_event_id IS DISTINCT FROM NEW.source_evidence_event_id
    OR a.created_at IS DISTINCT FROM NEW.created_at OR d.created_at IS DISTINCT FROM NEW.created_at
   THEN RAISE EXCEPTION 'PRESENCE_CONNECTION_SOURCE_UNVERIFIED'; END IF;
   RETURN NEW;
  END IF;
 END;
 IF TG_OP='UPDATE' THEN
  IF (to_jsonb(NEW)-'state'-'retired_operation_id'-'updated_at') IS DISTINCT FROM
     (to_jsonb(OLD)-'state'-'retired_operation_id'-'updated_at')
    OR OLD.state<>'active' OR NEW.state<>'retired' OR NEW.updated_at<OLD.updated_at
  THEN RAISE EXCEPTION 'PRESENCE_CONNECTION_IMMUTABLE'; END IF;
  IF NOT EXISTS(SELECT 1 FROM public.otm_managed_object_binding b
    JOIN public.otm_tenancy t ON t.workspace_id=b.workspace_id AND t.id=b.tenancy_id
    WHERE b.workspace_id=NEW.workspace_id AND b.tenancy_id=NEW.tenancy_id
      AND b.id=NEW.automation_binding_id AND b.state='retired'
      AND b.retired_operation_id=NEW.retired_operation_id
      AND t.status IN ('active','terminating') AND t.operation_id=NEW.retired_operation_id)
  THEN RAISE EXCEPTION 'PRESENCE_CONNECTION_RETIREMENT_UNVERIFIED'; END IF;
  RETURN NEW;
 END IF;
 IF NEW.state<>'active' OR NEW.retired_operation_id IS NOT NULL
    OR NEW.updated_at<>NEW.created_at
 THEN RAISE EXCEPTION 'PRESENCE_CONNECTION_INITIAL_REQUIRED'; END IF;
 SELECT * INTO signer FROM public.otm_managed_object_binding
 WHERE workspace_id=NEW.workspace_id AND tenancy_id=NEW.tenancy_id AND id=NEW.automation_binding_id;
 SELECT * INTO domain FROM public.otm_managed_object_binding
 WHERE workspace_id=NEW.workspace_id AND tenancy_id=NEW.tenancy_id AND id=NEW.domain_binding_id;
 IF signer.logical_key IS DISTINCT FROM 'identity/user/automation'
    OR domain.logical_key IS DISTINCT FROM 'identity/domain'
    OR signer.state IS DISTINCT FROM 'active' OR domain.state IS DISTINCT FROM 'active'
    OR signer.identity_domain_binding_id IS DISTINCT FROM domain.id
    OR signer.created_operation_id IS DISTINCT FROM NEW.created_operation_id
    OR domain.created_operation_id IS DISTINCT FROM NEW.created_operation_id
    OR signer.source_evidence_event_id IS DISTINCT FROM NEW.source_evidence_event_id
    OR domain.source_evidence_event_id IS DISTINCT FROM NEW.source_evidence_event_id
    OR signer.created_at IS DISTINCT FROM NEW.created_at
    OR domain.created_at IS DISTINCT FROM NEW.created_at
 THEN RAISE EXCEPTION 'PRESENCE_CONNECTION_SOURCE_UNVERIFIED'; END IF;
 IF NOT EXISTS(SELECT 1 FROM public.otm_tenancy t
   JOIN public.otm_operation o ON o.workspace_id=t.workspace_id AND o.id=t.operation_id
   JOIN public.audit_event e ON e.workspace_id=o.workspace_id AND e.id=o.current_intent_event_id
    AND e.operation_id=o.id AND e.intent_revision=o.current_intent_revision
   JOIN public.audit_event c ON c.workspace_id=o.workspace_id AND c.operation_id=o.id
    AND c.id=NEW.source_evidence_event_id AND c.kind='onboarding_outcome'
   JOIN public.otm_operation_step s ON s.workspace_id=o.workspace_id AND s.operation_id=o.id
    AND s.intent_revision=o.current_intent_revision AND s.step_key='capture_required_users'
    AND s.evidence_event_id=c.id AND s.state='verified'
   WHERE t.workspace_id=NEW.workspace_id AND t.id=NEW.tenancy_id
    AND t.status='pending' AND t.provider_mode='simulated'
    AND t.tenancy_ocid LIKE 'ocid1.tenancy.oc1..otmsim%'
    AND o.id=NEW.created_operation_id AND o.kind='organization_action' AND o.state='queued'
    AND e.kind='operation_intent'
    AND e.data->'intent'->>'presence_connection_contract'='simulated-user-presence-1'
    AND e.data->'intent'->>'onboarding_version' IN ('3','4')
    AND e.data->'intent'->>'action' IN ('create_tenancy','import_tenancy')
    AND e.data->'intent'->>'pending_tenancy_id'=t.id::text AND c.at=NEW.created_at
    AND EXISTS(SELECT 1 FROM public.otm_managed_object_binding r
       WHERE r.workspace_id=t.workspace_id AND r.tenancy_id=t.id
        AND r.logical_key='identity/user/recovery' AND r.state='active'
        AND r.source_evidence_event_id=c.id AND r.created_operation_id=o.id))
 THEN RAISE EXCEPTION 'PRESENCE_CONNECTION_SOURCE_UNVERIFIED'; END IF;
 RETURN NEW;
END $$;


-- Extend otm_credential_guard with a qualified OCI branch; retain the original guard below.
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


-- Extend otm_recovery_version_guard with a qualified OCI branch; retain the original guard below.
CREATE OR REPLACE FUNCTION public.otm_recovery_version_guard() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
 DECLARE c public.otm_credential%ROWTYPE; b public.otm_managed_object_binding%ROWTYPE; g jsonb;
 BEGIN
  SELECT * INTO c FROM public.otm_credential WHERE workspace_id=NEW.workspace_id AND id=NEW.credential_id;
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


-- Extend otm_signing_credential_guard with a qualified OCI branch; retain the original guard below.
CREATE OR REPLACE FUNCTION public.otm_signing_credential_guard() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE user_row public.otm_managed_object_binding%ROWTYPE;
BEGIN
 DECLARE g jsonb; target_value jsonb; key_value jsonb; due timestamptz;
 BEGIN
  IF TG_OP='INSERT' AND EXISTS(SELECT 1 FROM public.otm_tenancy t WHERE t.workspace_id=NEW.workspace_id AND t.id=NEW.tenancy_id AND t.provider_mode='oci') THEN
   g:=public.otm_oci_management_source(NEW.workspace_id,NEW.tenancy_id,NEW.source_operation_id,NEW.source_evidence_event_id);
   target_value:=public.otm_oci_bound_target(NEW.workspace_id,NEW.tenancy_id,NEW.principal_binding_id);
   key_value:=jsonb_build_object('version',jsonb_build_object('credential_id',NEW.id::text,'created_operation_id',NEW.source_operation_id::text,
    'generation',1,'target',target_value,'secret_reference',g->'signer'->'credential'->>'secret_ocid',
    'secret_version',g->'signer'->'credential'->>'version_number','fingerprint',g->'signer'->'key'->>'fingerprint',
    'material_created_at',g->'signer'->>'material_created_at'),'provider_key_id',g->'signer'->'key'->>'provider_id','uploaded_at',g->'signer'->'key'->>'uploaded_at');
   due:=least((g->'signer'->>'material_created_at')::timestamptz,(g->'signer'->'key'->>'uploaded_at')::timestamptz)+interval '720 hours';
   IF NEW.state<>'usable' OR NEW.generation<>1 OR NEW.created_at<>NEW.updated_at
    OR NEW.id::text IS DISTINCT FROM g->'signer'->'credential'->'binding'->>'credential_id'
    OR target_value IS NULL OR NEW.target IS DISTINCT FROM target_value OR NEW.current_key IS DISTINCT FROM key_value
    OR NEW.retire_at IS DISTINCT FROM due OR NEW.created_at>=due
    OR NEW.created_at<(g->'signer'->>'material_created_at')::timestamptz
    OR NEW.created_at<(g->'signer'->'key'->>'uploaded_at')::timestamptz
    OR NEW.connection_id::text IS DISTINCT FROM g->>'connection_id'
    OR NOT EXISTS(SELECT 1 FROM public.otm_user_presence_connection c WHERE c.workspace_id=NEW.workspace_id AND c.tenancy_id=NEW.tenancy_id
      AND c.id=NEW.connection_id AND c.provider_mode='oci' AND c.contract_version='oci-managed-connection-1' AND c.state='active'
      AND c.automation_binding_id=NEW.principal_binding_id AND c.source_evidence_event_id=NEW.source_evidence_event_id)
    OR NOT EXISTS(SELECT 1 FROM public.otm_operation o JOIN public.audit_event e ON e.workspace_id=o.workspace_id
      AND e.operation_id=o.id AND e.id=o.current_intent_event_id AND e.kind='operation_intent'
      WHERE o.workspace_id=NEW.workspace_id AND o.id=NEW.rotation_operation_id AND o.kind='signing_key' AND o.state='waiting'
       AND o.wait_reason='signing_rotation_due' AND e.data->'intent'->>'phase'='rotation'
       AND e.data->'intent'->>'credential_id'=NEW.id::text AND e.data->'intent'->'subject'=NEW.target
       AND e.data->'intent'->'old'=NEW.current_key AND e.data->'intent'->>'source_operation_id'=NEW.source_operation_id::text
       AND e.data->'intent'->>'source_evidence_event_id'=NEW.source_evidence_event_id::text
       AND e.data->'intent'->>'connection_id'=NEW.connection_id::text
       AND (e.data->'intent'->>'due_at')::timestamptz=due-interval '24 hours')
    OR (SELECT count(*) FROM public.procrastinate_jobs j WHERE j.task_name='otm.signing_key'
       AND j.queue_name='otm.sim.'||substr(encode(sha256(convert_to(NEW.workspace_id,'UTF8')),'hex'),1,32)
       AND j.args=jsonb_build_object('operation_id',NEW.rotation_operation_id::text)
       AND j.status='todo' AND j.abort_requested=false AND j.priority=-1)<>1
   THEN RAISE EXCEPTION 'SIGNING_CREDENTIAL_ENROLLMENT_UNVERIFIED'; END IF;
   RETURN NEW;
  END IF;
 END;
 IF TG_OP='UPDATE' THEN
  IF (to_jsonb(NEW)-'current_key'-'current_hash'-'generation'-'state'-'retire_at'-'rotation_operation_id'-'updated_at') IS DISTINCT FROM
     (to_jsonb(OLD)-'current_key'-'current_hash'-'generation'-'state'-'retire_at'-'rotation_operation_id'-'updated_at')
     OR OLD.state='retired' OR NEW.updated_at<OLD.updated_at
     OR NEW.generation NOT IN (OLD.generation,OLD.generation+1)
  THEN RAISE EXCEPTION 'SIGNING_CREDENTIAL_ANCHOR_IMMUTABLE'; END IF;
 ELSE
  IF NEW.state<>'staging' OR NEW.generation<>0 OR NEW.created_at<>NEW.updated_at
    OR NOT EXISTS(SELECT 1 FROM public.otm_tenancy t
       JOIN public.otm_operation o ON o.workspace_id=t.workspace_id AND o.id=t.operation_id
       JOIN public.audit_event e ON e.workspace_id=o.workspace_id AND e.operation_id=o.id
         AND e.id=o.current_intent_event_id AND e.kind='operation_intent'
       JOIN public.otm_user_presence_connection c ON c.workspace_id=t.workspace_id AND c.tenancy_id=t.id
         AND c.id=NEW.connection_id AND c.state='active'
       WHERE t.workspace_id=NEW.workspace_id AND t.id=NEW.tenancy_id AND t.status='pending'
         AND t.provider_mode='simulated' AND o.id=NEW.source_operation_id
         AND o.kind='organization_action' AND o.state='queued'
         AND e.data->'intent'->>'signing_key_rotation_contract'='signer-1'
         AND e.data->'intent'->>'action' IN ('create_tenancy','import_tenancy')
         AND c.created_operation_id=o.id AND c.source_evidence_event_id=NEW.source_evidence_event_id
         AND c.automation_binding_id=NEW.principal_binding_id)
  THEN RAISE EXCEPTION 'SIGNING_CREDENTIAL_ENROLLMENT_UNVERIFIED'; END IF;
 END IF;
 SELECT * INTO user_row FROM public.otm_managed_object_binding
  WHERE workspace_id=NEW.workspace_id AND tenancy_id=NEW.tenancy_id AND id=NEW.principal_binding_id;
 IF NEW.target->>'workspace_id' IS DISTINCT FROM NEW.workspace_id
    OR NEW.target->>'tenancy_id' IS DISTINCT FROM NEW.tenancy_id::text
    OR NEW.target->>'subject_binding_id' IS DISTINCT FROM NEW.principal_binding_id::text
    OR NEW.target->>'purpose' IS DISTINCT FROM 'automation'
    OR NEW.target->>'provider_ocid' IS DISTINCT FROM user_row.provider_ocid
    OR NEW.target->>'scim_resource_id' IS DISTINCT FROM user_row.scim_resource_id
    OR NEW.target->>'user_name' IS DISTINCT FROM user_row.user_name
    OR user_row.logical_key IS DISTINCT FROM 'identity/user/automation'
    OR NEW.generation>0 AND (
       NEW.current_key->'version'->'target' IS DISTINCT FROM NEW.target
       OR NEW.current_key->'version'->>'credential_id' IS DISTINCT FROM NEW.id::text
       OR NEW.current_key->'version'->>'generation' IS DISTINCT FROM NEW.generation::text)
 THEN RAISE EXCEPTION 'SIGNING_CREDENTIAL_SCOPE_INVALID'; END IF;
 IF NOT EXISTS(SELECT 1 FROM public.otm_operation o JOIN public.audit_event e
    ON e.workspace_id=o.workspace_id AND e.operation_id=o.id AND e.id=o.current_intent_event_id
    AND e.kind='operation_intent'
    WHERE o.workspace_id=NEW.workspace_id AND o.id=NEW.rotation_operation_id AND o.kind='signing_key'
      AND e.data->'intent'->>'credential_id'=NEW.id::text
      AND e.data->'intent'->'subject'=NEW.target)
 THEN RAISE EXCEPTION 'SIGNING_CREDENTIAL_OPERATION_INVALID'; END IF;
 RETURN NEW;
END $$;


-- Completion is a protected worker event in the same activation transaction. Its four immutable
-- receipts are checked before either registry update; the consent projection is updated LAST.
CREATE FUNCTION public.otm_oci_completion_source(p_workspace text,p_tenancy uuid,p_operation uuid)
 RETURNS jsonb LANGUAGE plpgsql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE done jsonb; frozen jsonb; g jsonb; h jsonb; proof jsonb; owner_value jsonb; key text; n integer:=0;
BEGIN
 SELECT e.data,i.data->'intent' INTO done,frozen FROM public.otm_operation o
 JOIN public.audit_event i ON i.workspace_id=o.workspace_id AND i.operation_id=o.id
  AND i.id=o.current_intent_event_id AND i.intent_revision=o.current_intent_revision AND i.kind='operation_intent'
 JOIN public.audit_event e ON e.workspace_id=o.workspace_id AND e.operation_id=o.id
 WHERE o.workspace_id=p_workspace AND o.id=p_operation AND o.kind='organization_action'
  AND o.state='queued' AND o.wait_reason='oci_finalize'
  AND e.kind='onboarding_outcome' AND e.contract_version='oci-finalization-1'
  AND e.actor_subject='otm-worker:oci-onboarding'
  AND e.actor_snapshot='{"kind":"worker","subject":"oci-onboarding"}'::jsonb
  AND e.data->>'safe_code'='OCI_SETUP_COMPLETED' AND e.data->>'operation_id'=o.id::text
  AND e.data->>'intent_event_id'=i.id::text AND e.data->>'tenancy_id'=p_tenancy::text
  AND e.data->>'operation_revision'=o.revision::text
 ORDER BY e.at DESC,e.id DESC LIMIT 1;
 IF done IS NULL OR done->'retirement_checks' IS DISTINCT FROM '["bootstrap_key","bootstrap_user","activation_user","bootstrap_secret"]'::jsonb
  OR jsonb_typeof(done->'retirement_event_ids') IS DISTINCT FROM 'array'
 THEN RAISE EXCEPTION 'OCI_COMPLETION_REQUIRED'; END IF;
 IF jsonb_array_length(done->'retirement_event_ids')<>4
  OR (SELECT count(DISTINCT value) FROM jsonb_array_elements_text(done->'retirement_event_ids'))<>4
 THEN RAISE EXCEPTION 'OCI_COMPLETION_REQUIRED'; END IF;
 g:=public.otm_oci_management_source(p_workspace,p_tenancy,p_operation,(done->>'registration_event_id')::uuid);
 IF NOT EXISTS(SELECT 1 FROM public.otm_operation o JOIN public.otm_operation_step s
  ON s.workspace_id=o.workspace_id AND s.operation_id=o.id AND s.intent_revision=o.current_intent_revision
   AND s.intent_event_id=o.current_intent_event_id AND s.step_key='retire_temporary'
  JOIN public.audit_event a ON a.workspace_id=s.workspace_id AND a.operation_id=s.operation_id AND a.id=s.evidence_event_id
  WHERE o.workspace_id=p_workspace AND o.id=p_operation
   AND a.id::text=done->>'consent_event_id' AND a.kind='onboarding_action' AND a.contract_version='onboarding-1'
   AND a.actor_subject=o.responsible_actor_subject AND a.actor_snapshot->>'kind' IS DISTINCT FROM 'worker'
   AND a.data->>'step'='retire_temporary' AND a.data->>'outcome'='accepted' AND a.data->>'safe_code'='ONBOARDING_ACCEPTED'
   AND s.inputs->'command'->>'action'='finalize_setup' AND s.inputs->'command'->'confirm_cleanup'='true'::jsonb
   AND s.inputs->>'tenancy_ocid'=g->'required_users'->>'tenancy_ocid'
   AND s.inputs->>'baseline_id'=frozen->'baseline'->>'id')
 THEN RAISE EXCEPTION 'OCI_FINALIZATION_CONSENT_REQUIRED'; END IF;
 SELECT e.data->'proof' INTO h FROM public.otm_operation_step s JOIN public.audit_event e
  ON e.workspace_id=s.workspace_id AND e.operation_id=s.operation_id AND e.id=s.evidence_event_id
 WHERE s.workspace_id=p_workspace AND s.operation_id=p_operation AND s.step_key='oci:verify_handoff'
  AND s.state='verified' AND e.data=s.last_outcome AND e.kind='onboarding_outcome' AND e.contract_version='oci-handoff-1'
  AND e.data->>'safe_code'='OCI_HANDOFF_VERIFIED' AND e.actor_subject='otm-worker:oci-onboarding'
  AND e.actor_snapshot='{"kind":"worker","subject":"oci-onboarding"}'::jsonb;
 owner_value:=public.otm_oci_verified_setup(p_workspace,p_operation,'oci:user:owner')->'receipt';
 IF h IS NULL OR h->'child' IS DISTINCT FROM g->'signer'->'child' OR h->'scope' IS DISTINCT FROM g->'signer'->'subject'->'scope'
 THEN RAISE EXCEPTION 'OCI_COMPLETION_RETIREMENT_CHANGED'; END IF;
 FOREACH key IN ARRAY ARRAY['bootstrap_key','bootstrap_user','activation_user','bootstrap_secret'] LOOP
  proof:=public.otm_oci_verified_setup(p_workspace,p_operation,'oci:retire:'||key);
  IF NOT EXISTS(SELECT 1 FROM public.otm_operation_step s WHERE s.workspace_id=p_workspace AND s.operation_id=p_operation
   AND s.step_key='oci:retire:'||key AND s.evidence_event_id::text=done->'retirement_event_ids'->>n)
   OR proof->'plan'->'scope' IS DISTINCT FROM h->'scope'
   OR proof->'plan'->'inputs'->'handoff' IS DISTINCT FROM h
   OR proof->'plan'->'inputs'->'protected' IS DISTINCT FROM jsonb_build_array(g->'signer'->'subject',g->'recovery'->'subject',owner_value)
   OR proof->'receipt'->>'logical_key' IS DISTINCT FROM key
   OR proof->'receipt'->'scope' IS DISTINCT FROM h->'scope'
  THEN RAISE EXCEPTION 'OCI_COMPLETION_RETIREMENT_CHANGED'; END IF;
  IF key='bootstrap_secret' AND NOT EXISTS(SELECT 1 FROM public.otm_operation_step s JOIN public.audit_event e
   ON e.workspace_id=s.workspace_id AND e.operation_id=s.operation_id AND e.id=s.evidence_event_id
   WHERE s.workspace_id=p_workspace AND s.operation_id=p_operation AND s.step_key='oci:prepare_bootstrap'
    AND s.state='verified' AND e.data=s.last_outcome AND e.kind='onboarding_outcome' AND e.contract_version='oci-bootstrap-1'
    AND e.actor_subject='otm-worker:oci-onboarding' AND e.actor_snapshot='{"kind":"worker","subject":"oci-onboarding"}'::jsonb
    AND e.data->>'safe_code'='OCI_BOOTSTRAP_VERIFIED' AND e.data->'reference'=proof->'plan'->'inputs'->'reference'
    AND proof->'receipt'->>'resource_id'=e.data->'reference'->>'secret_ocid'
    AND proof->'receipt'->'deletion_at'=proof->'plan'->'inputs'->'deletion_at')
  THEN RAISE EXCEPTION 'OCI_COMPLETION_RETIREMENT_CHANGED'; END IF;
  IF key='bootstrap_key' AND proof->'receipt'->>'resource_id' IS DISTINCT FROM
    (h->>'bootstrap_user_ocid')||'/'||rtrim(regexp_replace(md5(decode(
     regexp_replace(h->>'public_key','-----[^-]+-----|\s','','g'),'base64')),'(..)','\1:','g'),':')
  THEN RAISE EXCEPTION 'OCI_COMPLETION_RETIREMENT_CHANGED'; END IF;
  IF key IN ('bootstrap_user','activation_user') AND proof->'receipt'->>'resource_id' IS DISTINCT FROM
    h->>(CASE WHEN key='bootstrap_user' THEN 'bootstrap_scim_id' ELSE 'activation_scim_id' END)
  THEN RAISE EXCEPTION 'OCI_COMPLETION_RETIREMENT_CHANGED'; END IF;
  n:=n+1;
 END LOOP;
 RETURN jsonb_build_object('genesis',g,'intent',frozen,'owner',owner_value,'completion',done);
END $$;

-- Only an exact existing credential job may reserve/release an Active child. No lifecycle,
-- identity or baseline changes are admitted here; successful signing release may follow successor
-- scheduling, so authenticate the OLD job and its protected completion rather than the new pointer.
CREATE FUNCTION public.otm_oci_credential_reservation(p_workspace text,p_tenancy uuid,p_old uuid,p_new uuid)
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
    AND h.location=frozen->'location' AND h.source_operation_id::text=frozen->>'onboarding_operation_id'
    AND h.rotation_operation_id=job.id AND g.kind='onboarding_outcome' AND g.contract_version='oci-management-1'
    AND g.actor_subject='otm-worker:oci-onboarding' AND g.actor_snapshot='{"kind":"worker","subject":"oci-onboarding"}'::jsonb
    AND ((p_new IS NOT NULL AND job.state IN ('queued','waiting','running') AND h.state IN ('usable','rotating'))
     OR (p_new IS NULL AND job.state IN ('succeeded','needs_attention') AND h.state IN ('usable','unknown') AND EXISTS(
      SELECT 1 FROM public.audit_event e WHERE e.workspace_id=p_workspace AND e.operation_id=job.id
       AND e.kind='recovery_password_outcome' AND e.contract_version='recovery-password-1'
       AND e.actor_subject='otm-worker:recovery-password' AND e.actor_snapshot='{"kind":"worker","subject":"recovery-password"}'::jsonb
       AND e.data->>'operation_id'=job.id::text AND e.data->>'credential_id'=h.id::text AND e.data->>'tenancy_id'=p_tenancy::text
       AND e.data->>'origin' IS DISTINCT FROM 'api_safety_hold' AND e.data->>'phase'='rotation'
       AND ((job.state='succeeded' AND h.state='usable' AND e.data->>'state'='verified'
        AND h.generation=(frozen->>'generation')::integer+1 AND h.staged_version_id IS NULL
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


-- Extend otm_oci_pending_registry_guard with a qualified OCI branch; retain the original guard below.
CREATE OR REPLACE FUNCTION public.otm_oci_pending_registry_guard() RETURNS trigger LANGUAGE plpgsql
 SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE frozen jsonb; child jsonb;
BEGIN
 DECLARE proof jsonb;
 BEGIN
  IF TG_OP='UPDATE' AND OLD.provider_mode='oci' AND NEW.provider_mode='oci' THEN
   IF OLD.status='pending' AND NEW.status='active' THEN
    proof:=public.otm_oci_completion_source(OLD.workspace_id,OLD.id,OLD.operation_id);
    IF (to_jsonb(NEW)-'status'-'verified_at'-'operation_id'-'updated_at'-'revision') IS DISTINCT FROM
       (to_jsonb(OLD)-'status'-'verified_at'-'operation_id'-'updated_at'-'revision')
     OR NEW.operation_id IS NOT NULL OR NEW.revision<>OLD.revision+1 OR NEW.updated_at<OLD.updated_at
     OR NEW.verified_at IS DISTINCT FROM (proof->'completion'->>'checked_at')::timestamptz
     OR NEW.updated_at IS DISTINCT FROM NEW.verified_at
     OR NOT EXISTS(SELECT 1 FROM public.otm_tenancy_membership m WHERE m.workspace_id=OLD.workspace_id
      AND m.tenancy_id=OLD.id AND m.id::text=proof->'intent'->>'pending_association_id'
      AND m.person_id::text=proof->'intent'->'target'->>'person_id' AND m.role='owner'
      AND m.status='active' AND m.operation_id IS NULL AND m.user_ocid=proof->'owner'->>'user_ocid'
      AND m.updated_at=NEW.verified_at)
    THEN RAISE EXCEPTION 'OCI_COMPLETION_REQUIRED'; END IF;
    RETURN NEW;
   ELSIF OLD.status='active' AND NEW.status='active' THEN
    IF (to_jsonb(NEW)-'operation_id'-'updated_at') IS DISTINCT FROM (to_jsonb(OLD)-'operation_id'-'updated_at')
     OR NEW.updated_at<OLD.updated_at
     OR public.otm_oci_credential_reservation(OLD.workspace_id,OLD.id,OLD.operation_id,NEW.operation_id) IS NOT TRUE
    THEN RAISE EXCEPTION 'OCI_CREDENTIAL_RESERVATION_UNVERIFIED'; END IF;
    RETURN NEW;
   END IF;
  END IF;
 END;
 IF TG_OP='UPDATE' AND NEW.provider_mode IS DISTINCT FROM OLD.provider_mode
 THEN RAISE EXCEPTION 'TENANCY_PROVIDER_IMMUTABLE'; END IF;
 IF NEW.provider_mode<>'oci' THEN RETURN NEW; END IF;
 -- Qualified Active transitions returned above; all remaining OCI writes require Pending.
 IF NEW.status<>'pending' THEN RAISE EXCEPTION 'OCI_COMPLETION_REQUIRED'; END IF;
 SELECT i.data->'intent',e.data->'child' INTO frozen,child
 FROM public.otm_operation o
 JOIN public.audit_event i ON i.workspace_id=o.workspace_id AND i.operation_id=o.id
  AND i.id=o.current_intent_event_id AND i.intent_revision=o.current_intent_revision
  AND i.kind='operation_intent'
 JOIN public.otm_operation_step s ON s.workspace_id=o.workspace_id AND s.operation_id=o.id
  AND s.intent_revision=o.current_intent_revision AND s.intent_event_id=o.current_intent_event_id
  AND s.step_key='oci:create_child' AND s.command_kind='oci_onboarding'
  AND s.state='verified' AND s.effect_knowledge='known'
 JOIN public.audit_event e ON e.workspace_id=s.workspace_id AND e.operation_id=s.operation_id
  AND e.id=s.evidence_event_id AND e.data=s.last_outcome AND e.contract_version='oci-creation-1'
  AND e.actor_subject='otm-worker:oci-onboarding'
 JOIN public.org_person p ON p.workspace_id=o.workspace_id
  AND p.id::text=i.data->'intent'->'target'->>'person_id' AND p.pending_operation_id=o.id
 WHERE o.workspace_id=NEW.workspace_id AND o.id=NEW.operation_id
  AND o.kind='organization_action' AND o.state IN ('queued','running','waiting','needs_attention')
  AND i.data->'intent'->>'onboarding_version'='5'
  AND i.data->'intent'->>'action'='create_tenancy'
  AND i.data->'intent'->>'pending_tenancy_id'=NEW.id::text
  AND e.data->>'safe_code'='OCI_CREATE_VERIFIED'
  AND e.data->'child'->>'request_key'=o.id::text
  AND e.data->'child'->>'tenancy_ocid'=NEW.tenancy_ocid
  AND EXISTS(SELECT 1 FROM public.audit_event r WHERE r.workspace_id=o.workspace_id
   AND r.operation_id=o.id AND r.kind='onboarding_outcome'
   AND r.contract_version='oci-registry-pending-1' AND r.actor_subject='otm-worker:oci-onboarding'
   AND r.data->>'intent_event_id'=o.current_intent_event_id::text
   AND r.data->>'creation_event_id'=e.id::text AND r.data->>'tenancy_id'=NEW.id::text
   AND r.data->'child'=e.data->'child');
 IF frozen IS NULL OR child IS NULL OR NEW.origin<>'create'
  OR NEW.name IS DISTINCT FROM child->>'observed_name'
  OR NEW.name IS DISTINCT FROM frozen->>'name'
  OR NEW.home_region IS DISTINCT FROM child->>'requested_home_region'
  OR NEW.parent_tenancy_ocid IS DISTINCT FROM child->>'parent_tenancy_ocid'
  OR NEW.parent_tenancy_ocid IS DISTINCT FROM frozen->>'parent_tenancy_ocid'
  OR NEW.organization_id IS DISTINCT FROM child->>'organization_id'
  OR NEW.organization_id IS DISTINCT FROM frozen->>'organization_id'
  OR NEW.kind IS DISTINCT FROM frozen->>'tenancy_kind'
  OR NEW.baseline_version_id::text IS DISTINCT FROM frozen->'baseline'->>'id'
  OR NEW.verified_baseline_version_id IS NOT NULL OR NEW.configuration_verified_at IS NOT NULL
  OR NEW.configuration_observation IS NOT NULL OR NEW.verified_at IS NOT NULL
 THEN RAISE EXCEPTION 'OCI_REGISTRY_SOURCE_UNVERIFIED'; END IF;
 RETURN NEW;
END $$;


-- Extend otm_oci_pending_owner_guard with a qualified OCI branch; retain the original guard below.
CREATE OR REPLACE FUNCTION public.otm_oci_pending_owner_guard() RETURNS trigger LANGUAGE plpgsql
 SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE mode text;
BEGIN
 DECLARE proof jsonb;
 BEGIN
  IF TG_OP='UPDATE' AND OLD.status='pending' AND NEW.status='active' AND EXISTS(
   SELECT 1 FROM public.otm_tenancy t WHERE t.workspace_id=OLD.workspace_id AND t.id=OLD.tenancy_id AND t.provider_mode='oci') THEN
   proof:=public.otm_oci_completion_source(OLD.workspace_id,OLD.tenancy_id,OLD.operation_id);
   IF (to_jsonb(NEW)-'status'-'user_ocid'-'operation_id'-'updated_at'-'revision') IS DISTINCT FROM
      (to_jsonb(OLD)-'status'-'user_ocid'-'operation_id'-'updated_at'-'revision')
    OR NEW.role<>'owner' OR NEW.operation_id IS NOT NULL OR NEW.revision<>OLD.revision+1 OR NEW.updated_at<OLD.updated_at
    OR NEW.user_ocid IS DISTINCT FROM proof->'owner'->>'user_ocid'
    OR NEW.id::text IS DISTINCT FROM proof->'intent'->>'pending_association_id'
    OR NEW.person_id::text IS DISTINCT FROM proof->'intent'->'target'->>'person_id'
    OR NEW.updated_at IS DISTINCT FROM (proof->'completion'->>'checked_at')::timestamptz
   THEN RAISE EXCEPTION 'OCI_OWNER_COMPLETION_REQUIRED'; END IF;
   RETURN NEW;
  END IF;
 END;
 SELECT provider_mode INTO mode FROM public.otm_tenancy WHERE workspace_id=NEW.workspace_id
  AND id=NEW.tenancy_id;
 IF mode IS DISTINCT FROM 'oci' THEN RETURN NEW; END IF;
 IF NOT EXISTS(SELECT 1 FROM public.otm_tenancy t JOIN public.otm_operation o
  ON o.workspace_id=t.workspace_id AND o.id=t.operation_id
  JOIN public.audit_event i ON i.workspace_id=o.workspace_id AND i.operation_id=o.id
   AND i.id=o.current_intent_event_id AND i.kind='operation_intent'
  WHERE t.workspace_id=NEW.workspace_id AND t.id=NEW.tenancy_id AND t.status='pending'
   AND NEW.operation_id=o.id AND NEW.role='owner' AND NEW.status='pending'
   AND NEW.user_ocid IS NULL AND NEW.compartment_ocid IS NULL
   AND NEW.id::text=i.data->'intent'->>'pending_association_id'
   AND NEW.person_id::text=i.data->'intent'->'target'->>'person_id')
 THEN RAISE EXCEPTION 'OCI_OWNER_COMPLETION_REQUIRED'; END IF;
 RETURN NEW;
END $$;
