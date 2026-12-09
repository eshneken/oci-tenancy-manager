-- Only a sealed, exact recovery-network repair can reserve a live child through the API.
-- Worker completion can release that reservation after recording a determinate outcome.
CREATE FUNCTION public.otm_oci_recovery_network_transition(old_row public.otm_tenancy, new_row public.otm_tenancy)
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
    AND e.data->'recovery_console'->'result'->>'state'='drift'
    AND e.data->'recovery_console'->'result'->>'mfa_exemption'='verified'
    AND e.data->'recovery_console'->'result'->>'network_boundary'='drift'
    AND e.data->'recovery_console'->'result'->>'observed_fingerprint'=frozen->>'observed_fingerprint'
    AND NOT EXISTS(SELECT 1 FROM public.otm_user_presence_check newer
     WHERE newer.workspace_id=q.workspace_id AND newer.tenancy_id=q.tenancy_id
      AND newer.acquisition_sequence>q.acquisition_sequence)
  );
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

-- Retain existing registry and worker-only guards for every other transition.
CREATE OR REPLACE FUNCTION public.otm_oci_pending_registry_guard() RETURNS trigger LANGUAGE plpgsql
 SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE frozen jsonb; child jsonb;
BEGIN
 IF TG_OP='UPDATE' AND public.otm_termination_tenancy_transition(OLD,NEW) THEN RETURN NEW; END IF;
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
    IF public.otm_oci_override_transition(OLD,NEW) OR public.otm_shared_member_transition(OLD,NEW)
      OR public.otm_oci_recovery_network_transition(OLD,NEW)
    THEN RETURN NEW; END IF;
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

CREATE OR REPLACE FUNCTION public.otm_oci_worker_evidence_guard() RETURNS trigger LANGUAGE plpgsql
 SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE protected boolean := false; mode text;
BEGIN
 IF TG_TABLE_NAME='audit_event' THEN
  protected := (NEW.kind='organization_action_outcome' AND NEW.data->>'provider_mode'='oci')
    OR (NEW.kind='onboarding_outcome' AND NEW.contract_version LIKE 'oci-%')
    OR NEW.kind='signing_key_outcome'
    OR (NEW.kind='recovery_network_outcome' AND NEW.data->'snapshot'->>'provider_mode'='oci')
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
  protected := protected OR (NEW.command_kind='organization_action' AND NOT EXISTS (
    SELECT 1 FROM public.audit_event i WHERE i.workspace_id=NEW.workspace_id
     AND i.operation_id=NEW.operation_id AND i.id=NEW.intent_event_id
     AND i.intent_revision=NEW.intent_revision AND i.kind='operation_intent'
     AND COALESCE(i.data->'intent'->>'oci_shared_member','') NOT IN ('workload-1','compartment-admin-2','consolidated-admin-3','consolidated-remove-1')
     AND COALESCE(i.data->'intent'->>'oci_owner_transfer','')<>'owner-transfer-1'
   ));
   IF TG_OP='UPDATE' THEN
    protected := protected OR EXISTS (
     SELECT 1 FROM public.audit_event i WHERE i.workspace_id=OLD.workspace_id
      AND i.operation_id=OLD.operation_id AND i.id=OLD.intent_event_id
      AND (i.data->'intent'->>'oci_shared_member' IN ('workload-1','compartment-admin-2','consolidated-admin-3','consolidated-remove-1')
       OR i.data->'intent'->>'oci_owner_transfer'='owner-transfer-1')
    );
   END IF;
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
      AND (public.otm_oci_override_transition(OLD,NEW) OR public.otm_shared_member_transition(OLD,NEW)
       OR public.otm_oci_recovery_network_transition(OLD,NEW))
   THEN protected := false; END IF;
   IF OLD.status='active' AND NEW.status='terminating'
      AND public.otm_termination_tenancy_transition(OLD,NEW)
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
   IF OLD.status='active' AND NEW.status='removing'
      AND public.otm_termination_membership_transition(OLD,NEW)
   THEN protected := false; END IF;
  END IF;
 END IF;
 IF protected AND NOT pg_catalog.has_table_privilege(current_user,
     'public.otm_managed_object_binding','INSERT')
 THEN RAISE EXCEPTION 'OCI_WORKER_REQUIRED'; END IF;
 RETURN NEW;
END $$;
