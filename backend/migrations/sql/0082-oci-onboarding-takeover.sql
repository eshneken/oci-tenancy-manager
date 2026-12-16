-- Return the administrator responsible at the reviewed revision without granting any table privileges.
-- A missing revision identifies legacy OCI setup consent, which predates OCI takeover.
CREATE FUNCTION public.otm_oci_onboarding_approver(w text, job uuid, reviewed text)
 RETURNS text LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT CASE
  WHEN claim.id IS NULL THEN i.actor_subject
  WHEN claim.contract_version='operation-responsibility-1'
   AND claim.data->>'intent_event_id'=i.id::text
   AND claim.data->>'intent_event_hash'=i.data_hash
   AND claim.data->'after_actor'=claim.actor_snapshot
   AND claim.actor_subject=claim.actor
   AND CASE WHEN (claim.data->>'expected_revision') ~ '^[1-9][0-9]{0,18}$'
    THEN (claim.data->>'expected_revision')::numeric+1=claim.claim_revision ELSE false END
  THEN claim.actor_subject END
 FROM public.otm_operation o
 JOIN public.audit_event i ON i.workspace_id=o.workspace_id AND i.operation_id=o.id
  AND i.id=o.current_intent_event_id AND i.intent_revision=o.current_intent_revision
  AND i.kind='operation_intent' AND i.actor_subject=o.initiating_actor_subject
  AND i.data->'intent'->>'onboarding_version'='5'
 LEFT JOIN LATERAL (
  SELECT e.*, r.value AS claim_revision FROM public.audit_event e
  CROSS JOIN LATERAL (
   SELECT CASE WHEN (e.data->>'operation_revision') ~ '^[1-9][0-9]{0,18}$'
    THEN (e.data->>'operation_revision')::numeric END AS value
  ) r
  WHERE e.workspace_id=o.workspace_id AND e.operation_id=o.id
   AND e.kind='operation_responsibility_changed'
   AND r.value <= CASE WHEN reviewed ~ '^[1-9][0-9]{0,18}$' THEN reviewed::numeric END
  ORDER BY r.value DESC, e.id DESC LIMIT 1
 ) claim ON true
 WHERE o.workspace_id=w AND o.id=job AND o.kind='organization_action'
  AND (reviewed IS NULL OR CASE WHEN reviewed ~ '^[1-9][0-9]{0,18}$'
    THEN reviewed::numeric < o.revision ELSE false END);
$$;

-- Verify the owner-inclusive adoption manifest against the current exact handoff and authorized action.
CREATE OR REPLACE FUNCTION public.otm_oci_import_manifest(w text, t uuid, job uuid)
 RETURNS jsonb LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT a.data->'import_manifest'
 FROM public.otm_operation o
 JOIN public.otm_tenancy tenancy ON tenancy.workspace_id=o.workspace_id AND tenancy.id=t
 JOIN public.audit_event i ON i.workspace_id=o.workspace_id AND i.operation_id=o.id
  AND i.id=o.current_intent_event_id AND i.intent_revision=o.current_intent_revision
  AND i.kind='operation_intent'
 JOIN public.audit_event a ON a.workspace_id=o.workspace_id AND a.operation_id=o.id
  AND a.kind='onboarding_action' AND a.contract_version='oci-approval-1'
  AND a.actor_subject=public.otm_oci_onboarding_approver(o.workspace_id,o.id,a.data->>'operation_revision')
  AND a.actor_snapshot->>'kind' IS DISTINCT FROM 'worker'
 JOIN public.otm_operation_step s ON s.workspace_id=o.workspace_id AND s.operation_id=o.id
  AND s.intent_revision=o.current_intent_revision AND s.intent_event_id=i.id
  AND s.step_key='oci:verify_handoff' AND s.state='verified'
 JOIN public.audit_event h ON h.workspace_id=s.workspace_id AND h.operation_id=s.operation_id
  AND h.id=s.evidence_event_id AND h.data=s.last_outcome
  AND h.kind='onboarding_outcome' AND h.contract_version='oci-handoff-1'
  AND h.actor_subject='otm-worker:oci-onboarding'
  AND h.actor_snapshot='{"kind":"worker","subject":"oci-onboarding"}'::jsonb
 WHERE o.workspace_id=w AND o.id=job AND o.kind='organization_action'
  AND tenancy.origin='import' AND tenancy.provider_mode='oci'
  AND tenancy.status='pending' AND tenancy.operation_id=o.id
  AND i.data->'intent'->>'onboarding_version'='5'
  AND i.data->'intent'->>'action'='import_tenancy'
  AND i.data->'intent'->>'import_adoption_contract'='import-adoption-1'
  AND i.data->'intent'->>'tenancy_kind'=tenancy.kind
  AND (tenancy.kind='shared' OR a.data->'import_manifest'->'members'->1 IS NULL)
  AND i.data->'intent'->>'pending_tenancy_id'=t::text
  AND i.data->'intent'->'oci_import_child'=h.data->'proof'->'child'
  AND i.data->'intent'->'oci_import_child'->>'tenancy_ocid'=tenancy.tenancy_ocid
  AND h.data->>'safe_code'='OCI_HANDOFF_VERIFIED'
  AND h.data->'import_inventory'->'complete'='true'::jsonb
  AND a.data->>'safe_code'='OCI_SETUP_APPROVED' AND a.data->>'operation_id'=o.id::text
  AND a.data->>'intent_event_id'=i.id::text AND a.data->>'baseline_id'=tenancy.baseline_version_id::text
  AND a.data->>'handoff_event_id'=h.id::text AND a.data->>'handoff_hash'=h.data_hash
  AND a.data->'import_manifest'->'inventory'=h.data->'import_inventory'
  AND jsonb_typeof(a.data->'import_manifest'->'members')='array'
  AND EXISTS (
   SELECT 1 FROM jsonb_array_elements(a.data->'import_manifest'->'members') AS m
   WHERE m->>'association_id'=i.data->'intent'->>'pending_association_id'
    AND m->>'person_id'=i.data->'intent'->'target'->>'person_id'
    AND m->'access'->'identity'->'administrator'='true'::jsonb
  )
 ORDER BY a.at DESC,a.id DESC LIMIT 1;
$$;

CREATE OR REPLACE FUNCTION public.otm_oci_completion_source(p_workspace text,p_tenancy uuid,p_operation uuid)
 RETURNS jsonb LANGUAGE plpgsql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE done jsonb; frozen jsonb; g jsonb; h jsonb; proof jsonb; owner_value jsonb; key text; n integer:=0; retirement text[]; protected jsonb; manifest jsonb;
BEGIN
 SELECT e.data,i.data->'intent' INTO done,frozen FROM public.otm_operation o
 JOIN public.audit_event i ON i.workspace_id=o.workspace_id AND i.operation_id=o.id
  AND i.id=o.current_intent_event_id AND i.intent_revision=o.current_intent_revision AND i.kind='operation_intent'
 JOIN public.audit_event e ON e.workspace_id=o.workspace_id AND e.operation_id=o.id
 WHERE o.workspace_id=p_workspace AND o.id=p_operation AND o.kind='organization_action'
  AND o.state='queued' AND o.wait_reason='oci_finalize'
  AND e.kind='onboarding_outcome' AND e.contract_version='oci-finalization-1'
  AND e.actor_subject='otm-worker:oci-onboarding'
  AND e.actor_snapshot='{"kind":"worker","subject":"oci-onboarding"}'::jsonb
  AND e.data->>'safe_code'='OCI_SETUP_COMPLETED' AND e.data->>'operation_id'=o.id::text
  AND e.data->>'intent_event_id'=i.id::text AND e.data->>'tenancy_id'=p_tenancy::text
  AND e.data->>'operation_revision'=o.revision::text
 ORDER BY e.at DESC,e.id DESC LIMIT 1;
 retirement:=CASE WHEN frozen->>'action'='import_tenancy' THEN
  ARRAY['bootstrap_key','bootstrap_user','bootstrap_secret']
  ELSE ARRAY['bootstrap_key','bootstrap_user','activation_user','bootstrap_secret'] END;
 IF done IS NULL OR done->'retirement_checks' IS DISTINCT FROM to_jsonb(retirement)
  OR jsonb_typeof(done->'retirement_event_ids') IS DISTINCT FROM 'array'
 THEN RAISE EXCEPTION 'OCI_COMPLETION_REQUIRED'; END IF;
 IF jsonb_array_length(done->'retirement_event_ids')<>cardinality(retirement)
  OR (SELECT count(DISTINCT value) FROM jsonb_array_elements_text(done->'retirement_event_ids'))<>cardinality(retirement)
 THEN RAISE EXCEPTION 'OCI_COMPLETION_REQUIRED'; END IF;
 g:=public.otm_oci_management_source(p_workspace,p_tenancy,p_operation,(done->>'registration_event_id')::uuid);
 IF NOT EXISTS(SELECT 1 FROM public.otm_operation o JOIN public.otm_operation_step s
  ON s.workspace_id=o.workspace_id AND s.operation_id=o.id AND s.intent_revision=o.current_intent_revision
   AND s.intent_event_id=o.current_intent_event_id AND s.step_key='retire_temporary'
  JOIN public.audit_event a ON a.workspace_id=s.workspace_id AND a.operation_id=s.operation_id AND a.id=s.evidence_event_id
  WHERE o.workspace_id=p_workspace AND o.id=p_operation
   AND a.id::text=done->>'consent_event_id' AND a.kind='onboarding_action' AND a.contract_version='onboarding-1'
   AND a.actor_subject=public.otm_oci_onboarding_approver(o.workspace_id,o.id,s.inputs->'command'->>'revision')
   AND a.actor_snapshot->>'kind' IS DISTINCT FROM 'worker'
   AND a.data->>'step'='retire_temporary' AND a.data->>'outcome'='accepted' AND a.data->>'safe_code'='ONBOARDING_ACCEPTED'
   AND s.inputs->'command'->>'action'='finalize_setup' AND s.inputs->'command'->'confirm_cleanup'='true'::jsonb
   AND s.inputs->>'tenancy_ocid'=g->'required_users'->>'tenancy_ocid'
   AND s.inputs->>'baseline_id'=frozen->'baseline'->>'id')
 THEN RAISE EXCEPTION 'OCI_FINALIZATION_CONSENT_REQUIRED'; END IF;
 SELECT e.data->'proof' INTO h FROM public.otm_operation_step s JOIN public.audit_event e
  ON e.workspace_id=s.workspace_id AND e.operation_id=s.operation_id AND e.id=s.evidence_event_id
 WHERE s.workspace_id=p_workspace AND s.operation_id=p_operation AND s.step_key='oci:verify_handoff'
  AND s.state='verified' AND e.data=s.last_outcome AND e.kind='onboarding_outcome' AND e.contract_version='oci-handoff-1'
  AND e.data->>'safe_code'='OCI_HANDOFF_VERIFIED' AND e.actor_subject='otm-worker:oci-onboarding'
  AND e.actor_snapshot='{"kind":"worker","subject":"oci-onboarding"}'::jsonb;
 protected:=jsonb_build_array(g->'signer'->'subject',g->'recovery'->'subject');
 IF frozen->>'import_adoption_contract'='import-adoption-1' THEN
  manifest:=public.otm_oci_import_manifest(p_workspace,p_tenancy,p_operation);
  SELECT m->'access'->'identity' INTO owner_value FROM jsonb_array_elements(manifest->'members') AS m
   WHERE m->>'association_id'=frozen->>'pending_association_id'
    AND m->>'person_id'=frozen->'target'->>'person_id';
  IF owner_value IS NULL THEN RAISE EXCEPTION 'OCI_IMPORT_MANIFEST_REQUIRED'; END IF;
 ELSE
  owner_value:=public.otm_oci_verified_setup(p_workspace,p_operation,'oci:user:owner')->'receipt';
  protected:=protected||jsonb_build_array(owner_value);
 END IF;
 IF h IS NULL OR h->'child' IS DISTINCT FROM g->'signer'->'child' OR h->'scope' IS DISTINCT FROM g->'signer'->'subject'->'scope'
 THEN RAISE EXCEPTION 'OCI_COMPLETION_RETIREMENT_CHANGED'; END IF;
 FOREACH key IN ARRAY retirement LOOP
  proof:=public.otm_oci_verified_setup(p_workspace,p_operation,'oci:retire:'||key);
  IF NOT EXISTS(SELECT 1 FROM public.otm_operation_step s WHERE s.workspace_id=p_workspace AND s.operation_id=p_operation
   AND s.step_key='oci:retire:'||key AND s.evidence_event_id::text=done->'retirement_event_ids'->>n)
   OR proof->'plan'->'scope' IS DISTINCT FROM h->'scope'
   OR proof->'plan'->'inputs'->'handoff' IS DISTINCT FROM h
   OR proof->'plan'->'inputs'->'protected' IS DISTINCT FROM protected
   OR proof->'receipt'->>'logical_key' IS DISTINCT FROM key
   OR proof->'receipt'->'scope' IS DISTINCT FROM h->'scope'
  THEN RAISE EXCEPTION 'OCI_COMPLETION_RETIREMENT_CHANGED'; END IF;
  IF key='bootstrap_secret' AND NOT EXISTS(SELECT 1 FROM public.otm_operation_step s JOIN public.audit_event e
   ON e.workspace_id=s.workspace_id AND e.operation_id=s.operation_id AND e.id=s.evidence_event_id
   WHERE s.workspace_id=p_workspace AND s.operation_id=p_operation AND s.step_key='oci:prepare_bootstrap'
    AND s.state='verified' AND e.data=s.last_outcome AND e.kind='onboarding_outcome' AND e.contract_version='oci-bootstrap-1'
    AND e.actor_subject='otm-worker:oci-onboarding' AND e.actor_snapshot='{"kind":"worker","subject":"oci-onboarding"}'::jsonb
    AND e.data->>'safe_code'='OCI_BOOTSTRAP_VERIFIED' AND e.data->'reference'=proof->'plan'->'inputs'->'reference'
    AND proof->'receipt'->>'resource_id'=e.data->'reference'->>'secret_ocid'
    AND proof->'receipt'->'deletion_at'=proof->'plan'->'inputs'->'deletion_at')
  THEN RAISE EXCEPTION 'OCI_COMPLETION_RETIREMENT_CHANGED'; END IF;
  IF key='bootstrap_key' AND proof->'receipt'->>'resource_id' IS DISTINCT FROM
    (h->>'bootstrap_user_ocid')||'/'||rtrim(regexp_replace(md5(decode(
     regexp_replace(h->>'public_key','-----[^-]+-----|\s','','g'),'base64')),'(..)','\1:','g'),':')
  THEN RAISE EXCEPTION 'OCI_COMPLETION_RETIREMENT_CHANGED'; END IF;
  IF key IN ('bootstrap_user','activation_user') AND proof->'receipt'->>'resource_id' IS DISTINCT FROM
    h->>(CASE WHEN key='bootstrap_user' THEN 'bootstrap_scim_id' ELSE 'activation_scim_id' END)
  THEN RAISE EXCEPTION 'OCI_COMPLETION_RETIREMENT_CHANGED'; END IF;
  n:=n+1;
 END LOOP;
 RETURN jsonb_build_object('genesis',g,'intent',frozen,'owner',owner_value,'completion',done,'import_manifest',manifest);
END $$;

