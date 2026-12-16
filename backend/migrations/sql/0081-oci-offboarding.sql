-- Resolve one linked offboarding parent without granting another operation's reservation.
CREATE FUNCTION public.otm_oci_lifecycle_person_reservation(w text, child_id uuid)
RETURNS uuid LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT CASE WHEN child.data->'intent'->>'oci_offboarding_parent' IS NULL THEN o.id ELSE parent.id END
 FROM public.otm_operation o
 JOIN public.audit_event child ON child.workspace_id=o.workspace_id AND child.operation_id=o.id
  AND child.id=o.current_intent_event_id AND child.intent_revision=o.current_intent_revision
  AND child.kind='operation_intent'
 LEFT JOIN public.otm_operation parent ON parent.workspace_id=o.workspace_id
  AND parent.id::text=child.data->'intent'->>'oci_offboarding_parent'
  AND parent.kind='organization_action' AND parent.state IN ('queued','waiting','needs_attention')
  AND parent.initiating_actor_subject=o.initiating_actor_subject
  AND parent.responsible_actor_subject=o.responsible_actor_subject
 LEFT JOIN public.audit_event accepted ON accepted.workspace_id=parent.workspace_id
  AND accepted.operation_id=parent.id AND accepted.id=parent.current_intent_event_id
  AND accepted.intent_revision=parent.current_intent_revision AND accepted.kind='operation_intent'
 WHERE o.workspace_id=w AND o.id=child_id AND o.kind='organization_action'
  AND (child.data->'intent'->>'oci_offboarding_parent' IS NULL OR (
    child.data->'intent'->>'action' IN ('delete_tenancy','remove_member','transfer_owner')
    AND accepted.data->'intent'->>'action'='offboard_person'
    AND accepted.data->'intent'->'oci_offboarding_children' ? o.id::text
    AND accepted.data->'intent'->'target'->>'person_id'=child.data->'intent'->'target'->>'person_id'
    AND accepted.data->'intent'->>'parent_tenancy_ocid'=child.data->'intent'->>'parent_tenancy_ocid'
    AND accepted.data->'intent'->>'organization_id'=child.data->'intent'->>'organization_id'
    AND accepted.data->'intent'->>'policy_revision'=child.data->'intent'->>'policy_revision'
    AND accepted.data->'intent'->>'administrator_id'=child.data->'intent'->>'administrator_id'
    AND accepted.data->'intent'->>'authorization_revision'=child.data->'intent'->>'authorization_revision'
  ))
$$;

-- Preserve the existing child reservation and worker result checks.
CREATE OR REPLACE FUNCTION public.otm_shared_member_transition(old_row public.otm_tenancy, new_row public.otm_tenancy)
RETURNS boolean LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT COALESCE(new_row.updated_at>=old_row.updated_at
  AND (to_jsonb(new_row)-'operation_id'-'updated_at')=(to_jsonb(old_row)-'operation_id'-'updated_at')
  AND (
   (old_row.operation_id IS NULL AND new_row.operation_id IS NOT NULL AND EXISTS (
    SELECT 1 FROM public.otm_operation o
    JOIN public.org_person p ON p.workspace_id=o.workspace_id AND p.pending_operation_id=public.otm_oci_lifecycle_person_reservation(o.workspace_id,o.id)
    WHERE o.workspace_id=old_row.workspace_id AND o.id=new_row.operation_id AND o.state='queued'
     AND p.id::text=public.otm_shared_member_intent(old_row.workspace_id,o.id,old_row.id)->'target'->>'person_id'
     AND (public.otm_shared_member_intent(old_row.workspace_id,o.id,old_row.id)->>'action'<>'transfer_owner'
      OR EXISTS (SELECT 1 FROM public.org_person recipient
       WHERE recipient.workspace_id=o.workspace_id AND recipient.pending_operation_id=public.otm_oci_lifecycle_person_reservation(o.workspace_id,o.id)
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
   AND former.id::text=p.plan->>'person_id' AND former.pending_operation_id=public.otm_oci_lifecycle_person_reservation(o.workspace_id,o.id)
  JOIN public.org_person recipient ON recipient.workspace_id=o.workspace_id
   AND recipient.id::text=p.plan->>'recipient_person_id' AND recipient.pending_operation_id=public.otm_oci_lifecycle_person_reservation(o.workspace_id,o.id)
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
