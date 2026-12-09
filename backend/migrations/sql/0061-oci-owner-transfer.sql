-- Admit native membership and ownership changes through the guarded child reservation.
CREATE OR REPLACE FUNCTION public.otm_shared_member_intent(p_workspace text, p_operation uuid, p_tenancy uuid)
RETURNS jsonb LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT i.data->'intent' FROM public.otm_operation o
 JOIN public.audit_event i ON i.workspace_id=o.workspace_id AND i.operation_id=o.id
  AND i.id=o.current_intent_event_id AND i.intent_revision=o.current_intent_revision
  AND i.kind='operation_intent'
 JOIN public.otm_tenancy t ON t.workspace_id=o.workspace_id AND t.id=p_tenancy
 WHERE o.workspace_id=p_workspace AND o.id=p_operation AND o.kind='organization_action'
  AND t.provider_mode='oci' AND t.status='active'
  AND (
    (t.kind='shared'
     AND i.data->'intent'->>'oci_shared_member' IN ('workload-1','compartment-admin-2','consolidated-admin-3','consolidated-remove-1')
     AND i.data->'intent'->>'action'=CASE
      WHEN i.data->'intent'->>'oci_shared_member'='consolidated-remove-1' THEN 'remove_member'
      ELSE 'join_shared' END)
    OR (i.data->'intent'->>'oci_owner_transfer'='owner-transfer-1'
     AND i.data->'intent'->>'action'='transfer_owner'
     AND (i.data->'intent'->'associations'->0->>'former_owner_disposition'='remove'
       OR (t.kind='shared' AND i.data->'intent'->'associations'->0->>'former_owner_disposition'='keep_member')))
  )
  AND i.data->'intent'->>'pending_tenancy_id'=t.id::text
  AND i.data->'intent'->'target'->>'tenancy_ocid'=t.tenancy_ocid
  AND i.data->'intent'->>'home_region'=t.home_region
  AND i.data->'intent'->>'organization_id'=t.organization_id
  AND i.data->'intent'->>'parent_tenancy_ocid'=t.parent_tenancy_ocid
$$;

-- Release only on the matching worker-published association outcome.
CREATE OR REPLACE FUNCTION public.otm_shared_member_transition(old_row public.otm_tenancy, new_row public.otm_tenancy)
RETURNS boolean LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT COALESCE(new_row.updated_at>=old_row.updated_at
  AND (to_jsonb(new_row)-'operation_id'-'updated_at')=(to_jsonb(old_row)-'operation_id'-'updated_at')
  AND (
   (old_row.operation_id IS NULL AND new_row.operation_id IS NOT NULL AND EXISTS (
    SELECT 1 FROM public.otm_operation o
    JOIN public.org_person p ON p.workspace_id=o.workspace_id AND p.pending_operation_id=o.id
    WHERE o.workspace_id=old_row.workspace_id AND o.id=new_row.operation_id AND o.state='queued'
     AND p.id::text=public.otm_shared_member_intent(old_row.workspace_id,o.id,old_row.id)->'target'->>'person_id'
     AND (public.otm_shared_member_intent(old_row.workspace_id,o.id,old_row.id)->>'action'<>'transfer_owner'
      OR EXISTS (SELECT 1 FROM public.org_person recipient
       WHERE recipient.workspace_id=o.workspace_id AND recipient.pending_operation_id=o.id
        AND recipient.id::text=public.otm_shared_member_intent(old_row.workspace_id,o.id,old_row.id)->'associations'->0->>'recipient_person_id'))
   ))
   OR (old_row.operation_id IS NOT NULL AND new_row.operation_id IS NULL
    AND pg_catalog.has_table_privilege(current_user,'public.otm_managed_object_binding','INSERT')
    AND public.otm_shared_member_intent(old_row.workspace_id,old_row.operation_id,old_row.id) IS NOT NULL
    AND EXISTS (SELECT 1 FROM public.otm_operation o WHERE o.id=old_row.operation_id
     AND o.workspace_id=old_row.workspace_id AND (
      (o.state='failed' AND o.effect_knowledge='none' AND NOT EXISTS (
       SELECT 1 FROM public.otm_operation_step s WHERE s.workspace_id=o.workspace_id
        AND s.operation_id=o.id AND s.intent_revision=o.current_intent_revision))
      OR (o.state='succeeded' AND o.effect_knowledge='known' AND EXISTS (
       SELECT 1 FROM public.otm_tenancy_membership m WHERE m.workspace_id=o.workspace_id
        AND m.tenancy_id=old_row.id
        AND m.role=CASE WHEN public.otm_shared_member_intent(old_row.workspace_id,o.id,old_row.id)->>'action'='transfer_owner'
         THEN 'owner' ELSE 'member' END
        AND m.status=CASE WHEN public.otm_shared_member_intent(old_row.workspace_id,o.id,old_row.id)->>'action'='remove_member'
         THEN 'removed' ELSE 'active' END
        AND m.id::text=CASE WHEN public.otm_shared_member_intent(old_row.workspace_id,o.id,old_row.id)->>'action'='transfer_owner'
         THEN public.otm_shared_member_intent(old_row.workspace_id,o.id,old_row.id)->'associations'->0->>'new_association_id'
         ELSE public.otm_shared_member_intent(old_row.workspace_id,o.id,old_row.id)->>'pending_association_id' END))
     ))
   )
  ), false)
$$;

CREATE OR REPLACE FUNCTION public.otm_oci_worker_evidence_guard() RETURNS trigger LANGUAGE plpgsql
 SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE protected boolean := false; mode text;
BEGIN
 IF TG_TABLE_NAME='audit_event' THEN
  protected := (NEW.kind='organization_action_outcome' AND NEW.data->>'provider_mode'='oci')
    OR (NEW.kind='onboarding_outcome' AND NEW.contract_version LIKE 'oci-%')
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
      AND (public.otm_oci_override_transition(OLD,NEW) OR public.otm_shared_member_transition(OLD,NEW))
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

-- Only verified worker evidence can publish any of the three exact handoff row transitions.
CREATE OR REPLACE FUNCTION public.otm_owner_transfer_membership(
 previous public.otm_tenancy_membership, changed public.otm_tenancy_membership, insertion boolean)
RETURNS boolean LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT pg_catalog.has_table_privilege(current_user,'public.otm_managed_object_binding','INSERT')
 AND EXISTS (
  SELECT 1 FROM public.otm_tenancy t JOIN public.otm_operation o
   ON o.workspace_id=t.workspace_id AND o.id=t.operation_id
  JOIN public.otm_operation_step s ON s.workspace_id=o.workspace_id AND s.operation_id=o.id
   AND s.intent_revision=o.current_intent_revision AND s.intent_event_id=o.current_intent_event_id
  CROSS JOIN LATERAL public.otm_shared_member_intent(o.workspace_id,o.id,t.id) f(intent)
  CROSS JOIN LATERAL (SELECT f.intent->'associations'->0 AS plan) p
  JOIN public.org_person former ON former.workspace_id=o.workspace_id
   AND former.id::text=p.plan->>'person_id' AND former.pending_operation_id=o.id
  JOIN public.org_person recipient ON recipient.workspace_id=o.workspace_id
   AND recipient.id::text=p.plan->>'recipient_person_id' AND recipient.pending_operation_id=o.id
  WHERE t.workspace_id=changed.workspace_id AND t.id=changed.tenancy_id
   AND o.state='running' AND f.intent->>'oci_owner_transfer'='owner-transfer-1'
   AND p.plan->>'tenancy_revision'=t.revision::text
   AND s.step_key='apply_lifecycle' AND s.state='verified' AND s.effect_knowledge='known'
   AND s.last_outcome->>'safe_code'='OCI_OWNER_TRANSFER_VERIFIED'
   AND s.inputs->>'new_owner'=p.plan->>'new_association_id'
   AND s.inputs->>'root_policy' LIKE 'ocid1.policy.%'
   AND s.inputs->'group'->'ack'->>'kind'='group'
   AND s.inputs->'role'->'ack'->>'kind'='role'
   AND s.inputs->'group'->'ack'->'subject'=s.inputs->'recipient'->'ack'
   AND s.inputs->'role'->'ack'->'subject'=s.inputs->'recipient'->'ack'
   AND s.inputs->'recipient'->'ack'->'scope'->>'tenancy_ocid'=t.tenancy_ocid
   AND s.inputs->'recipient'->'ack'->'scope'->>'domain_ocid'=p.plan->>'recipient_domain_ocid'
   AND (p.plan->>'recipient_association_id' IS NULL OR
        (s.inputs->'policy'->>'ack' LIKE 'ocid1.policy.%'
         AND p.plan->>'recipient_user_ocid'=s.inputs->'recipient'->'ack'->>'user_ocid'
         AND p.plan->>'recipient_scim_id'=s.inputs->'recipient'->'ack'->>'scim_id'))
   AND changed.updated_at=s.verified_at AND changed.operation_id IS NULL AND changed.imported_access IS NULL
   AND (
    (insertion AND changed.id::text=p.plan->>'new_association_id'
      AND changed.person_id=recipient.id AND changed.user_ocid=s.inputs->'recipient'->'ack'->>'user_ocid'
      AND changed.role='owner' AND changed.status='active' AND changed.compartment_ocid=t.tenancy_ocid
      AND changed.parent_compartment_ocid IS NULL AND changed.created_at=o.accepted_at
      AND NOT changed.cleanup_required AND changed.revision=1)
    OR (NOT insertion AND previous.status='active' AND previous.operation_id IS NULL
      AND changed.revision=previous.revision+1
      AND (to_jsonb(changed)-'status'-'role'-'revision'-'cleanup_required'-'updated_at') =
          (to_jsonb(previous)-'status'-'role'-'revision'-'cleanup_required'-'updated_at')
      AND (
       (previous.id::text=p.plan->>'id' AND previous.role='owner'
        AND previous.person_id=former.id AND previous.user_ocid=p.plan->>'user_ocid'
        AND (
         (p.plan->>'former_owner_disposition'='keep_member' AND changed.role='member'
          AND changed.status='active' AND NOT changed.cleanup_required AND s.inputs->>'kept_owner'=previous.id::text)
         OR (p.plan->>'former_owner_disposition'='remove' AND changed.role='owner'
          AND changed.status='removed' AND changed.cleanup_required
          AND s.inputs->'former_group'->>'ack' LIKE 'ocid1.groupmembership.%'
          AND s.inputs->'former_role'->>'ack' ~ '^[a-f0-9]{32}$'
          AND s.inputs->'outgoing'->>'ack' ~ '^[a-f0-9]{32}$')))
       OR (previous.id::text=p.plan->>'recipient_association_id' AND previous.role='member'
        AND previous.person_id=recipient.id AND previous.user_ocid=p.plan->>'recipient_user_ocid'
        AND previous.compartment_ocid=p.plan->>'recipient_compartment_ocid'
        AND changed.role='member' AND changed.status='removed' AND NOT changed.cleanup_required)
      ))
   )
 )
$$;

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
 IF public.otm_owner_transfer_membership(OLD, NEW, TG_OP='INSERT') THEN RETURN NEW; END IF;
 -- A shared member becomes active only with the exact independent worker readback.
 IF TG_OP='INSERT' AND NEW.role='member' AND NEW.status='active' AND NEW.operation_id IS NULL
  AND NEW.imported_access IS NULL AND NEW.cleanup_required IS FALSE AND NEW.revision=1
  AND pg_catalog.has_table_privilege(current_user,'public.otm_managed_object_binding','INSERT')
  AND EXISTS (
   SELECT 1 FROM public.otm_tenancy t JOIN public.otm_operation o
    ON o.workspace_id=t.workspace_id AND o.id=t.operation_id
   JOIN public.otm_operation_step s ON s.workspace_id=o.workspace_id AND s.operation_id=o.id
    AND s.intent_revision=o.current_intent_revision AND s.intent_event_id=o.current_intent_event_id
   CROSS JOIN LATERAL public.otm_shared_member_intent(o.workspace_id,o.id,t.id) AS f(intent)
   WHERE t.workspace_id=NEW.workspace_id AND t.id=NEW.tenancy_id AND o.state='running'
    AND f.intent->>'action'='join_shared'
    AND s.step_key='apply_lifecycle' AND s.state='verified' AND s.effect_knowledge='known'
    AND s.inputs->'policy'->>'ack' LIKE 'ocid1.policy.%'
    AND NEW.id::text=f.intent->>'pending_association_id'
    AND NEW.person_id::text=f.intent->'target'->>'person_id'
    AND NEW.id::text=s.inputs->'binding'->>'association_id'
    AND NEW.user_ocid=s.inputs->'binding'->>'user_ocid'
    AND NEW.user_ocid=s.inputs->'user'->'ack'->>'user_ocid'
    AND NEW.compartment_ocid=s.inputs->'binding'->>'compartment_ocid'
    AND NEW.compartment_ocid=COALESCE(f.intent->>'existing_compartment_ocid',s.inputs->'compartment'->>'ack')
    AND NEW.parent_compartment_ocid IS NOT DISTINCT FROM s.inputs->'binding'->>'parent_compartment_ocid'
    AND NEW.compartment_name=s.inputs->'binding'->>'compartment_name'
    AND NEW.created_at=o.accepted_at AND NEW.updated_at=s.verified_at
  ) THEN RETURN NEW; END IF;
 -- Retirement changes only status/cleanup metadata on the exact existing member.
 IF TG_OP='UPDATE' AND OLD.role='member' AND OLD.status='active' AND NEW.status='removed'
  AND OLD.operation_id IS NULL AND NEW.operation_id IS NULL
  AND OLD.imported_access IS NULL AND NEW.cleanup_required IS TRUE AND NEW.revision=OLD.revision+1
  AND (to_jsonb(NEW)-'status'-'cleanup_required'-'revision'-'updated_at') =
      (to_jsonb(OLD)-'status'-'cleanup_required'-'revision'-'updated_at')
  AND pg_catalog.has_table_privilege(current_user,'public.otm_managed_object_binding','INSERT')
  AND EXISTS (
   SELECT 1 FROM public.otm_tenancy t JOIN public.otm_operation o
    ON o.workspace_id=t.workspace_id AND o.id=t.operation_id
   JOIN public.otm_operation_step s ON s.workspace_id=o.workspace_id AND s.operation_id=o.id
    AND s.intent_revision=o.current_intent_revision AND s.intent_event_id=o.current_intent_event_id
   CROSS JOIN LATERAL public.otm_shared_member_intent(o.workspace_id,o.id,t.id) AS f(intent)
   JOIN public.otm_operation origin ON origin.workspace_id=o.workspace_id
    AND origin.id::text=f.intent->>'oci_member_enrollment_operation' AND origin.state='succeeded'
   JOIN public.otm_operation_step enrolled ON enrolled.workspace_id=origin.workspace_id
    AND enrolled.operation_id=origin.id AND enrolled.intent_event_id=origin.current_intent_event_id
    AND enrolled.intent_revision=origin.current_intent_revision AND enrolled.step_key='apply_lifecycle'
    AND enrolled.state='verified' AND enrolled.effect_knowledge='known'
   WHERE t.workspace_id=OLD.workspace_id AND t.id=OLD.tenancy_id AND o.state='running'
    AND f.intent->>'oci_shared_member'='consolidated-remove-1'
    AND f.intent->>'pending_association_id'=OLD.id::text
    AND f.intent->'target'->>'person_id'=OLD.person_id::text
    AND f.intent->'associations'->0->>'user_ocid'=OLD.user_ocid
    AND f.intent->'associations'->0->>'compartment_ocid'=OLD.compartment_ocid
    AND enrolled.inputs->'binding'->>'association_id'=OLD.id::text
    AND enrolled.inputs->'binding'->>'user_ocid'=OLD.user_ocid
    AND enrolled.inputs->'binding'->>'compartment_ocid'=OLD.compartment_ocid
    AND s.step_key='apply_lifecycle' AND s.state='verified' AND s.effect_knowledge='known'
    AND s.inputs->'policy'->>'ack' LIKE 'ocid1.policy.%'
    AND s.inputs->'user'->>'ack'=enrolled.inputs->'user'->'ack'->>'scim_id'
    AND s.inputs->>'removed'=OLD.id::text AND NEW.updated_at=s.verified_at
  ) THEN RETURN NEW; END IF;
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
