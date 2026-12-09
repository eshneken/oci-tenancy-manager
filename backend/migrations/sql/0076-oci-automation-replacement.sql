-- Accept only the current worker's sealed candidate and its admitted replacement operation.
CREATE FUNCTION public.otm_automation_replacement_proof(p_workspace text,p_tenancy uuid,p_operation uuid)
RETURNS jsonb LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT e.data FROM public.audit_event e
 JOIN public.otm_operation o ON o.workspace_id=e.workspace_id AND o.id=e.operation_id
 JOIN public.audit_event i ON i.workspace_id=o.workspace_id AND i.id=o.current_intent_event_id
  AND i.operation_id=o.id AND i.intent_revision=o.current_intent_revision AND i.kind='operation_intent'
 JOIN public.otm_tenancy t ON t.workspace_id=o.workspace_id AND t.id=p_tenancy
 WHERE e.workspace_id=p_workspace AND e.operation_id=p_operation AND e.kind='onboarding_outcome'
  AND e.contract_version='oci-automation-replacement-1'
  AND e.actor_subject='otm-worker:automation-replacement'
  AND e.actor_snapshot='{"kind":"worker","subject":"automation-replacement"}'::jsonb
  AND o.kind='signing_key' AND o.state='queued' AND t.provider_mode='oci'
  AND t.status='active' AND t.operation_id IS NULL
  AND i.data->'intent'->>'phase'='replacement'
  AND (i.data->'intent'->'replacement'->>'tenancy_revision')::int=t.revision
  AND e.at=(e.data->>'at')::timestamptz
  AND e.data->>'registration_id'=i.data->'intent'->>'source_operation_id'
  AND e.data->'proof'->'prior'=i.data->'intent'->'old'
  AND e.data->'target'->>'workspace_id'=p_workspace
  AND e.data->'target'->>'tenancy_id'=p_tenancy::text
  AND ((e.data->'target')-'subject_binding_id'-'binding_generation'-'provider_ocid'-'scim_resource_id')
    =((i.data->'intent'->'subject')-'subject_binding_id'-'binding_generation'-'provider_ocid'-'scim_resource_id')
  AND e.data->'target'->>'purpose'='automation'
  AND e.data->'target'->>'provider_ocid'=i.data->'intent'->'replacement'->>'user_ocid'
  AND e.data->'target'->>'provider_ocid'=e.data->'proof'->'user'->>'user_ocid'
  AND e.data->'target'->>'scim_resource_id'=e.data->'proof'->'user'->>'scim_id'
  AND e.data->'target'->>'provider_ocid'<>i.data->'intent'->'subject'->>'provider_ocid'
  AND e.data->'target'->>'scim_resource_id'<>i.data->'intent'->'subject'->>'scim_resource_id'
  AND (e.data->'target'->>'binding_generation')::int=(i.data->'intent'->'subject'->>'binding_generation')::int+1
$$;

-- Only a guarded OCI replacement can advance the connection revision.
ALTER TABLE public.otm_user_presence_connection DROP CONSTRAINT ck_presence_connection_version;
ALTER TABLE public.otm_user_presence_connection ADD CONSTRAINT ck_presence_connection_version CHECK
 ((revision=1 AND provider_mode='simulated' AND contract_version='simulated-user-presence-1')
 OR (revision>=1 AND provider_mode='oci' AND contract_version='oci-managed-connection-1'));

CREATE OR REPLACE FUNCTION public.otm_managed_binding_guard() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE facts jsonb; subject jsonb; domain public.otm_managed_object_binding%ROWTYPE;
BEGIN

 DECLARE replacement jsonb; proposed jsonb;
 BEGIN
  IF TG_OP='UPDATE' AND OLD.logical_key='identity/user/automation' THEN
   replacement:=public.otm_automation_replacement_proof(OLD.workspace_id,OLD.tenancy_id,NEW.retired_operation_id);
   IF replacement IS NOT NULL
    AND OLD.id::text=replacement->'proof'->'prior'->'version'->'target'->>'subject_binding_id'
    AND OLD.state='active' AND NEW.state='retired' AND NEW.updated_at>=OLD.updated_at
    AND NEW.updated_at=(replacement->>'at')::timestamptz
    AND (to_jsonb(NEW)-'state'-'retired_operation_id'-'updated_at')
       =(to_jsonb(OLD)-'state'-'retired_operation_id'-'updated_at')
   THEN RETURN NEW; END IF;
  ELSIF TG_OP='INSERT' AND NEW.logical_key='identity/user/automation' THEN
   replacement:=public.otm_automation_replacement_proof(NEW.workspace_id,NEW.tenancy_id,NEW.created_operation_id);
   proposed:=replacement->'target';
   IF proposed IS NOT NULL AND NEW.kind='managed_user' AND NEW.ownership_mode='managed'
    AND NEW.handler_contract_version='required-user-binding-1'
    AND NEW.state='active' AND NEW.retired_operation_id IS NULL
    AND NEW.created_at=NEW.updated_at AND NEW.created_at=(replacement->>'at')::timestamptz
    AND NEW.id::text=proposed->>'subject_binding_id' AND NEW.generation::text=proposed->>'binding_generation'
    AND NEW.provider_ocid=proposed->>'provider_ocid' AND NEW.scim_resource_id=proposed->>'scim_resource_id'
    AND NEW.user_name=proposed->>'user_name' AND NEW.identity_domain_binding_id::text=proposed->>'identity_domain_binding_id'
    AND EXISTS (SELECT 1 FROM public.audit_event e WHERE e.workspace_id=NEW.workspace_id
     AND e.id=NEW.source_evidence_event_id AND e.operation_id=NEW.created_operation_id AND e.data=replacement)
    AND EXISTS (SELECT 1 FROM public.otm_managed_object_binding prior WHERE prior.workspace_id=NEW.workspace_id
     AND prior.tenancy_id=NEW.tenancy_id
     AND prior.id::text=replacement->'proof'->'prior'->'version'->'target'->>'subject_binding_id'
     AND prior.logical_key=NEW.logical_key AND prior.state='retired'
     AND prior.retired_operation_id=NEW.created_operation_id AND prior.generation+1=NEW.generation
     AND prior.identity_domain_binding_id=NEW.identity_domain_binding_id)
   THEN RETURN NEW; END IF;
  END IF;
 END;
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

CREATE OR REPLACE FUNCTION public.otm_presence_connection_guard() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE signer public.otm_managed_object_binding%ROWTYPE;
        domain public.otm_managed_object_binding%ROWTYPE;
BEGIN

 DECLARE replacement jsonb;
 BEGIN
  IF TG_OP='UPDATE' AND OLD.provider_mode='oci' AND NEW.automation_binding_id<>OLD.automation_binding_id THEN
   SELECT public.otm_automation_replacement_proof(b.workspace_id,b.tenancy_id,b.created_operation_id)
    INTO replacement FROM public.otm_managed_object_binding b
    WHERE b.workspace_id=NEW.workspace_id AND b.tenancy_id=NEW.tenancy_id
     AND b.id=NEW.automation_binding_id AND b.state='active';
   IF replacement IS NOT NULL AND OLD.state='active'
    AND OLD.automation_binding_id::text=replacement->'proof'->'prior'->'version'->'target'->>'subject_binding_id'
    AND NEW.automation_binding_id::text=replacement->'target'->>'subject_binding_id'
    AND NEW.revision=OLD.revision+1 AND NEW.updated_at>=OLD.updated_at
    AND NEW.updated_at=(replacement->>'at')::timestamptz
    AND (to_jsonb(NEW)-'automation_binding_id'-'revision'-'updated_at')
       =(to_jsonb(OLD)-'automation_binding_id'-'revision'-'updated_at')
   THEN RETURN NEW; END IF;
  END IF;
 END;
 DECLARE g jsonb; a public.otm_managed_object_binding%ROWTYPE; d public.otm_managed_object_binding%ROWTYPE;
 BEGIN
  IF TG_OP='INSERT' AND NEW.provider_mode='oci' THEN
   g:=public.otm_oci_management_source(NEW.workspace_id,NEW.tenancy_id,NEW.created_operation_id,NEW.source_evidence_event_id);
   SELECT * INTO a FROM public.otm_managed_object_binding WHERE workspace_id=NEW.workspace_id AND tenancy_id=NEW.tenancy_id AND id=NEW.automation_binding_id;
   SELECT * INTO d FROM public.otm_managed_object_binding WHERE workspace_id=NEW.workspace_id AND tenancy_id=NEW.tenancy_id AND id=NEW.domain_binding_id;
   IF NEW.revision<>1 OR NEW.id::text IS DISTINCT FROM g->>'connection_id' OR NEW.state<>'active' OR NEW.retired_operation_id IS NOT NULL OR NEW.created_at<>NEW.updated_at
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

CREATE OR REPLACE FUNCTION public.otm_signing_credential_guard() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE user_row public.otm_managed_object_binding%ROWTYPE;
BEGIN

 DECLARE replacement jsonb; candidate public.otm_managed_object_binding%ROWTYPE;
 BEGIN
  IF TG_OP='UPDATE' AND NEW.principal_binding_id<>OLD.principal_binding_id THEN
   SELECT * INTO candidate FROM public.otm_managed_object_binding b
    WHERE b.workspace_id=NEW.workspace_id AND b.tenancy_id=NEW.tenancy_id
     AND b.id=NEW.principal_binding_id AND b.state='active' AND b.logical_key='identity/user/automation';
   replacement:=public.otm_automation_replacement_proof(candidate.workspace_id,candidate.tenancy_id,candidate.created_operation_id);
   IF replacement IS NOT NULL AND OLD.state='usable'
    AND OLD.target=replacement->'proof'->'prior'->'version'->'target'
    AND OLD.current_key=replacement->'proof'->'prior'
    AND NEW.target=replacement->'target'
    AND NEW.target=public.otm_oci_bound_target(NEW.workspace_id,NEW.tenancy_id,NEW.principal_binding_id)
    AND NEW.current_key=jsonb_set(OLD.current_key,'{version,target}',NEW.target)
    AND NEW.updated_at>=OLD.updated_at AND NEW.updated_at=(replacement->>'at')::timestamptz
    AND NEW.rotation_operation_id::text=replacement->>'successor_id'
    AND (to_jsonb(NEW)-'principal_binding_id'-'target'-'target_hash'-'current_key'-'current_hash'-'rotation_operation_id'-'updated_at')
       =(to_jsonb(OLD)-'principal_binding_id'-'target'-'target_hash'-'current_key'-'current_hash'-'rotation_operation_id'-'updated_at')
    AND EXISTS(SELECT 1 FROM public.otm_operation o JOIN public.audit_event e
      ON e.workspace_id=o.workspace_id AND e.operation_id=o.id AND e.id=o.current_intent_event_id
       AND e.intent_revision=o.current_intent_revision AND e.kind='operation_intent'
      JOIN public.otm_user_presence_connection c ON c.workspace_id=o.workspace_id AND c.id=NEW.connection_id
       AND c.tenancy_id=NEW.tenancy_id AND c.state='active' AND c.automation_binding_id=NEW.principal_binding_id
      WHERE o.workspace_id=NEW.workspace_id AND o.id=NEW.rotation_operation_id AND o.kind='signing_key'
       AND o.state='waiting' AND o.wait_reason='signing_rotation_due'
       AND e.data->'intent'->>'phase'='rotation'
       AND e.data->'intent'->>'credential_id'=NEW.id::text
       AND e.data->'intent'->'subject'=NEW.target AND e.data->'intent'->'old'=NEW.current_key
       AND e.data->'intent'->>'connection_id'=c.id::text
       AND e.data->'intent'->>'connection_revision'=c.revision::text
       AND e.data->'intent'->>'source_operation_id'=NEW.source_operation_id::text
       AND e.data->'intent'->>'source_evidence_event_id'=NEW.source_evidence_event_id::text)
   THEN RETURN NEW; END IF;
  END IF;
 END;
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

-- Existing local development workers receive only the additional guarded columns.
DO $$
BEGIN
 IF EXISTS(SELECT 1 FROM pg_catalog.pg_roles WHERE rolname='otm_local_worker') THEN
  GRANT SELECT(id,workspace_id,issuer,subject,entitlement_reference,entitlement_revision,
   expires_at,revoked_at,idle_timeout_seconds,last_seen_at),UPDATE(id)
   ON public.otm_admin_session TO otm_local_worker;
  GRANT UPDATE(automation_binding_id,revision) ON public.otm_user_presence_connection TO otm_local_worker;
  GRANT UPDATE(principal_binding_id,target,target_hash) ON public.otm_signing_credential TO otm_local_worker;
 END IF;
END $$;
