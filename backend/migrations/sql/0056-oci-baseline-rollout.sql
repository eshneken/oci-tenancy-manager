-- Each OCI child advances independently under its immutable fleet or individual plan.
CREATE FUNCTION public.otm_oci_baseline_rollout_transition(
    old_row public.otm_tenancy, new_row public.otm_tenancy
) RETURNS boolean LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE op_id uuid; completing boolean; accepted jsonb; target jsonb; event_id uuid; owner_subject text;
BEGIN
 IF old_row.status<>'active' OR old_row.provider_mode<>'oci'
    OR new_row.updated_at<old_row.updated_at OR new_row.revision<>old_row.revision+1
 THEN RETURN false; END IF;
 completing:=old_row.operation_id IS NOT NULL AND new_row.operation_id IS NULL;
 IF completing THEN
  op_id:=old_row.operation_id;
  IF (to_jsonb(new_row)-'operation_id'-'verified_baseline_version_id'-'last_verified_configuration_id'
       -'configuration_verified_at'-'configuration_observation'-'revision'-'updated_at')
    IS DISTINCT FROM
     (to_jsonb(old_row)-'operation_id'-'verified_baseline_version_id'-'last_verified_configuration_id'
       -'configuration_verified_at'-'configuration_observation'-'revision'-'updated_at')
   OR new_row.verified_baseline_version_id IS DISTINCT FROM old_row.baseline_version_id
   OR new_row.last_verified_configuration_id IS DISTINCT FROM old_row.desired_configuration_id
   OR new_row.configuration_verified_at IS DISTINCT FROM new_row.updated_at
  THEN RETURN false; END IF;
 ELSE
  op_id:=new_row.operation_id;
  IF old_row.operation_id IS NOT NULL OR op_id IS NULL OR new_row.last_operation_id IS DISTINCT FROM op_id
   OR old_row.baseline_version_id IS NULL
   OR (old_row.verified_baseline_version_id IS NOT NULL AND
       old_row.baseline_version_id IS DISTINCT FROM old_row.verified_baseline_version_id)
   OR (old_row.verified_baseline_version_id IS NULL AND old_row.desired_configuration_id IS NOT NULL)
   OR old_row.desired_configuration_id IS DISTINCT FROM old_row.last_verified_configuration_id
   OR (to_jsonb(new_row)-'operation_id'-'last_operation_id'-'baseline_version_id'
       -'desired_configuration_id'-'revision'-'updated_at')
    IS DISTINCT FROM
      (to_jsonb(old_row)-'operation_id'-'last_operation_id'-'baseline_version_id'
       -'desired_configuration_id'-'revision'-'updated_at')
  THEN RETURN false; END IF;
 END IF;

 SELECT e.data->'intent',e.id,o.initiating_actor_subject INTO accepted,event_id,owner_subject
 FROM public.otm_operation o JOIN public.audit_event e
   ON e.workspace_id=o.workspace_id AND e.operation_id=o.id AND e.id=o.current_intent_event_id
   AND e.intent_revision=o.current_intent_revision AND e.kind='operation_intent'
   AND e.actor_subject=o.initiating_actor_subject
 JOIN public.otm_signing_credential k ON k.workspace_id=o.workspace_id AND k.tenancy_id=old_row.id
   AND k.state='usable' AND k.retire_at>new_row.updated_at
 WHERE o.workspace_id=old_row.workspace_id AND o.id=op_id AND o.kind='configuration_update'
   AND (completing AND o.state IN ('queued','running') OR NOT completing AND o.state='queued')
   AND e.data->'intent'->>'change_kind'='baseline_update'
   AND e.data->'intent'->>'workspace_id'=old_row.workspace_id
   AND e.data->'intent'->'baseline'->>'publication_mode'='oci'
   AND e.data->'intent'->'baseline'->>'id'=new_row.baseline_version_id::text;
 IF accepted IS NULL THEN RETURN false; END IF;
 SELECT item INTO target FROM jsonb_array_elements(accepted->'targets') item
 WHERE item->>'tenancy_id'=old_row.id::text;
 IF target IS NULL OR target->>'tenancy_ocid' IS DISTINCT FROM old_row.tenancy_ocid
   OR target->>'parent_tenancy_ocid' IS DISTINCT FROM old_row.parent_tenancy_ocid
   OR target->>'organization_id' IS DISTINCT FROM old_row.organization_id
   OR target->>'source_baseline_id' IS NULL
   OR (old_row.verified_baseline_version_id IS NOT NULL AND
       target->>'source_baseline_id' IS DISTINCT FROM old_row.verified_baseline_version_id::text)
   OR (old_row.verified_baseline_version_id IS NULL AND old_row.last_verified_configuration_id IS NOT NULL)
   OR target->>'source_verified_id' IS DISTINCT FROM old_row.verified_baseline_version_id::text
   OR target->>'source_configuration_id' IS DISTINCT FROM old_row.last_verified_configuration_id::text
   OR target->>'source_verified_configuration_id' IS DISTINCT FROM old_row.last_verified_configuration_id::text
   OR target->'configuration'->>'id' IS DISTINCT FROM new_row.desired_configuration_id::text
   OR target->>'revision' IS DISTINCT FROM
         (old_row.revision-(CASE WHEN completing THEN 1 ELSE 0 END))::text
 THEN RETURN false; END IF;
 IF NOT completing THEN
  RETURN target->>'source_baseline_id'=old_row.baseline_version_id::text AND
   (new_row.desired_configuration_id IS NULL OR EXISTS(
   SELECT 1 FROM public.otm_tenancy_configuration c
   WHERE c.workspace_id=old_row.workspace_id AND c.tenancy_id=old_row.id
     AND c.operation_id=op_id AND c.id=new_row.desired_configuration_id
     AND c.baseline_version_id=new_row.baseline_version_id AND c.created_by=owner_subject
     AND c.effective_hash=target->'configuration'->>'effective_hash'));
 END IF;
 RETURN EXISTS(
  SELECT 1 FROM public.otm_operation_step s JOIN public.audit_event a
    ON a.workspace_id=s.workspace_id AND a.operation_id=s.operation_id AND a.id=s.evidence_event_id
   AND a.kind='configuration_outcome' AND a.actor_subject='otm-worker:configuration'
   AND a.contract_version='configuration-update-1' AND a.data=s.last_outcome
  WHERE s.workspace_id=old_row.workspace_id AND s.operation_id=op_id
    AND s.intent_event_id=event_id AND s.intent_revision=1 AND s.command_kind='configuration_update'
    AND s.step_key='configuration:'||old_row.id::text AND s.state='verified'
    AND s.effect_knowledge IN ('none','known') AND s.verified_at=new_row.updated_at
    AND a.data->>'safe_code'='CONFIGURATION_VERIFIED' AND a.data->>'tenancy_id'=old_row.id::text
    AND a.data->>'configuration_id' IS NOT DISTINCT FROM new_row.desired_configuration_id::text
    AND a.data->>'baseline_id'=new_row.baseline_version_id::text
    AND s.inputs->'assignment'->>'baseline_id'=new_row.baseline_version_id::text
    AND new_row.configuration_observation=jsonb_build_object('oci_assignment',s.inputs->'assignment'));
END $$;

CREATE OR REPLACE FUNCTION public.otm_oci_override_transition(old_row public.otm_tenancy, new_row public.otm_tenancy)
 RETURNS boolean LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE op_id uuid; completing boolean; rejected boolean; accepted jsonb; target jsonb; event_id uuid;
BEGIN
 IF public.otm_oci_repair_transition(old_row,new_row) OR
    public.otm_oci_baseline_rollout_transition(old_row,new_row) THEN RETURN true; END IF;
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
