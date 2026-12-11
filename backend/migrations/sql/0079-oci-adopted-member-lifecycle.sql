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
        (((s.inputs->'policy'->>'ack' LIKE 'ocid1.policy.%'
          AND COALESCE(p.plan->>'recipient_retained_owner','false')='false')
         OR (p.plan->'recipient_imported_access' IS NOT NULL
           AND s.inputs->'recipient'->'ack'->>'adopted'='true'
           AND p.plan->'recipient_imported_access'->'identity'->>'user_ocid'=p.plan->>'recipient_user_ocid'
           AND p.plan->'recipient_imported_access'->'identity'->>'scim_id'=p.plan->>'recipient_scim_id'
           AND p.plan->'recipient_imported_access'->>'domain_ocid'=p.plan->>'recipient_domain_ocid')
         OR (p.plan->>'recipient_retained_owner'='true' AND EXISTS (
          SELECT 1 FROM public.otm_operation kept
          JOIN public.otm_operation_step step ON step.workspace_id=kept.workspace_id
           AND step.operation_id=kept.id AND step.intent_revision=kept.current_intent_revision
           AND step.intent_event_id=kept.current_intent_event_id
          JOIN public.audit_event accepted ON accepted.id=kept.current_intent_event_id
           AND accepted.workspace_id=kept.workspace_id AND accepted.operation_id=kept.id
           AND accepted.kind='operation_intent'
          WHERE kept.workspace_id=o.workspace_id AND kept.kind='organization_action'
           AND kept.state='succeeded' AND step.step_key='apply_lifecycle' AND step.state='verified'
           AND step.effect_knowledge='known' AND step.last_outcome->>'safe_code'='OCI_OWNER_TRANSFER_VERIFIED'
           AND step.inputs->>'kept_owner'=p.plan->>'recipient_association_id'
           AND accepted.data->'intent'->>'oci_owner_transfer'='owner-transfer-1'
           AND accepted.data->'intent'->>'pending_tenancy_id'=t.id::text
           AND accepted.data->'intent'->'associations'->0->>'former_owner_disposition'='keep_member'
           AND accepted.data->'intent'->'associations'->0->>'id'=p.plan->>'recipient_association_id'
           AND accepted.data->'intent'->'associations'->0->>'person_id'=recipient.id::text
           AND accepted.data->'intent'->'associations'->0->>'user_ocid'=p.plan->>'recipient_user_ocid'
          )))
         AND p.plan->>'recipient_user_ocid'=s.inputs->'recipient'->'ack'->>'user_ocid'
         AND p.plan->>'recipient_scim_id'=s.inputs->'recipient'->'ack'->>'scim_id'))
   AND changed.updated_at=s.verified_at AND changed.operation_id IS NULL
   AND (
    (insertion AND changed.id::text=p.plan->>'new_association_id'
      AND changed.imported_access IS NOT DISTINCT FROM p.plan->'recipient_imported_access'
      AND (p.plan->'recipient_imported_access' IS NULL OR EXISTS (
       SELECT 1 FROM public.otm_tenancy_membership bound
       WHERE bound.workspace_id=o.workspace_id AND bound.tenancy_id=t.id
        AND bound.id::text=p.plan->>'recipient_association_id'
        AND bound.person_id=recipient.id AND bound.user_ocid=changed.user_ocid
        AND bound.role='member' AND bound.status='removed'
        AND bound.imported_access=p.plan->'recipient_imported_access'
        AND bound.updated_at=s.verified_at))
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
        AND previous.imported_access IS NOT DISTINCT FROM p.plan->'imported_access'
        AND (
         (p.plan->>'former_owner_disposition'='keep_member' AND changed.role='member'
          AND changed.status='active' AND NOT changed.cleanup_required AND s.inputs->>'kept_owner'=previous.id::text)
         OR (p.plan->>'former_owner_disposition'='remove' AND changed.role='owner'
          AND changed.status='removed' AND changed.cleanup_required
          AND ((previous.imported_access IS NULL
            AND s.inputs->'former_group'->>'ack' LIKE 'ocid1.groupmembership.%'
            AND s.inputs->'former_role'->>'ack' ~ '^[a-f0-9]{32}$'
            AND s.inputs->'outgoing'->>'ack' ~ '^[a-f0-9]{32}$')
           OR (previous.imported_access IS NOT NULL
            AND s.inputs->'outgoing'->>'ack'=previous.imported_access->'identity'->>'scim_id')))))
       OR (previous.id::text=p.plan->>'recipient_association_id' AND previous.role='member'
        AND previous.person_id=recipient.id AND previous.user_ocid=p.plan->>'recipient_user_ocid'
        AND previous.compartment_ocid IS NOT DISTINCT FROM p.plan->>'recipient_compartment_ocid'
        AND previous.imported_access IS NOT DISTINCT FROM p.plan->'recipient_imported_access'
        AND changed.role='member' AND changed.status='removed' AND NOT changed.cleanup_required)
      ))
   )
 )
$$;


CREATE OR REPLACE FUNCTION public.otm_oci_pending_owner_guard() RETURNS trigger LANGUAGE plpgsql
 SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE mode text; adopted jsonb; manifest jsonb;
BEGIN
 IF TG_OP='UPDATE' AND public.otm_termination_membership_transition(OLD,NEW) THEN RETURN NEW; END IF;
 DECLARE proof jsonb;
 BEGIN
  IF TG_OP='UPDATE' AND OLD.status='pending' AND NEW.status='active' AND EXISTS(
   SELECT 1 FROM public.otm_tenancy t WHERE t.workspace_id=OLD.workspace_id AND t.id=OLD.tenancy_id AND t.provider_mode='oci') THEN
   proof:=public.otm_oci_completion_source(OLD.workspace_id,OLD.tenancy_id,OLD.operation_id);
   IF OLD.imported_access IS NOT NULL THEN
    IF (to_jsonb(NEW)-'status'-'operation_id'-'updated_at'-'revision') IS DISTINCT FROM
       (to_jsonb(OLD)-'status'-'operation_id'-'updated_at'-'revision')
     OR NEW.operation_id IS NOT NULL OR NEW.revision<>OLD.revision+1 OR NEW.updated_at<OLD.updated_at
     OR NEW.updated_at IS DISTINCT FROM (proof->'completion'->>'checked_at')::timestamptz
     OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements(proof->'import_manifest'->'members') AS m
      WHERE m->>'association_id'=OLD.id::text AND m->>'person_id'=OLD.person_id::text
       AND m->'access'=OLD.imported_access
       AND OLD.role=CASE WHEN OLD.id::text=proof->'intent'->>'pending_association_id'
         THEN 'owner' ELSE 'member' END)
    THEN RAISE EXCEPTION 'OCI_IMPORT_MEMBER_COMPLETION_REQUIRED'; END IF;
    RETURN NEW;
   END IF;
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
 -- An adopted user's verified cascade changes only the exact active association.
 IF TG_OP='UPDATE' AND OLD.role='member' AND OLD.status='active' AND NEW.status='removed'
  AND OLD.operation_id IS NULL AND NEW.operation_id IS NULL AND OLD.imported_access IS NOT NULL
  AND NEW.cleanup_required IS TRUE AND NEW.revision=OLD.revision+1
  AND (to_jsonb(NEW)-'status'-'cleanup_required'-'revision'-'updated_at') =
      (to_jsonb(OLD)-'status'-'cleanup_required'-'revision'-'updated_at')
  AND pg_catalog.has_table_privilege(current_user,'public.otm_managed_object_binding','INSERT')
  AND EXISTS (
   SELECT 1 FROM public.otm_tenancy t JOIN public.otm_operation o
    ON o.workspace_id=t.workspace_id AND o.id=t.operation_id
   JOIN public.otm_operation_step s ON s.workspace_id=o.workspace_id AND s.operation_id=o.id
    AND s.intent_revision=o.current_intent_revision AND s.intent_event_id=o.current_intent_event_id
   CROSS JOIN LATERAL public.otm_shared_member_intent(o.workspace_id,o.id,t.id) AS f(intent)
   WHERE t.workspace_id=OLD.workspace_id AND t.id=OLD.tenancy_id AND o.state='running'
    AND f.intent->>'oci_shared_member'='consolidated-remove-1'
    AND f.intent->>'pending_association_id'=OLD.id::text
    AND f.intent->'target'->>'person_id'=OLD.person_id::text
    AND f.intent->'associations'->0->>'tenancy_revision'=t.revision::text
    AND f.intent->'associations'->0->>'user_ocid'=OLD.user_ocid
    AND f.intent->'associations'->0->'imported_access'=OLD.imported_access
    AND s.step_key='apply_lifecycle' AND s.state='verified' AND s.effect_knowledge='known'
    AND s.last_outcome->>'safe_code'='OCI_SHARED_MEMBER_VERIFIED'
    AND s.inputs->>'removed'=OLD.id::text AND NEW.updated_at=s.verified_at
    AND s.inputs->'user'->>'ack'=OLD.imported_access->'identity'->>'scim_id'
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
 -- Bind API reservation to the exact authorized inventory and current pending operation.
 IF NEW.status='pending' AND NEW.imported_access IS NOT NULL THEN
  manifest:=public.otm_oci_import_manifest(NEW.workspace_id,NEW.tenancy_id,NEW.operation_id);
  SELECT m INTO adopted FROM jsonb_array_elements(manifest->'members') AS m
   WHERE m->>'association_id'=NEW.id::text AND m->>'person_id'=NEW.person_id::text;
  IF adopted IS NULL OR adopted->'access' IS DISTINCT FROM NEW.imported_access
   OR NEW.user_ocid IS DISTINCT FROM adopted->'access'->'identity'->>'user_ocid'
   OR NEW.compartment_ocid IS DISTINCT FROM adopted->'access'->'identity'->'scopes'->0->>'ocid'
   OR NEW.compartment_name IS DISTINCT FROM adopted->'access'->'identity'->'scopes'->0->>'name'
   OR NOT (manifest->'inventory'->'users' @> jsonb_build_array(adopted->'access'->'identity')) IS TRUE
   OR NOT EXISTS(SELECT 1 FROM public.otm_operation o JOIN public.audit_event i
    ON i.workspace_id=o.workspace_id AND i.operation_id=o.id AND i.id=o.current_intent_event_id
    WHERE o.workspace_id=NEW.workspace_id AND o.id=NEW.operation_id
     AND NEW.role=CASE WHEN i.data->'intent'->>'pending_association_id'=NEW.id::text
     THEN 'owner' ELSE 'member' END)
  THEN RAISE EXCEPTION 'OCI_IMPORT_MEMBER_RESERVATION_REQUIRED'; END IF;
  IF TG_OP='UPDATE' AND (
   OLD.status<>'pending' OR OLD.imported_access IS NOT NULL
   OR (to_jsonb(NEW)-'imported_access'-'user_ocid'-'compartment_ocid'-'compartment_name') IS DISTINCT FROM
      (to_jsonb(OLD)-'imported_access'-'user_ocid'-'compartment_ocid'-'compartment_name'))
  THEN RAISE EXCEPTION 'OCI_IMPORT_MEMBER_RESERVATION_REQUIRED'; END IF;
  RETURN NEW;
 END IF;
 IF NOT EXISTS(SELECT 1 FROM public.otm_tenancy t JOIN public.otm_operation o
  ON o.workspace_id=t.workspace_id AND o.id=t.operation_id
  JOIN public.audit_event i ON i.workspace_id=o.workspace_id AND i.operation_id=o.id
   AND i.id=o.current_intent_event_id AND i.kind='operation_intent'
  WHERE t.workspace_id=NEW.workspace_id AND t.id=NEW.tenancy_id AND t.status='pending'
   AND NEW.operation_id=o.id AND NEW.role='owner' AND NEW.status='pending'
   AND NEW.user_ocid IS NULL AND NEW.compartment_ocid IS NULL AND NEW.imported_access IS NULL
   AND NEW.id::text=i.data->'intent'->>'pending_association_id'
   AND NEW.person_id::text=i.data->'intent'->'target'->>'person_id')
 THEN RAISE EXCEPTION 'OCI_OWNER_COMPLETION_REQUIRED'; END IF;
 RETURN NEW;
END $$;
