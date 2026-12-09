-- Publish from the verified exact-user install and retained Console/grant evidence.
-- Recovery repair leaves interactive sign-in verification to the operator.
CREATE OR REPLACE FUNCTION public.otm_recovery_same_password_proof(w text, t uuid, job_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT e.data FROM public.otm_operation o
 JOIN public.otm_tenancy child ON child.workspace_id=o.workspace_id AND child.id=t
  AND child.operation_id=o.id AND child.provider_mode='oci' AND child.status='active'
 JOIN public.audit_event i ON i.workspace_id=o.workspace_id AND i.operation_id=o.id
  AND i.id=o.current_intent_event_id AND i.intent_revision=o.current_intent_revision
  AND i.kind='operation_intent' AND i.contract_version='recovery-network-repair-1'
  AND i.actor_subject=o.initiating_actor_subject
 JOIN public.audit_event e ON e.workspace_id=o.workspace_id AND e.operation_id=o.id
  AND e.kind='onboarding_outcome' AND e.contract_version='oci-recovery-replacement-1'
  AND e.actor_subject='otm-worker:recovery-replacement'
  AND e.actor_snapshot='{"kind":"worker","subject":"recovery-replacement"}'::jsonb
 JOIN public.otm_operation_step s ON s.workspace_id=o.workspace_id AND s.operation_id=o.id
  AND s.intent_revision=o.current_intent_revision AND s.intent_event_id=i.id
  AND s.step_key='oci:recovery_replace:install' AND s.command_kind='oci_onboarding'
  AND s.state='verified' AND s.effect_knowledge='known'
 JOIN public.audit_event a ON a.workspace_id=o.workspace_id AND a.operation_id=o.id
  AND a.id=s.evidence_event_id AND a.data=s.last_outcome
  AND a.kind='onboarding_outcome' AND a.contract_version='oci-recovery-replacement-step-1'
  AND a.actor_subject=e.actor_subject AND a.actor_snapshot=e.actor_snapshot
 WHERE o.workspace_id=w AND o.id=job_id
  AND o.kind='recovery_network_repair' AND o.state IN ('running','succeeded') AND o.effect_knowledge='known'
  AND i.data->'intent'->'full_replacement'='true'::jsonb
  AND i.data->'intent'->'snapshot'->>'tenancy_id'=child.id::text
  AND i.data->'intent'->'snapshot'->'subjects'->1=e.data->'prior'->'location'->'target'
  AND e.data->'next'->'location'->'target'->>'tenancy_id'=child.id::text
  AND e.data->'next'->>'operation_id'=o.id::text
  AND a.data->'verified'='true'::jsonb
  AND e.data->'result'->'installation'=a.data->'receipt'
  AND a.data->'receipt'->'subject'=e.data->'result'->'subject'
  AND length(a.data->'receipt'->>'revision')>0
  AND (a.data->'receipt'->>'password_set_at')::timestamptz
     >(a.data->'receipt'->>'previous_password_set_at')::timestamptz
  AND a.data->'receipt'->'reference'=e.data->'result'->'current'
  AND e.data->'plan'->'previous'=e.data->'result'->'current'
  AND e.data->'next'->>'version'=e.data->'prior'->>'version'
  AND e.data->'result'->'current'->>'version_number'=e.data->'next'->>'version'
  AND e.data->'result'->'current'->>'secret_ocid'=e.data->'prior'->'location'->>'secret_reference'
  AND e.data->'next'->'location'->>'secret_reference'=e.data->'prior'->'location'->>'secret_reference'
  AND a.data->>'attempt_id'=s.current_attempt_id::text
  AND NOT EXISTS (
   SELECT 1 FROM (VALUES
    ('create','subject'),('grant_group','group'),('grant_role','role'),
    ('console_policy','console')
   ) AS required(phase, field)
   WHERE NOT EXISTS (SELECT 1 FROM public.otm_operation_step verified
    JOIN public.audit_event proof ON proof.workspace_id=verified.workspace_id
     AND proof.operation_id=verified.operation_id AND proof.id=verified.evidence_event_id
     AND proof.kind='onboarding_outcome' AND proof.contract_version='oci-recovery-replacement-step-1'
     AND proof.actor_subject=e.actor_subject AND proof.actor_snapshot=e.actor_snapshot
     AND proof.data=verified.last_outcome AND proof.data->'verified'='true'::jsonb
    WHERE verified.workspace_id=o.workspace_id AND verified.operation_id=o.id
     AND verified.intent_event_id=i.id AND verified.intent_revision=o.current_intent_revision
     AND verified.step_key='oci:recovery_replace:'||required.phase
     AND verified.state='verified' AND verified.effect_knowledge='known'
     AND proof.data->'receipt'=e.data->'result'->required.field)
  )
  AND e.at=(e.data->>'verified_at')::timestamptz
  AND pg_catalog.has_table_privilege(current_user,'public.otm_managed_object_binding','INSERT')
$$;
