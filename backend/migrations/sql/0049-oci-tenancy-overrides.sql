-- Reuse operation/child step effect knowledge for durable OCI update reconciliation.
ALTER TABLE public.otm_operation_step DROP CONSTRAINT ck_inspection_read_only;
ALTER TABLE public.otm_operation_step ADD CONSTRAINT ck_inspection_read_only CHECK (
 (command_kind IN ('inspect_tenancy','configuration_check','cost_collection','required_user_check') AND effect_knowledge='none')
 OR (command_kind IN ('organization_action','onboarding') AND effect_knowledge IN ('none','known'))
 OR (command_kind IN ('configuration_update','recovery_network_repair','recovery_password','signing_key','oci_onboarding')
     AND effect_knowledge IN ('none','known','unknown'))
);

-- API accounts can record authored intent but cannot publish independent verification evidence.
CREATE FUNCTION public.otm_configuration_worker_audit_guard() RETURNS trigger LANGUAGE plpgsql
 SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
 IF NOT pg_catalog.has_table_privilege(current_user,'public.otm_managed_object_binding','INSERT')
 THEN RAISE EXCEPTION 'OCI_WORKER_REQUIRED'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER configuration_worker_audit_guard BEFORE INSERT ON public.audit_event
 FOR EACH ROW WHEN (NEW.kind='configuration_outcome')
 EXECUTE FUNCTION public.otm_configuration_worker_audit_guard();

-- The registration remains immutable; only a sealed override can reserve or verify its revision.
CREATE FUNCTION public.otm_oci_override_transition(old_row public.otm_tenancy, new_row public.otm_tenancy)
 RETURNS boolean LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE op_id uuid; completing boolean; accepted jsonb; target jsonb; event_id uuid;
BEGIN
 IF new_row.updated_at<old_row.updated_at OR new_row.revision<>old_row.revision+1
 THEN RETURN false; END IF;
 completing:=old_row.operation_id IS NOT NULL AND new_row.operation_id IS NULL;
 IF completing THEN
  op_id:=old_row.operation_id;
  IF (to_jsonb(new_row)-'operation_id'-'last_verified_configuration_id'-'verified_baseline_version_id'
       -'configuration_verified_at'-'updated_at'-'revision')
   IS DISTINCT FROM
     (to_jsonb(old_row)-'operation_id'-'last_verified_configuration_id'-'verified_baseline_version_id'
       -'configuration_verified_at'-'updated_at'-'revision')
   OR new_row.last_verified_configuration_id IS DISTINCT FROM old_row.desired_configuration_id
   OR new_row.verified_baseline_version_id IS DISTINCT FROM old_row.baseline_version_id
   OR new_row.configuration_verified_at IS DISTINCT FROM new_row.updated_at
  THEN RETURN false; END IF;
 ELSE
  op_id:=new_row.operation_id;
  IF old_row.operation_id IS NOT NULL OR op_id IS NULL OR new_row.last_operation_id<>op_id
   OR new_row.desired_configuration_id IS NULL
   OR (to_jsonb(new_row)-'operation_id'-'last_operation_id'-'desired_configuration_id'-'updated_at'-'revision')
   IS DISTINCT FROM
      (to_jsonb(old_row)-'operation_id'-'last_operation_id'-'desired_configuration_id'-'updated_at'-'revision')
  THEN RETURN false; END IF;
 END IF;
 SELECT e.data->'intent',e.id INTO accepted,event_id
 FROM public.otm_operation o
 JOIN public.audit_event e ON e.workspace_id=o.workspace_id AND e.operation_id=o.id
    AND e.id=o.current_intent_event_id AND e.intent_revision=o.current_intent_revision
    AND e.kind='operation_intent' AND e.actor_subject=o.initiating_actor_subject
 JOIN public.otm_tenancy_configuration c ON c.workspace_id=o.workspace_id AND c.operation_id=o.id
    AND c.tenancy_id=old_row.id AND c.id=new_row.desired_configuration_id
    AND c.baseline_version_id=old_row.baseline_version_id AND c.created_by=o.initiating_actor_subject
 JOIN public.otm_signing_credential k ON k.workspace_id=o.workspace_id AND k.tenancy_id=c.tenancy_id
    AND k.state='usable' AND k.retire_at>new_row.updated_at
 WHERE o.workspace_id=old_row.workspace_id AND o.id=op_id AND o.kind='configuration_update'
   AND (completing AND o.state IN ('queued','running') OR NOT completing AND o.state='queued')
   AND e.data->'intent'->>'change_kind'='override_change'
   AND e.data->'intent'->>'workspace_id'=old_row.workspace_id
   AND e.data->'intent'->'baseline'->>'id'=old_row.baseline_version_id::text
   AND e.data->'intent'->'baseline'->>'publication_mode'='oci'
   AND jsonb_array_length(e.data->'intent'->'targets')=1
   AND e.data->'intent'->'targets'->0->'configuration'->>'id'=c.id::text
   AND e.data->'intent'->'targets'->0->'configuration'->>'effective_hash'=c.effective_hash
   AND c.previous_id IS NOT DISTINCT FROM
       (e.data->'intent'->'targets'->0->>'source_configuration_id')::uuid;
 IF accepted IS NULL THEN RETURN false; END IF;
 target:=accepted->'targets'->0;
 IF target->>'tenancy_id' IS DISTINCT FROM old_row.id::text
   OR target->>'tenancy_ocid' IS DISTINCT FROM old_row.tenancy_ocid
   OR target->>'parent_tenancy_ocid' IS DISTINCT FROM old_row.parent_tenancy_ocid
   OR target->>'organization_id' IS DISTINCT FROM old_row.organization_id
   OR target->>'source_baseline_id' IS DISTINCT FROM old_row.baseline_version_id::text
   OR target->>'source_verified_id' IS DISTINCT FROM old_row.verified_baseline_version_id::text
   OR target->>'source_verified_configuration_id' IS DISTINCT FROM old_row.last_verified_configuration_id::text
   OR (target->>'revision')::bigint IS DISTINCT FROM old_row.revision-(CASE WHEN completing THEN 1 ELSE 0 END)
 THEN RETURN false; END IF;
 IF NOT completing THEN
  RETURN target->>'source_configuration_id' IS NOT DISTINCT FROM old_row.desired_configuration_id::text;
 END IF;
 RETURN EXISTS(
  SELECT 1 FROM public.otm_operation_step s JOIN public.audit_event a ON
     a.workspace_id=s.workspace_id AND a.operation_id=s.operation_id AND a.id=s.evidence_event_id
     AND a.kind='configuration_outcome' AND a.actor_subject='otm-worker:configuration'
     AND a.contract_version='configuration-update-1' AND a.data=s.last_outcome
  WHERE s.workspace_id=old_row.workspace_id AND s.operation_id=op_id
    AND s.intent_event_id=event_id AND s.command_kind='configuration_update'
    AND s.step_key='configuration:'||old_row.id::text AND s.state='verified'
    AND s.effect_knowledge IN ('none','known') AND s.verified_at=new_row.configuration_verified_at
    AND a.data->>'safe_code'='CONFIGURATION_VERIFIED'
    AND a.data->>'tenancy_id'=old_row.id::text
    AND a.data->>'configuration_id'=old_row.desired_configuration_id::text
    AND a.data->>'baseline_id'=old_row.baseline_version_id::text);
END $$;


-- Identify an override checkpoint from the operation's current intent, never from step input.
CREATE FUNCTION public.otm_is_oci_override_operation(scope text, identifier uuid) RETURNS boolean
 LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT EXISTS(
  SELECT 1 FROM public.otm_operation o LEFT JOIN public.audit_event a
    ON a.workspace_id=o.workspace_id AND a.operation_id=o.id
    AND a.id=o.current_intent_event_id AND a.intent_revision=o.current_intent_revision
    AND a.kind='operation_intent'
  WHERE o.workspace_id=scope AND o.id=identifier AND o.kind='configuration_update'
   AND (a.id IS NULL OR a.data->'intent'->'baseline'->>'publication_mode' IS DISTINCT FROM 'simulated'))
$$;

-- An API may reserve only an exact override intent. Completion and OCI receipts stay worker-owned.
CREATE OR REPLACE FUNCTION public.otm_oci_worker_evidence_guard() RETURNS trigger LANGUAGE plpgsql
 SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE protected boolean := false; mode text;
BEGIN
 IF TG_TABLE_NAME='audit_event' THEN
  protected := (NEW.kind='onboarding_outcome' AND NEW.contract_version LIKE 'oci-%')
    OR NEW.kind='signing_key_outcome'
    OR (NEW.kind='recovery_password_outcome' AND NOT COALESCE((
       NEW.contract_version='recovery-password-1'
       AND NEW.actor_subject='otm-worker:recovery-password'
       AND NEW.actor_snapshot='{"kind":"worker","subject":"recovery-password"}'::jsonb
       AND NEW.data->>'operation_id'=NEW.operation_id::text
       AND NEW.data->>'phase'='rotation'
       AND NEW.data->>'origin'='api_safety_hold'
       AND NEW.data->>'state'='unknown' AND NEW.data->>'effect'='unknown'
       AND NEW.data->>'safe_code'='RECOVERY_PASSWORD_UNKNOWN'
       AND NEW.data->'version'='null'::jsonb
       AND EXISTS (SELECT 1 FROM public.otm_credential h
         WHERE h.workspace_id=NEW.workspace_id AND h.id::text=NEW.data->>'credential_id'
           AND h.tenancy_id::text=NEW.data->>'tenancy_id'
           AND h.rotation_operation_id=NEW.operation_id AND h.state='unknown')), false));
 ELSIF TG_TABLE_NAME='otm_operation_step' THEN
  protected := NEW.command_kind IN ('oci_onboarding','signing_key','recovery_password')
    OR NEW.contract_version='oci-finalization-1';
  IF TG_OP='UPDATE' THEN protected := protected OR OLD.command_kind IN ('oci_onboarding','signing_key','recovery_password')
    OR OLD.contract_version='oci-finalization-1'; END IF;
  protected := protected OR NEW.command_kind='configuration_update'
    OR public.otm_is_oci_override_operation(NEW.workspace_id,NEW.operation_id);
  IF TG_OP='UPDATE' THEN
   protected := protected OR OLD.command_kind='configuration_update'
     OR public.otm_is_oci_override_operation(OLD.workspace_id,OLD.operation_id);
  END IF;
 ELSIF TG_TABLE_NAME='otm_tenancy' THEN
  protected := NEW.provider_mode='oci';
  IF TG_OP='UPDATE' THEN
   protected := protected OR OLD.provider_mode='oci';
   IF OLD.provider_mode='oci' AND NEW.provider_mode='oci'
      AND OLD.status='active' AND NEW.status='active'
      AND OLD.operation_id IS NULL AND NEW.operation_id IS NOT NULL
      AND public.otm_oci_override_transition(OLD,NEW)
   THEN protected := false; END IF;
  END IF;
 ELSIF TG_TABLE_NAME='otm_tenancy_membership' THEN
  SELECT provider_mode INTO mode FROM public.otm_tenancy
   WHERE workspace_id=NEW.workspace_id AND id=NEW.tenancy_id;
  protected := mode IS DISTINCT FROM 'simulated';
  IF TG_OP='UPDATE' THEN
   SELECT provider_mode INTO mode FROM public.otm_tenancy
    WHERE workspace_id=OLD.workspace_id AND id=OLD.tenancy_id;
   protected := protected OR mode IS DISTINCT FROM 'simulated';
  END IF;
 END IF;
 IF protected AND NOT pg_catalog.has_table_privilege(current_user,
     'public.otm_managed_object_binding','INSERT')
 THEN RAISE EXCEPTION 'OCI_WORKER_REQUIRED'; END IF;
 RETURN NEW;
END $$;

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
    IF public.otm_oci_override_transition(OLD,NEW) THEN RETURN NEW; END IF;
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
