-- Worker-verified tag reactivation retains its existing binding; recreated leaves replace theirs.
CREATE OR REPLACE FUNCTION public.otm_oci_repair_binding_release(
 previous jsonb, replacement_map jsonb, target jsonb, inputs jsonb, workspace text, child uuid
) RETURNS boolean LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE category text; checks jsonb; item jsonb; evidence jsonb; logical text; original jsonb;
        receipt jsonb; replacement jsonb; resource text; verified jsonb:='{}'::jsonb;
BEGIN
 SELECT c.results INTO checks FROM public.otm_configuration_check c JOIN public.audit_event a
   ON a.workspace_id=c.workspace_id AND a.operation_id=c.operation_id AND a.id=c.evidence_event_id
  AND a.kind='configuration_check_outcome' AND a.actor_subject='otm-worker:configuration-check'
 WHERE c.workspace_id=workspace AND c.tenancy_id=child AND c.state='drifted'
   AND c.context_hash=target->>'repair_context_hash' AND c.id::text=target->>'repair_check_id'
   AND a.data_hash=target->>'repair_observation_hash';
 IF checks IS NULL THEN RETURN false; END IF;
 FOR category IN SELECT jsonb_array_elements_text(target->'repair_categories') LOOP
  SELECT value INTO item FROM jsonb_array_elements(checks)
   WHERE value->>'category'=category;
  IF item->>'state' IS DISTINCT FROM 'missing' AND NOT (
     category='tags' AND item->>'state'='different' AND
     jsonb_typeof(item->'repair_missing')='object' AND item->'repair_missing'<>'{}'::jsonb
  ) THEN CONTINUE; END IF;
  evidence:=item->'repair_missing';
  IF jsonb_typeof(evidence) IS DISTINCT FROM 'object' OR evidence='{}'::jsonb
     OR jsonb_typeof(inputs->category->'objects') IS DISTINCT FROM 'object'
  THEN RETURN false; END IF;
  IF EXISTS(SELECT key FROM jsonb_object_keys(inputs->category->'objects') AS k(key)
            WHERE NOT evidence ? key) THEN RETURN false; END IF;
  FOR logical, original IN SELECT key,value FROM jsonb_each(evidence) LOOP
   resource:=CASE
       WHEN category IN ('policy','quota','budget') AND logical=category THEN category
       WHEN category='tags' AND logical LIKE 'tag:%' THEN 'tagdefinition'
       WHEN category='tags' AND logical LIKE 'default:%' THEN 'tagdefault'
       ELSE NULL END;
   receipt:=inputs->category->'objects'->logical;
   replacement:=receipt->'replacement';
   IF resource IS NULL OR receipt->>'state' IS DISTINCT FROM 'verified'
      OR receipt->>'object' IS DISTINCT FROM original->>'binding_ocid'
      OR (previous->'oci_replacements' ? logical AND
          previous->'oci_replacements'->logical->>'object_ocid' IS DISTINCT FROM receipt->>'object')
      OR original->>'fingerprint' IS NULL OR original->>'fingerprint' !~ '^[a-f0-9]{64}$'
      OR (resource IN ('policy','quota','budget') AND
          receipt->>'object' IS DISTINCT FROM target->'repair_bindings'->>category)
      OR replacement->>'logical_key' IS DISTINCT FROM logical
      OR replacement->>'tenancy_ocid' IS DISTINCT FROM target->>'tenancy_ocid'
      OR replacement->>'baseline_id' IS DISTINCT FROM target->>'source_baseline_id'
      OR replacement->>'object_ocid' IS NULL
      OR (coalesce(original->>'reactivate','false')='true' AND
         (resource<>'tagdefinition' OR replacement->>'object_ocid' IS DISTINCT FROM original->>'binding_ocid'))
      OR (coalesce(original->>'reactivate','false')<>'true' AND
         replacement->>'object_ocid'=original->>'binding_ocid')
      OR replacement->>'object_ocid' !~ ('^ocid1\.'||resource||'\.oc1\.[a-z0-9-]{0,80}\.[a-z0-9]{1,220}$')
   THEN RETURN false; END IF;
   IF coalesce(original->>'reactivate','false')<>'true' THEN
    verified:=verified||jsonb_build_object(logical,replacement);
   END IF;
  END LOOP;
 END LOOP;
 IF verified='{}'::jsonb THEN RETURN replacement_map IS NOT DISTINCT FROM previous; END IF;
 RETURN replacement_map IS NOT DISTINCT FROM (
   coalesce(previous,'{}'::jsonb)
   ||jsonb_build_object('oci_replacements',coalesce(previous->'oci_replacements','{}'::jsonb)||verified)
 );
END $$;

-- Repair can reserve and release only the exact registered child and leaves its assignment intact.
CREATE OR REPLACE FUNCTION public.otm_oci_repair_transition(old_row public.otm_tenancy,new_row public.otm_tenancy)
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
    OR (to_jsonb(new_row)-'operation_id'-'updated_at'-'revision'-'configuration_observation')
       IS DISTINCT FROM (to_jsonb(old_row)-'operation_id'-'updated_at'-'revision'-'configuration_observation')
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
   OR jsonb_array_length(target->'repair_categories') NOT BETWEEN 1 AND 4
   OR EXISTS(SELECT 1 FROM jsonb_array_elements_text(target->'repair_categories') AS c(key)
             WHERE c.key NOT IN ('policy','quota','budget','tags'))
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
       AND public.otm_oci_repair_binding_release(
        old_row.configuration_observation,new_row.configuration_observation,
        target,s.inputs,old_row.workspace_id,old_row.id)
       OR s.state='needs_attention' AND s.effect_knowledge='none' AND a.at=new_row.updated_at
       AND new_row.configuration_observation IS NOT DISTINCT FROM old_row.configuration_observation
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
       WHERE r.item->>'category'=wanted.key AND (
         r.item->>'state'='different' AND wanted.key<>'tags'
         AND r.item->>'repair_fingerprint' ~ '^[a-f0-9]{64}$'
         OR (r.item->>'state'='missing' OR wanted.key='tags' AND r.item->>'state'='different')
            AND jsonb_typeof(r.item->'repair_missing')='object'
            AND r.item->'repair_missing'<>'{}'::jsonb)
         AND r.item->>'binding_ocid'=target->'repair_bindings'->>wanted.key));
 RETURN check_id IS NOT NULL;
END $$;

