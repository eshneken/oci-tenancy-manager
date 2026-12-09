-- Extend the existing step and retirement boundaries for one exact OCI termination.
ALTER TABLE public.otm_operation_step DROP CONSTRAINT ck_inspection_step_kind;
ALTER TABLE public.otm_operation_step ADD CONSTRAINT ck_inspection_step_kind CHECK ((step_key='inspect_target' AND command_kind='inspect_tenancy') OR (command_kind='organization_action' AND (step_key='apply_lifecycle' OR step_key ~ '^(remove_member_groups|delete_member_user):[0-9a-f-]{36}$')) OR (command_kind='oci_onboarding' AND (step_key IN ('oci:create_child','oci:terminate_tenancy','oci:prepare_bootstrap','oci:prepare_automation','oci:prepare_recovery','oci:observe_child','oci:verify_handoff') OR step_key ~ '^oci:(user:(automation|recovery|owner)|access:(automation|recovery|owner):(group|role|key)|baseline:[a-f0-9]{64}|verify_recovery|set_recovery_password|retire:(bootstrap_key|bootstrap_user|activation_user|bootstrap_secret)|console:(group|group_ownership|perimeter|subject|network|allow_conditions|deny_conditions|allow|deny|policy))$')) OR (command_kind='onboarding' AND step_key IN ('handoff','inspect_bootstrap','establish_automation','verify_automation','configure_required','verify_required','retire_temporary','configure_baseline','verify_configured_access','capture_required_users','prepare_automation_signer','prepare_recovery_password')) OR (command_kind='configuration_update' AND step_key ~ '^configuration:[0-9a-f-]{36}$') OR (command_kind='configuration_check' AND step_key ~ '^configuration_check:[0-9a-f-]{36}$') OR (command_kind='cost_collection' AND step_key ~ '^cost:[0-9a-f-]{36}$') OR (command_kind='required_user_check' AND step_key ~ '^required_users:[0-9a-f-]{36}$') OR (command_kind='recovery_network_repair' AND step_key ~ '^recovery_network:[0-9a-f-]{36}$') OR (command_kind='recovery_password' AND step_key ~ '^recovery_password:[0-9a-f-]{36}$') OR (command_kind='signing_key' AND step_key ~ '^signing_key:[0-9a-f-]{36}$'));

-- Bind native deletion to the exact accepted command and successful OCI creation.
CREATE FUNCTION public.otm_termination_intent(w text, t uuid, o_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT e.data->'intent' FROM public.otm_tenancy child
 JOIN public.otm_operation o ON o.workspace_id=child.workspace_id AND o.id=o_id
 JOIN public.audit_event e ON e.workspace_id=o.workspace_id AND e.operation_id=o.id
  AND e.id=o.current_intent_event_id AND e.intent_revision=o.current_intent_revision
  AND e.kind='operation_intent'
 JOIN public.otm_operation source ON source.workspace_id=o.workspace_id
  AND source.id::text=e.data->'intent'->>'oci_termination_source' AND source.state='succeeded'
 JOIN public.otm_operation_step cs ON cs.workspace_id=source.workspace_id
  AND cs.operation_id=source.id AND cs.intent_revision=source.current_intent_revision
  AND cs.intent_event_id=source.current_intent_event_id
  AND cs.step_key='oci:create_child' AND cs.state='verified' AND cs.effect_knowledge='known'
 JOIN public.audit_event ce ON ce.workspace_id=cs.workspace_id AND ce.operation_id=cs.operation_id
  AND ce.id=cs.evidence_event_id AND ce.data=cs.last_outcome
  AND ce.kind='onboarding_outcome' AND ce.contract_version='oci-creation-1'
  AND ce.actor_subject='otm-worker:oci-onboarding'
 WHERE child.workspace_id=w AND child.id=t AND child.provider_mode='oci' AND child.origin='create'
  AND o.kind='organization_action'
  AND e.data->'intent'->>'action'='delete_tenancy'
  AND e.data->'intent'->>'whole_tenancy_deletion'='true'
  AND e.data->'intent'->>'pending_tenancy_id'=child.id::text
  AND e.data->'intent'->>'parent_tenancy_ocid'=child.parent_tenancy_ocid
  AND e.data->'intent'->>'organization_id'=child.organization_id
  AND e.data->'intent'->'target'->>'tenancy_ocid'=child.tenancy_ocid
  AND ce.data->>'safe_code'='OCI_CREATE_VERIFIED'
  AND ce.data->'child'->>'tenancy_ocid'=child.tenancy_ocid
  AND ce.data->'child'->>'parent_tenancy_ocid'=child.parent_tenancy_ocid
  AND ce.data->'child'->>'organization_id'=child.organization_id
$$;

-- Registry retirement uses a protected worker receipt tied to the exact attempt and target.
CREATE FUNCTION public.otm_termination_verified(w text, t uuid, o_id uuid)
RETURNS timestamptz LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT s.verified_at FROM public.otm_operation o
 JOIN public.otm_tenancy child ON child.workspace_id=o.workspace_id AND child.id=t
  AND child.operation_id=o.id AND child.status='terminating'
 JOIN public.otm_operation_step s ON s.workspace_id=o.workspace_id AND s.operation_id=o.id
  AND s.intent_revision=o.current_intent_revision AND s.intent_event_id=o.current_intent_event_id
  AND s.command_kind='oci_onboarding' AND s.step_key='oci:terminate_tenancy'
  AND s.contract_version='oci-termination-1' AND s.state='verified' AND s.effect_knowledge='known'
 JOIN public.audit_event e ON e.workspace_id=s.workspace_id AND e.operation_id=s.operation_id
  AND e.id=s.evidence_event_id AND e.data=s.last_outcome AND e.kind='onboarding_outcome'
  AND e.contract_version='oci-termination-1' AND e.actor_subject='otm-worker:oci-onboarding'
 WHERE o.workspace_id=w AND o.id=o_id AND o.state='running'
  AND pg_catalog.has_table_privilege(current_user,'public.otm_managed_object_binding','INSERT')
  AND public.otm_termination_intent(w,t,o_id) IS NOT NULL
  AND e.data->>'safe_code'='OCI_TERMINATION_INITIATED'
  AND e.data->'receipt'->'target'->>'operation_id'=o.id::text
  AND e.data->'receipt'->'target'->>'child_tenancy_ocid'=child.tenancy_ocid
  AND e.data->'receipt'->'target'->>'parent_tenancy_ocid'=child.parent_tenancy_ocid
  AND e.data->'receipt'->'target'->>'organization_id'=child.organization_id
$$;

-- A known-unsent attempt can release its reservations, never an uncertain one.
CREATE FUNCTION public.otm_termination_unsent(w text, t uuid, o_id uuid)
RETURNS boolean LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT pg_catalog.has_table_privilege(current_user,'public.otm_managed_object_binding','INSERT')
 AND public.otm_termination_intent(w,t,o_id) IS NOT NULL
 AND EXISTS (
  SELECT 1 FROM public.otm_operation o JOIN public.otm_operation_step s
   ON s.workspace_id=o.workspace_id AND s.operation_id=o.id
   AND s.intent_revision=o.current_intent_revision AND s.intent_event_id=o.current_intent_event_id
   AND s.step_key='oci:terminate_tenancy' AND s.command_kind='oci_onboarding'
  WHERE o.workspace_id=w AND o.id=o_id AND o.state='running'
   AND o.effect_knowledge='none' AND s.effect_knowledge='none'
   AND s.evidence_event_id IS NULL AND s.state='needs_attention'
 )
$$;

-- API writes can only reserve the exact child. Publication and known-unsent release require worker proof.
CREATE FUNCTION public.otm_termination_tenancy_transition(
 previous public.otm_tenancy, changed public.otm_tenancy)
RETURNS boolean LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT CASE
  WHEN previous.provider_mode<>'oci' OR changed.provider_mode<>'oci' THEN false
  WHEN previous.status='active' AND changed.status='terminating'
   AND previous.operation_id IS NULL AND changed.operation_id=changed.last_operation_id
   AND (to_jsonb(changed)-'status'-'operation_id'-'last_operation_id'-'updated_at')
     = (to_jsonb(previous)-'status'-'operation_id'-'last_operation_id'-'updated_at')
   THEN public.otm_termination_intent(previous.workspace_id,previous.id,changed.operation_id)
     IS NOT NULL AND EXISTS(SELECT 1 FROM public.otm_operation o
      WHERE o.workspace_id=previous.workspace_id AND o.id=changed.operation_id AND o.state='queued'
       AND o.effect_knowledge='none')
  WHEN previous.status='terminating' AND changed.status='terminated'
   AND changed.operation_id IS NULL AND changed.revision=previous.revision+1
   AND (to_jsonb(changed)-'status'-'operation_id'-'updated_at'-'verified_at'-'revision')
     = (to_jsonb(previous)-'status'-'operation_id'-'updated_at'-'verified_at'-'revision')
   THEN changed.updated_at=changed.verified_at
    AND changed.verified_at=public.otm_termination_verified(previous.workspace_id,previous.id,previous.operation_id)
    AND NOT EXISTS(SELECT 1 FROM public.otm_tenancy_membership m
     WHERE m.workspace_id=previous.workspace_id AND m.tenancy_id=previous.id
      AND m.status IN ('pending','active','removing'))
  WHEN previous.status='terminating' AND changed.status='active' AND changed.operation_id IS NULL
   AND (to_jsonb(changed)-'status'-'operation_id')=(to_jsonb(previous)-'status'-'operation_id')
   THEN public.otm_termination_unsent(previous.workspace_id,previous.id,previous.operation_id)
  ELSE false END
$$;

-- Restrict each member transition to the full frozen deletion plan for this exact child.
CREATE FUNCTION public.otm_termination_membership_transition(
 previous public.otm_tenancy_membership, changed public.otm_tenancy_membership)
RETURNS boolean LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT EXISTS(
  SELECT 1 FROM public.otm_tenancy t
  CROSS JOIN LATERAL jsonb_array_elements(public.otm_termination_intent(
   t.workspace_id,t.id,COALESCE(previous.operation_id,changed.operation_id))->'associations') a
  WHERE t.workspace_id=previous.workspace_id AND t.id=previous.tenancy_id
   AND t.provider_mode='oci' AND t.last_operation_id=COALESCE(previous.operation_id,changed.operation_id)
   AND a->>'id'=previous.id::text AND a->>'person_id'=previous.person_id::text
   AND a->>'tenancy_id'=t.id::text AND a->>'role'=previous.role AND a->>'action'='delete'
   AND a->>'tenancy_ocid'=t.tenancy_ocid AND a->>'parent_tenancy_ocid'=t.parent_tenancy_ocid
   AND a->>'user_ocid' IS NOT DISTINCT FROM previous.user_ocid
   AND a->>'compartment_ocid' IS NOT DISTINCT FROM previous.compartment_ocid
   AND CASE
   WHEN previous.status='active' AND changed.status='removing'
    AND previous.operation_id IS NULL AND t.operation_id=changed.operation_id
    AND t.status='terminating'
    AND (to_jsonb(changed)-'status'-'operation_id'-'updated_at')
      = (to_jsonb(previous)-'status'-'operation_id'-'updated_at')
   THEN EXISTS(SELECT 1 FROM public.otm_operation o WHERE o.workspace_id=t.workspace_id
     AND o.id=t.operation_id AND o.state='queued' AND o.effect_knowledge='none')
   WHEN previous.status='removing' AND changed.status='removed'
    AND changed.operation_id IS NULL AND changed.cleanup_required IS FALSE
    AND changed.revision=previous.revision+1
    AND (to_jsonb(changed)-'status'-'operation_id'-'updated_at'-'cleanup_required'-'revision')
      = (to_jsonb(previous)-'status'-'operation_id'-'updated_at'-'cleanup_required'-'revision')
   THEN changed.updated_at=public.otm_termination_verified(t.workspace_id,t.id,previous.operation_id)
   WHEN previous.status='removing' AND changed.status='active' AND changed.operation_id IS NULL
    AND (to_jsonb(changed)-'status'-'operation_id')=(to_jsonb(previous)-'status'-'operation_id')
   THEN public.otm_termination_unsent(t.workspace_id,t.id,previous.operation_id)
   ELSE false END
 )
$$;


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
    IF public.otm_oci_override_transition(OLD,NEW) OR public.otm_shared_member_transition(OLD,NEW) THEN RETURN NEW; END IF;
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

CREATE OR REPLACE FUNCTION public.otm_oci_pending_owner_guard() RETURNS trigger LANGUAGE plpgsql
 SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE mode text;
BEGIN
 IF TG_OP='UPDATE' AND public.otm_termination_membership_transition(OLD,NEW) THEN RETURN NEW; END IF;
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
 -- A kept former owner has no scoped policy statement. Require protected Keep and retirement receipts.
 IF TG_OP='UPDATE' AND OLD.role='member' AND OLD.status='active' AND NEW.status='removed'
  AND OLD.operation_id IS NULL AND NEW.operation_id IS NULL AND OLD.imported_access IS NULL
  AND NEW.cleanup_required IS TRUE AND NEW.revision=OLD.revision+1
  AND (to_jsonb(NEW)-'status'-'cleanup_required'-'revision'-'updated_at') =
      (to_jsonb(OLD)-'status'-'cleanup_required'-'revision'-'updated_at')
  AND pg_catalog.has_table_privilege(current_user,'public.otm_managed_object_binding','INSERT')
  AND EXISTS (
   SELECT 1 FROM public.otm_tenancy t JOIN public.otm_operation o
    ON o.workspace_id=t.workspace_id AND o.id=t.operation_id
   JOIN public.otm_operation_step s ON s.workspace_id=o.workspace_id AND s.operation_id=o.id
    AND s.intent_revision=o.current_intent_revision AND s.intent_event_id=o.current_intent_event_id
   CROSS JOIN LATERAL public.otm_shared_member_intent(o.workspace_id,o.id,t.id) f(intent)
   WHERE t.workspace_id=OLD.workspace_id AND t.id=OLD.tenancy_id AND o.state='running'
    AND f.intent->>'oci_shared_member'='consolidated-remove-1'
    AND f.intent->>'oci_retained_member_removal'='true'
    AND f.intent->>'pending_association_id'=OLD.id::text
    AND f.intent->'target'->>'person_id'=OLD.person_id::text
    AND f.intent->'associations'->0->>'user_ocid'=OLD.user_ocid
    AND OLD.compartment_ocid IS NOT DISTINCT FROM f.intent->'associations'->0->>'compartment_ocid'
    AND s.step_key='apply_lifecycle' AND s.state='verified' AND s.effect_knowledge='known'
    AND s.last_outcome->>'safe_code'='OCI_SHARED_MEMBER_VERIFIED'
    AND s.inputs->>'removed'=OLD.id::text AND NEW.updated_at=s.verified_at
    AND s.inputs->'former_group'->>'ack' LIKE 'ocid1.groupmembership.%'
    AND s.inputs->'former_role'->>'ack' ~ '^[a-f0-9]{32}$'
    AND s.inputs->'outgoing'->>'ack' ~ '^[a-f0-9]{32}$'
    AND EXISTS (
     SELECT 1 FROM public.otm_operation kept
     JOIN public.otm_operation_step step ON step.workspace_id=kept.workspace_id
      AND step.operation_id=kept.id AND step.intent_revision=kept.current_intent_revision
      AND step.intent_event_id=kept.current_intent_event_id
     JOIN public.audit_event accepted ON accepted.id=kept.current_intent_event_id
      AND accepted.workspace_id=kept.workspace_id AND accepted.operation_id=kept.id
      AND accepted.kind='operation_intent'
     WHERE kept.workspace_id=t.workspace_id AND kept.kind='organization_action' AND kept.state='succeeded'
      AND step.step_key='apply_lifecycle' AND step.state='verified' AND step.effect_knowledge='known'
      AND step.last_outcome->>'safe_code'='OCI_OWNER_TRANSFER_VERIFIED'
      AND step.inputs->>'kept_owner'=OLD.id::text
      AND accepted.data->'intent'->>'oci_owner_transfer'='owner-transfer-1'
      AND accepted.data->'intent'->>'pending_tenancy_id'=t.id::text
      AND accepted.data->'intent'->'associations'->0->>'former_owner_disposition'='keep_member'
      AND accepted.data->'intent'->'associations'->0->>'id'=OLD.id::text
      AND accepted.data->'intent'->'associations'->0->>'person_id'=OLD.person_id::text
      AND accepted.data->'intent'->'associations'->0->>'user_ocid'=OLD.user_ocid
    )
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
