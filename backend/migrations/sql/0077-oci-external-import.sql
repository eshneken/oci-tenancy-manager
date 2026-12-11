-- Extend OCI registry, management and membership guards with distinct external-import evidence.

-- Verify the owner-inclusive adoption manifest against the current exact handoff and authorized action.
CREATE FUNCTION public.otm_oci_import_manifest(w text, t uuid, job uuid)
 RETURNS jsonb LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT a.data->'import_manifest'
 FROM public.otm_operation o
 JOIN public.otm_tenancy tenancy ON tenancy.workspace_id=o.workspace_id AND tenancy.id=t
 JOIN public.audit_event i ON i.workspace_id=o.workspace_id AND i.operation_id=o.id
  AND i.id=o.current_intent_event_id AND i.intent_revision=o.current_intent_revision
  AND i.kind='operation_intent'
 JOIN public.audit_event a ON a.workspace_id=o.workspace_id AND a.operation_id=o.id
  AND a.kind='onboarding_action' AND a.contract_version='oci-approval-1'
  AND a.actor_subject=o.responsible_actor_subject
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
  AND tenancy.origin='import' AND tenancy.kind='shared' AND tenancy.provider_mode='oci'
  AND tenancy.status='pending' AND tenancy.operation_id=o.id
  AND i.data->'intent'->>'onboarding_version'='5'
  AND i.data->'intent'->>'action'='import_tenancy'
  AND i.data->'intent'->>'import_adoption_contract'='import-adoption-1'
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

CREATE OR REPLACE FUNCTION public.otm_oci_management_source(p_workspace text,p_tenancy uuid,p_operation uuid,p_event uuid)
 RETURNS jsonb LANGUAGE plpgsql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE g jsonb; frozen jsonb; scope jsonb; proof jsonb; prepared jsonb; item record; key text; adopted boolean; required_keys text[];
BEGIN
 IF NOT pg_catalog.has_table_privilege(current_user,'public.otm_managed_object_binding','INSERT')
 THEN RAISE EXCEPTION 'OCI_WORKER_REQUIRED'; END IF;
 SELECT e.data,i.data->'intent' INTO g,frozen FROM public.audit_event e
 JOIN public.otm_operation o ON o.workspace_id=e.workspace_id AND o.id=e.operation_id
 JOIN public.audit_event i ON i.workspace_id=o.workspace_id AND i.operation_id=o.id
  AND i.id=o.current_intent_event_id AND i.intent_revision=o.current_intent_revision AND i.kind='operation_intent'
 JOIN public.otm_tenancy t ON t.workspace_id=o.workspace_id AND t.id=p_tenancy
 JOIN public.org_person p ON p.workspace_id=o.workspace_id
  AND p.id::text=i.data->'intent'->'target'->>'person_id' AND p.pending_operation_id=o.id
 WHERE e.workspace_id=p_workspace AND e.operation_id=p_operation AND e.id=p_event
  AND e.kind='onboarding_outcome' AND e.contract_version='oci-management-1'
  AND e.actor_subject='otm-worker:oci-onboarding'
  AND e.actor_snapshot='{"kind":"worker","subject":"oci-onboarding"}'::jsonb
  AND e.data->>'safe_code'='OCI_MANAGEMENT_REGISTERED'
  AND e.data->>'operation_id'=o.id::text AND e.data->>'intent_event_id'=i.id::text
  AND e.data->>'tenancy_id'=t.id::text
  AND o.kind='organization_action' AND o.state='queued' AND o.wait_reason='oci_finalize'
  AND i.data->'intent'->>'onboarding_version'='5'
  AND ((t.origin='create' AND i.data->'intent'->>'action'='create_tenancy')
   OR (t.origin='import' AND i.data->'intent'->>'action'='import_tenancy'
    AND i.data->'intent'->'oci_import_child'=e.data->'signer'->'child'
    AND i.data->'intent'->'oci_import_child'->>'tenancy_ocid'=t.tenancy_ocid))
  AND t.provider_mode='oci' AND t.status='pending' AND t.operation_id=o.id
  AND i.data->'intent'->>'pending_tenancy_id'=t.id::text
  AND t.parent_tenancy_ocid=i.data->'intent'->>'parent_tenancy_ocid'
  AND t.organization_id=i.data->'intent'->>'organization_id'
  AND t.baseline_version_id::text=i.data->'intent'->'baseline'->>'id'
  AND e.data->'required_users'->>'workspace_id'=t.workspace_id
  AND e.data->'required_users'->>'tenancy_ocid'=t.tenancy_ocid
  AND e.data->'required_users'->>'parent_tenancy_ocid'=t.parent_tenancy_ocid
  AND e.data->'required_users'->>'organization_id'=t.organization_id;
 IF g IS NULL OR jsonb_typeof(g->'source_event_ids') IS DISTINCT FROM 'array'
 THEN RAISE EXCEPTION 'OCI_MANAGEMENT_SOURCE_UNVERIFIED'; END IF;
 adopted:=COALESCE(frozen->>'import_adoption_contract'='import-adoption-1',false);
 IF adopted AND public.otm_oci_import_manifest(p_workspace,p_tenancy,p_operation) IS NULL
 THEN RAISE EXCEPTION 'OCI_IMPORT_MANIFEST_REQUIRED'; END IF;
 scope:=g->'signer'->'subject'->'scope';
 IF scope->>'tenancy_ocid' IS DISTINCT FROM g->'required_users'->>'tenancy_ocid'
  OR scope->>'parent_tenancy_ocid' IS DISTINCT FROM g->'required_users'->>'parent_tenancy_ocid'
  OR scope->>'domain_ocid' IS DISTINCT FROM g->'required_users'->>'domain_ocid'
  OR (SELECT count(*) FROM jsonb_array_elements_text(g->'source_event_ids'))<(CASE WHEN adopted THEN 9 ELSE 12 END)
  OR (SELECT count(*) FROM jsonb_array_elements_text(g->'source_event_ids'))<>
     (SELECT count(DISTINCT value) FROM jsonb_array_elements_text(g->'source_event_ids'))
 THEN RAISE EXCEPTION 'OCI_MANAGEMENT_SOURCE_UNVERIFIED'; END IF;
 FOR item IN SELECT value FROM jsonb_array_elements_text(g->'source_event_ids') LOOP
  SELECT e.data INTO proof FROM public.audit_event e JOIN public.otm_operation_step s
   ON s.workspace_id=e.workspace_id AND s.operation_id=e.operation_id AND s.evidence_event_id=e.id
   JOIN public.otm_operation o ON o.workspace_id=s.workspace_id AND o.id=s.operation_id
    AND o.current_intent_event_id=s.intent_event_id AND o.current_intent_revision=s.intent_revision
   WHERE e.workspace_id=p_workspace AND e.operation_id=p_operation AND e.id::text=item.value
    AND s.state='verified' AND s.effect_knowledge='known' AND s.command_kind='oci_onboarding'
    AND e.contract_version='oci-setup-1' AND e.kind='onboarding_outcome' AND e.data=s.last_outcome
    AND e.data->'plan'=s.inputs AND e.data->>'safe_code'='OCI_SETUP_VERIFIED'
    AND e.data->'plan'->'scope'=scope AND e.data->>'operation_id'=p_operation::text
    AND e.actor_subject='otm-worker:oci-onboarding'
    AND e.actor_snapshot='{"kind":"worker","subject":"oci-onboarding"}'::jsonb;
  IF proof IS NULL THEN RAISE EXCEPTION 'OCI_MANAGEMENT_SOURCE_UNVERIFIED'; END IF;
 END LOOP;
 required_keys:=ARRAY['oci:user:automation','oci:user:recovery',
  'oci:access:automation:group','oci:access:automation:role','oci:access:recovery:group',
  'oci:access:recovery:role','oci:access:automation:key','oci:set_recovery_password','oci:console:policy'];
 IF NOT adopted THEN required_keys:=required_keys||
  ARRAY['oci:user:owner','oci:access:owner:group','oci:access:owner:role']; END IF;
 FOREACH key IN ARRAY required_keys LOOP
  PERFORM public.otm_oci_verified_setup(p_workspace,p_operation,key);
  IF NOT EXISTS(SELECT 1 FROM public.otm_operation_step s WHERE s.workspace_id=p_workspace
   AND s.operation_id=p_operation AND s.step_key=key
   AND g->'source_event_ids' ? s.evidence_event_id::text)
  THEN RAISE EXCEPTION 'OCI_MANAGEMENT_SOURCE_UNVERIFIED'; END IF;
 END LOOP;
 IF EXISTS(SELECT 1 FROM public.otm_operation_step s WHERE s.workspace_id=p_workspace
  AND s.operation_id=p_operation AND s.step_key LIKE 'oci:baseline:%'
  AND (NOT (g->'source_event_ids' ? s.evidence_event_id::text)
   OR s.inputs->>'baseline_id' IS DISTINCT FROM frozen->'baseline'->>'id'))
 THEN RAISE EXCEPTION 'OCI_MANAGEMENT_SOURCE_UNVERIFIED'; END IF;
 -- Every fixed and tag-derived baseline object must have a verified source, including empty tag lists.
 IF (SELECT array_agg(value ORDER BY value) FROM (
      SELECT unnest(ARRAY['policy','quota','budget','namespace']) AS value
      UNION ALL SELECT prefix||(tag->>'key') FROM jsonb_array_elements(frozen->'baseline'->'content'->'tag_defaults') tag
       CROSS JOIN unnest(ARRAY['tag:','default:']) prefix
     ) expected) IS DISTINCT FROM
    (SELECT array_agg(s.inputs->'inputs'->>'logical_key' ORDER BY s.inputs->'inputs'->>'logical_key')
     FROM public.otm_operation_step s WHERE s.workspace_id=p_workspace AND s.operation_id=p_operation
      AND s.step_key LIKE 'oci:baseline:%' AND s.state='verified' AND s.effect_knowledge='known'
      AND s.intent_event_id=(g->>'intent_event_id')::uuid AND g->'source_event_ids' ? s.evidence_event_id::text)
 THEN RAISE EXCEPTION 'OCI_MANAGEMENT_BASELINE_INCOMPLETE'; END IF;
 proof:=public.otm_oci_verified_setup(p_workspace,p_operation,'oci:user:automation');
 IF g->'signer'->'subject' IS DISTINCT FROM proof->'receipt'
  OR g->'signer'->'request' IS DISTINCT FROM proof->'plan'->'inputs'->'request'
 THEN RAISE EXCEPTION 'OCI_MANAGEMENT_SOURCE_UNVERIFIED'; END IF;
 FOREACH key IN ARRAY ARRAY['group','role','key'] LOOP
  proof:=public.otm_oci_verified_setup(p_workspace,p_operation,'oci:access:automation:'||key);
  IF g->'signer'->key IS DISTINCT FROM proof->'receipt'
  THEN RAISE EXCEPTION 'OCI_MANAGEMENT_SOURCE_UNVERIFIED'; END IF;
 END LOOP;
 proof:=public.otm_oci_verified_setup(p_workspace,p_operation,'oci:set_recovery_password');
 IF g->'recovery' IS DISTINCT FROM proof->'receipt'
  OR g->'recovery_input' IS DISTINCT FROM proof->'plan'->'inputs'->'user'
  OR g->'recovery'->'subject' IS DISTINCT FROM
    public.otm_oci_verified_setup(p_workspace,p_operation,'oci:user:recovery')->'receipt'
 THEN RAISE EXCEPTION 'OCI_MANAGEMENT_SOURCE_UNVERIFIED'; END IF;
 SELECT e.data INTO prepared FROM public.otm_operation_step s JOIN public.audit_event e
  ON e.workspace_id=s.workspace_id AND e.operation_id=s.operation_id AND e.id=s.evidence_event_id
  JOIN public.otm_operation o ON o.workspace_id=s.workspace_id AND o.id=s.operation_id
   AND o.current_intent_event_id=s.intent_event_id AND o.current_intent_revision=s.intent_revision
  WHERE s.workspace_id=p_workspace AND s.operation_id=p_operation AND s.step_key='oci:prepare_automation'
   AND s.state='verified' AND s.effect_knowledge='known' AND e.data=s.last_outcome
   AND e.kind='onboarding_outcome' AND e.contract_version='oci-bootstrap-1'
   AND e.data->>'safe_code'='OCI_BOOTSTRAP_VERIFIED' AND e.actor_subject='otm-worker:oci-onboarding'
   AND e.actor_snapshot='{"kind":"worker","subject":"oci-onboarding"}'::jsonb;
 IF prepared IS NULL OR prepared->'reference' IS DISTINCT FROM g->'signer'->'credential'
  OR prepared->'preparation'->>'material_created_at' IS DISTINCT FROM g->'signer'->>'material_created_at'
  OR prepared->'preparation'->>'material_digest' IS DISTINCT FROM g->'signer'->>'material_digest'
 THEN RAISE EXCEPTION 'OCI_MANAGEMENT_SOURCE_UNVERIFIED'; END IF;
 FOREACH key IN ARRAY ARRAY['automation','recovery'] LOOP
  proof:=public.otm_oci_verified_setup(p_workspace,p_operation,'oci:user:'||key);
  IF g->'required_users'->key IS DISTINCT FROM jsonb_build_object(
   'domain_ocid',scope->>'domain_ocid','scim_resource_id',proof->'receipt'->>'scim_id',
   'provider_ocid',proof->'receipt'->>'user_ocid','user_name',proof->'receipt'->>'user_name')
  THEN RAISE EXCEPTION 'OCI_MANAGEMENT_SOURCE_UNVERIFIED'; END IF;
 END LOOP;
 IF frozen->>'action'='create_tenancy' AND NOT EXISTS(SELECT 1 FROM public.otm_operation_step s JOIN public.audit_event e
  ON e.workspace_id=s.workspace_id AND e.operation_id=s.operation_id AND e.id=s.evidence_event_id
  WHERE s.workspace_id=p_workspace AND s.operation_id=p_operation AND s.step_key='oci:create_child'
   AND s.state='verified' AND s.effect_knowledge='known' AND e.data=s.last_outcome
   AND e.contract_version='oci-creation-1' AND e.kind='onboarding_outcome'
   AND e.actor_subject='otm-worker:oci-onboarding'
   AND e.actor_snapshot='{"kind":"worker","subject":"oci-onboarding"}'::jsonb
   AND e.data->>'safe_code'='OCI_CREATE_VERIFIED' AND e.data->'child'=g->'signer'->'child')
 THEN RAISE EXCEPTION 'OCI_MANAGEMENT_SOURCE_UNVERIFIED'; END IF;
 RETURN g;
END $$;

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
   AND a.actor_subject=o.responsible_actor_subject AND a.actor_snapshot->>'kind' IS DISTINCT FROM 'worker'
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
     OR EXISTS (
      SELECT 1 FROM jsonb_array_elements(COALESCE(NULLIF(proof->'import_manifest'->'members','null'::jsonb),'[]'::jsonb)) AS expected
      WHERE NOT EXISTS (SELECT 1 FROM public.otm_tenancy_membership m
       WHERE m.workspace_id=OLD.workspace_id AND m.tenancy_id=OLD.id
        AND m.id::text=expected->>'association_id' AND m.person_id::text=expected->>'person_id'
        AND m.imported_access=expected->'access'
        AND m.status='active' AND m.operation_id IS NULL AND m.updated_at=NEW.verified_at)
     )
    THEN RAISE EXCEPTION 'OCI_COMPLETION_REQUIRED'; END IF;
    RETURN NEW;
   ELSIF OLD.status='active' AND NEW.status='active' THEN
    IF public.otm_oci_override_transition(OLD,NEW) OR public.otm_shared_member_transition(OLD,NEW)
      OR public.otm_oci_recovery_network_transition(OLD,NEW)
    THEN RETURN NEW; END IF;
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
 IF NEW.origin='import' THEN
  SELECT i.data->'intent',i.data->'intent'->'oci_import_child' INTO frozen,child
  FROM public.otm_operation o
  JOIN public.audit_event i ON i.workspace_id=o.workspace_id AND i.operation_id=o.id
   AND i.id=o.current_intent_event_id AND i.intent_revision=o.current_intent_revision
   AND i.kind='operation_intent'
  JOIN public.org_person p ON p.workspace_id=o.workspace_id AND p.pending_operation_id=o.id
   AND p.id::text=i.data->'intent'->'target'->>'person_id'
  JOIN public.otm_operation_step s ON s.workspace_id=o.workspace_id AND s.operation_id=o.id
   AND s.intent_revision=o.current_intent_revision AND s.intent_event_id=i.id
   AND s.step_key='oci:prepare_bootstrap' AND s.command_kind='oci_onboarding'
   AND s.state='verified' AND s.effect_knowledge='known'
  JOIN public.audit_event b ON b.workspace_id=s.workspace_id AND b.operation_id=s.operation_id
   AND b.id=s.evidence_event_id AND b.data=s.last_outcome
   AND b.contract_version='oci-bootstrap-1' AND b.actor_subject='otm-worker:oci-onboarding'
   AND b.data->>'safe_code'='OCI_BOOTSTRAP_VERIFIED'
  WHERE o.workspace_id=NEW.workspace_id AND o.id=NEW.operation_id
   AND o.kind='organization_action' AND o.state IN ('queued','running','waiting','needs_attention')
   AND i.data->'intent'->>'onboarding_version'='5'
   AND i.data->'intent'->>'action'='import_tenancy'
   AND NOT (i.data->'intent' ? 'oci_creation_request')
   AND i.data->'intent'->>'pending_tenancy_id'=NEW.id::text
   AND i.data->'intent'->'target'->>'tenancy_ocid'=NEW.tenancy_ocid
   AND i.data->'intent'->'oci_import_child'->>'request_key'=o.id::text
   AND i.data->'intent'->'oci_import_child'->>'tenancy_ocid'=NEW.tenancy_ocid
   AND EXISTS(SELECT 1 FROM public.audit_event r WHERE r.workspace_id=o.workspace_id
    AND r.operation_id=o.id AND r.kind='onboarding_outcome'
    AND r.contract_version='oci-registry-pending-1' AND r.actor_subject='otm-worker:oci-onboarding'
    AND r.actor_snapshot='{"kind":"worker","subject":"oci-onboarding"}'::jsonb
    AND r.data->>'intent_event_id'=i.id::text AND r.data->>'creation_event_id'=i.id::text
    AND r.data->>'tenancy_id'=NEW.id::text AND r.data->'child'=i.data->'intent'->'oci_import_child');
 ELSE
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
 END IF;
 IF frozen IS NULL OR child IS NULL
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

CREATE OR REPLACE FUNCTION public.otm_oci_worker_evidence_guard() RETURNS trigger LANGUAGE plpgsql
 SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE protected boolean := false; mode text;
BEGIN
 IF TG_TABLE_NAME='audit_event' THEN
  protected := (NEW.kind='organization_action_outcome' AND NEW.data->>'provider_mode'='oci')
    OR (NEW.kind='onboarding_outcome' AND NEW.contract_version LIKE 'oci-%')
    OR NEW.kind='signing_key_outcome'
    OR (NEW.kind='recovery_network_outcome' AND NEW.data->'snapshot'->>'provider_mode'='oci')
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
      AND (public.otm_oci_override_transition(OLD,NEW) OR public.otm_shared_member_transition(OLD,NEW)
       OR public.otm_oci_recovery_network_transition(OLD,NEW))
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
  -- The pending-owner trigger independently checks the exact approved association and columns.
  IF NEW.status='pending' AND NEW.imported_access IS NOT NULL
     AND public.otm_oci_import_manifest(NEW.workspace_id,NEW.tenancy_id,NEW.operation_id) IS NOT NULL
  THEN protected := false; END IF;
 END IF;
 IF protected AND NOT pg_catalog.has_table_privilege(current_user,
     'public.otm_managed_object_binding','INSERT')
 THEN RAISE EXCEPTION 'OCI_WORKER_REQUIRED'; END IF;
 RETURN NEW;
END $$;
