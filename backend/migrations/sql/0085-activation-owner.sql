-- Match the provider's retirement set only after the current intent's worker proofs
-- establish the activation identity and both administrator assignments.
CREATE FUNCTION public.otm_oci_retirement_keys(action_name text, h jsonb, owner_step jsonb, membership jsonb, domain_role jsonb)
 RETURNS text[] LANGUAGE plpgsql IMMUTABLE SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE subject jsonb:=owner_step->'receipt'; req jsonb:=owner_step#>'{plan,inputs,request}';
BEGIN
 IF action_name='import_tenancy' THEN RETURN ARRAY['bootstrap_key','bootstrap_user','bootstrap_secret']; END IF;
 IF action_name IS DISTINCT FROM 'create_tenancy' THEN RAISE EXCEPTION 'OCI_COMPLETION_REQUIRED'; END IF;
 IF subject->'adopted'='true'::jsonb THEN
  IF (subject->>'purpose'='owner' AND subject->'scope'=h->'scope'
   AND subject->>'user_ocid'=h->>'activation_user_ocid' AND subject->>'scim_id'=h->>'activation_scim_id'
   AND subject->>'user_ocid'<>h->>'bootstrap_user_ocid' AND subject->>'scim_id'<>h->>'bootstrap_scim_id'
   AND owner_step#>'{plan,inputs,activation}'=subject
   AND req->>'purpose'='owner' AND req->>'owner_profile'='email-1'
   AND req->>'user_name'=subject->>'user_name'
   AND lower(req->>'user_name')=lower(req#>>'{contact,original_email}')
   AND lower(req->>'user_name')=lower(req#>>'{contact,effective_email}')
   AND membership->>'kind'='group' AND domain_role->>'kind'='role'
   AND membership->'subject'=subject AND domain_role->'subject'=subject
   AND membership->'targets'=h->'administrator_targets' AND domain_role->'targets'=h->'administrator_targets'
   AND membership->>'provider_id'<>'' AND domain_role->>'provider_id'<>'') IS NOT TRUE
  THEN RAISE EXCEPTION 'OCI_COMPLETION_RETIREMENT_CHANGED'; END IF;
  RETURN ARRAY['bootstrap_key','bootstrap_user','bootstrap_secret'];
 END IF;
 IF subject->>'user_ocid'=h->>'activation_user_ocid' OR subject->>'scim_id'=h->>'activation_scim_id'
 THEN RAISE EXCEPTION 'OCI_COMPLETION_RETIREMENT_CHANGED'; END IF;
 RETURN ARRAY['bootstrap_key','bootstrap_user','activation_user','bootstrap_secret'];
END $$;

-- Derive retirement from authenticated current-intent evidence while preserving
-- consent, protected identities and exact ordered receipt checks.
CREATE OR REPLACE FUNCTION public.otm_oci_completion_source(p_workspace text,p_tenancy uuid,p_operation uuid)
 RETURNS jsonb LANGUAGE plpgsql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE owner_step jsonb; membership jsonb; domain_role jsonb; done jsonb; frozen jsonb; g jsonb; h jsonb; proof jsonb; owner_value jsonb; key text; n integer:=0; retirement text[]; protected jsonb; manifest jsonb;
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
 IF done IS NULL THEN RAISE EXCEPTION 'OCI_COMPLETION_REQUIRED'; END IF;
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
  owner_step:=public.otm_oci_verified_setup(p_workspace,p_operation,'oci:user:owner');
  owner_value:=owner_step->'receipt';
  IF owner_value->'adopted'='true'::jsonb AND frozen->>'action'='create_tenancy' THEN
   membership:=public.otm_oci_verified_setup(p_workspace,p_operation,'oci:access:owner:group')->'receipt';
   domain_role:=public.otm_oci_verified_setup(p_workspace,p_operation,'oci:access:owner:role')->'receipt';
  END IF;
  protected:=protected||jsonb_build_array(owner_value);
 END IF;
 IF h IS NULL OR h->'child' IS DISTINCT FROM g->'signer'->'child' OR h->'scope' IS DISTINCT FROM g->'signer'->'subject'->'scope'
 THEN RAISE EXCEPTION 'OCI_COMPLETION_RETIREMENT_CHANGED'; END IF;
 retirement:=public.otm_oci_retirement_keys(frozen->>'action',h,owner_step,membership,domain_role);
 IF done->'retirement_checks' IS DISTINCT FROM to_jsonb(retirement)
  OR jsonb_typeof(done->'retirement_event_ids') IS DISTINCT FROM 'array'
 THEN RAISE EXCEPTION 'OCI_COMPLETION_REQUIRED'; END IF;
 IF jsonb_array_length(done->'retirement_event_ids')<>cardinality(retirement)
  OR (SELECT count(DISTINCT value) FROM jsonb_array_elements_text(done->'retirement_event_ids'))<>cardinality(retirement)
 THEN RAISE EXCEPTION 'OCI_COMPLETION_REQUIRED'; END IF;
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
