-- Worker-verified reactivation of a namespace or tag retains its original binding.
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
       WHEN category='tags' AND logical='namespace' AND original->>'reactivate'='true'
         THEN 'tagnamespace'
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
      OR (resource='tagnamespace' AND
          (receipt->>'object' IS DISTINCT FROM target->'repair_bindings'->>'tags'
           OR replacement->>'parent_ocid' IS NOT NULL))
      OR replacement->>'logical_key' IS DISTINCT FROM logical
      OR replacement->>'tenancy_ocid' IS DISTINCT FROM target->>'tenancy_ocid'
      OR replacement->>'baseline_id' IS DISTINCT FROM target->>'source_baseline_id'
      OR replacement->>'object_ocid' IS NULL
      OR (coalesce(original->>'reactivate','false')='true' AND
         (resource NOT IN ('tagnamespace','tagdefinition') OR replacement->>'object_ocid' IS DISTINCT FROM original->>'binding_ocid'))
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
