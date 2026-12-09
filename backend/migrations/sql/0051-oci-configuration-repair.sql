-- Repair can reserve and release only the exact registered child and leaves its assignment intact.
CREATE FUNCTION public.otm_oci_repair_transition(old_row public.otm_tenancy,new_row public.otm_tenancy)
 RETURNS boolean LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE op_id uuid; releasing boolean; frozen jsonb; target jsonb; check_id uuid; event_id uuid;
BEGIN
 IF new_row.updated_at<old_row.updated_at OR old_row.provider_mode<>'oci'
    OR new_row.provider_mode<>'oci' OR old_row.status<>'active' OR new_row.status<>'active'
 THEN RETURN false; END IF;
 releasing:=old_row.operation_id IS NOT NULL AND new_row.operation_id IS NULL;
 IF releasing THEN
  op_id:=old_row.operation_id;
  IF new_row.revision<>old_row.revision+1
    OR (to_jsonb(new_row)-'operation_id'-'updated_at'-'revision')
       IS DISTINCT FROM (to_jsonb(old_row)-'operation_id'-'updated_at'-'revision')
  THEN RETURN false; END IF;
 ELSE
  op_id:=new_row.operation_id;
  IF old_row.operation_id IS NOT NULL OR op_id IS NULL OR new_row.last_operation_id IS DISTINCT FROM op_id
    OR (to_jsonb(new_row)-'operation_id'-'last_operation_id'-'updated_at')
       IS DISTINCT FROM (to_jsonb(old_row)-'operation_id'-'last_operation_id'-'updated_at')
  THEN RETURN false; END IF;
 END IF;
 SELECT e.data->'intent',e.id INTO frozen,event_id
 FROM public.otm_operation o JOIN public.audit_event e
 ON e.workspace_id=o.workspace_id AND e.operation_id=o.id AND e.id=o.current_intent_event_id
 AND e.intent_revision=o.current_intent_revision AND e.kind='operation_intent'
 WHERE o.workspace_id=old_row.workspace_id AND o.id=op_id AND o.kind='configuration_update'
  AND (releasing AND o.state IN ('queued','running') OR NOT releasing AND o.state='queued')
  AND e.data->'intent'->>'change_kind'='repair'
  AND e.data->'intent'->>'workspace_id'=old_row.workspace_id
  AND e.data->'intent'->'baseline'->>'id'=old_row.baseline_version_id::text
  AND e.data->'intent'->'baseline'->>'publication_mode'='oci'
  AND jsonb_array_length(e.data->'intent'->'targets')=1;
 IF frozen IS NULL THEN RETURN false; END IF;
 target:=frozen->'targets'->0;
 IF target->>'tenancy_id' IS DISTINCT FROM old_row.id::text
   OR target->>'tenancy_ocid' IS DISTINCT FROM old_row.tenancy_ocid
   OR target->>'parent_tenancy_ocid' IS DISTINCT FROM old_row.parent_tenancy_ocid
   OR target->>'organization_id' IS DISTINCT FROM old_row.organization_id
   OR target->>'revision' IS DISTINCT FROM old_row.revision::text
   OR target->>'source_baseline_id' IS DISTINCT FROM old_row.baseline_version_id::text
   OR target->>'source_configuration_id' IS DISTINCT FROM old_row.desired_configuration_id::text
   OR target->>'source_verified_id' IS DISTINCT FROM old_row.verified_baseline_version_id::text
   OR target->>'source_verified_configuration_id' IS DISTINCT FROM old_row.last_verified_configuration_id::text
   OR jsonb_typeof(target->'repair_categories') IS DISTINCT FROM 'array'
   OR jsonb_array_length(target->'repair_categories') NOT BETWEEN 1 AND 3
   OR EXISTS(SELECT 1 FROM jsonb_array_elements_text(target->'repair_categories') AS c(key)
             WHERE c.key NOT IN ('policy','quota','budget'))
 THEN RETURN false; END IF;
 IF releasing THEN
  RETURN EXISTS(
   SELECT 1 FROM public.otm_operation_step s JOIN public.audit_event a
       ON a.workspace_id=s.workspace_id AND a.operation_id=s.operation_id AND a.id=s.evidence_event_id
       AND a.kind='configuration_outcome' AND a.actor_subject='otm-worker:configuration'
       AND a.contract_version='configuration-update-1' AND a.data=s.last_outcome
   WHERE s.workspace_id=old_row.workspace_id AND s.operation_id=op_id
     AND s.intent_event_id=event_id AND s.intent_revision=1 AND s.command_kind='configuration_update'
     AND s.step_key='configuration:'||old_row.id::text
     AND a.data->>'tenancy_id'=old_row.id::text AND a.data->>'baseline_id'=old_row.baseline_version_id::text
     AND a.data->>'configuration_id' IS NOT DISTINCT FROM old_row.desired_configuration_id::text
     AND (
       s.state='verified' AND s.effect_knowledge IN ('none','known')
       AND a.data->>'safe_code'='CONFIGURATION_VERIFIED' AND s.verified_at=new_row.updated_at
       AND NOT EXISTS(
        SELECT 1 FROM jsonb_array_elements_text(target->'repair_categories') AS wanted(key)
        WHERE s.inputs->wanted.key->>'state' IS DISTINCT FROM 'verified'
           OR s.inputs->wanted.key->>'object' IS DISTINCT FROM target->'repair_bindings'->>wanted.key)
       OR s.state='needs_attention' AND s.effect_knowledge='none' AND a.at=new_row.updated_at
       AND (
         a.data->>'safe_code'='CONFIGURATION_REPAIR_STALE' AND s.inputs='{}'::jsonb
         OR a.data->>'safe_code'='CONFIGURATION_REJECTED'
         AND target->'repair_categories' ? (a.data->>'category')
         AND s.inputs->(a.data->>'category')->>'state'='rejected'
         AND s.inputs->(a.data->>'category')->>'status' IN ('400','412')
         AND s.inputs->(a.data->>'category')->>'object'=target->'repair_bindings'->>(a.data->>'category')
         AND s.inputs-(a.data->>'category')='{}'::jsonb
       )
     ));
 END IF;
 SELECT c.id INTO check_id
 FROM public.otm_configuration_check c
 JOIN public.audit_event a ON a.workspace_id=c.workspace_id AND a.operation_id=c.operation_id
  AND a.id=c.evidence_event_id AND a.kind='configuration_check_outcome'
  AND a.actor_subject='otm-worker:configuration-check' AND a.data_hash=target->>'repair_observation_hash'
 JOIN public.otm_operation_step s ON s.workspace_id=c.workspace_id AND s.operation_id=c.operation_id
  AND s.step_key='configuration_check:'||old_row.id::text AND s.evidence_event_id=a.id
  AND s.state='verified' AND s.last_outcome=a.data
 WHERE c.workspace_id=old_row.workspace_id AND c.tenancy_id=old_row.id
   AND c.id::text=target->>'repair_check_id' AND c.context_hash=target->>'repair_context_hash'
   AND c.state='drifted' AND c.checked_at>=new_row.updated_at-interval '24 hours'
   AND c.context->>'revision'=old_row.revision::text
   AND c.context->>'baseline_id'=old_row.baseline_version_id::text
   AND c.context->>'configuration_id' IS NOT DISTINCT FROM old_row.desired_configuration_id::text
   AND NOT EXISTS(
     SELECT 1 FROM public.otm_operation pending JOIN public.audit_event request
       ON request.workspace_id=pending.workspace_id AND request.operation_id=pending.id
       AND request.id=pending.current_intent_event_id AND request.kind='operation_intent'
     WHERE pending.workspace_id=old_row.workspace_id AND pending.kind='configuration_check'
       AND pending.state IN ('queued','running')
       AND request.data->'intent'->'targets' @>
           jsonb_build_array(jsonb_build_object('tenancy_id',old_row.id::text)))
   AND NOT EXISTS(SELECT 1 FROM public.otm_configuration_check later
        WHERE later.workspace_id=c.workspace_id AND later.tenancy_id=c.tenancy_id
        AND later.acquisition_sequence>c.acquisition_sequence)
   AND NOT EXISTS(
     SELECT 1 FROM jsonb_array_elements_text(target->'repair_categories') AS wanted(key)
     WHERE NOT EXISTS(
       SELECT 1 FROM jsonb_array_elements(c.results) AS r(item)
       WHERE r.item->>'category'=wanted.key AND r.item->>'state'='different'
         AND r.item->>'repair_fingerprint' ~ '^[a-f0-9]{64}$'
         AND r.item->>'binding_ocid'=target->'repair_bindings'->>wanted.key));
 RETURN check_id IS NOT NULL;
END $$;

-- Check findings can authorize a later mutation and must be generated by the worker.
CREATE TRIGGER configuration_check_worker_audit_guard BEFORE INSERT ON public.audit_event
 FOR EACH ROW WHEN (NEW.kind='configuration_check_outcome')
 EXECUTE FUNCTION public.otm_configuration_worker_audit_guard();

CREATE OR REPLACE FUNCTION public.otm_oci_override_transition(old_row public.otm_tenancy, new_row public.otm_tenancy)
 RETURNS boolean LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE op_id uuid; completing boolean; rejected boolean; accepted jsonb; target jsonb; event_id uuid;
BEGIN
 IF public.otm_oci_repair_transition(old_row,new_row) THEN RETURN true; END IF;
 IF new_row.updated_at<old_row.updated_at OR new_row.revision<>old_row.revision+1
 THEN RETURN false; END IF;
 completing:=old_row.operation_id IS NOT NULL AND new_row.operation_id IS NULL;
 rejected:=completing AND new_row.desired_configuration_id IS DISTINCT FROM old_row.desired_configuration_id;
 IF rejected THEN
  op_id:=old_row.operation_id;
  IF (to_jsonb(new_row)-'operation_id'-'desired_configuration_id'-'updated_at'-'revision')
   IS DISTINCT FROM
     (to_jsonb(old_row)-'operation_id'-'desired_configuration_id'-'updated_at'-'revision')
     OR new_row.desired_configuration_id IS DISTINCT FROM old_row.last_verified_configuration_id
  THEN RETURN false; END IF;
 ELSIF completing THEN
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
    AND c.tenancy_id=old_row.id AND c.id=(CASE WHEN rejected THEN old_row.desired_configuration_id ELSE new_row.desired_configuration_id END)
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
;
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
 -- Release only the sole rejected checkpoint, bound to the exact current intent and previous head.
 IF rejected THEN
  RETURN (target->>'source_configuration_id' IS NOT DISTINCT FROM new_row.desired_configuration_id::text)
    AND EXISTS(
     SELECT 1 FROM public.otm_operation_step s JOIN public.audit_event a ON
       a.workspace_id=s.workspace_id AND a.operation_id=s.operation_id AND a.id=s.evidence_event_id
       AND a.kind='configuration_outcome' AND a.actor_subject='otm-worker:configuration'
       AND a.contract_version='configuration-update-1' AND a.data=s.last_outcome
     WHERE s.workspace_id=old_row.workspace_id AND s.operation_id=op_id
       AND s.intent_event_id=event_id AND s.intent_revision=1
       AND s.command_kind='configuration_update'
       AND s.step_key='configuration:'||old_row.id::text AND s.state='needs_attention'
       AND s.effect_knowledge='none' AND s.verified_at IS NULL AND a.at=new_row.updated_at
       AND a.data->>'safe_code'='CONFIGURATION_REJECTED'
       AND a.data->>'tenancy_id'=old_row.id::text
       AND a.data->>'configuration_id'=old_row.desired_configuration_id::text
       AND a.data->>'baseline_id'=old_row.baseline_version_id::text
       AND a.data->>'category' IN ('policy','quota','budget')
       AND s.inputs->(a.data->>'category')->>'state'='rejected'
       AND s.inputs->(a.data->>'category')->>'status'='400'
       AND s.inputs-(a.data->>'category')='{}'::jsonb);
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
