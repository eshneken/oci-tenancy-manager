-- Admit OCI checks only for active registered children with worker-owned connection evidence.
-- Legacy snapshots omit provider mode. Outcome and attempt guards are unchanged.
CREATE OR REPLACE FUNCTION public.otm_user_presence_check_guard() RETURNS trigger LANGUAGE plpgsql
 SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE item jsonb; subject jsonb; i integer;
BEGIN
 IF TG_OP='INSERT' THEN
  IF NEW.state<>'queued' OR NEW.attempt_number<>0 OR NEW.attempt_id IS NOT NULL
     OR NEW.started_at IS NOT NULL OR NEW.checked_at IS NOT NULL
     OR NEW.results IS NOT NULL OR NEW.evidence_event_id IS NOT NULL
  THEN RAISE EXCEPTION 'PRESENCE_CHECK_INITIAL_REQUIRED'; END IF;
  IF NOT EXISTS(SELECT 1 FROM public.otm_operation o
     JOIN public.audit_event e ON e.workspace_id=o.workspace_id AND e.operation_id=o.id
      AND e.id=o.current_intent_event_id AND e.intent_revision=o.current_intent_revision
     JOIN public.otm_tenancy t ON t.workspace_id=o.workspace_id AND t.id=NEW.tenancy_id
     JOIN public.otm_user_presence_connection c ON c.workspace_id=t.workspace_id AND c.tenancy_id=t.id
      AND c.id::text=NEW.context->>'connection_id' AND c.state='active'
     WHERE o.workspace_id=NEW.workspace_id AND o.id=NEW.operation_id
      AND o.kind='required_user_check' AND o.state='queued' AND NEW.created_at=o.accepted_at
      AND e.kind='operation_intent' AND e.data->'intent'->>'kind'='required_user_check'
      AND e.data->'intent'->'snapshot'=NEW.context
      AND e.data->'intent'->>'context_hash'=NEW.context_hash
      AND t.status='active' AND t.operation_id IS NULL
      AND t.provider_mode=COALESCE(NEW.context->>'provider_mode','simulated')
      AND t.id::text=NEW.context->>'tenancy_id'
      AND t.revision::text=NEW.context->>'tenancy_revision'
      AND c.provider_mode=t.provider_mode AND c.revision::text=NEW.context->>'connection_revision'
      AND (t.provider_mode='simulated' OR (
       t.provider_mode='oci' AND c.contract_version='oci-managed-connection-1'
       AND EXISTS (SELECT 1 FROM public.audit_event g
        WHERE g.workspace_id=c.workspace_id AND g.operation_id=c.created_operation_id
         AND g.id=c.source_evidence_event_id AND g.kind='onboarding_outcome'
         AND g.contract_version='oci-management-1' AND g.actor_subject='otm-worker:oci-onboarding'
         AND g.data->>'safe_code'='OCI_MANAGEMENT_REGISTERED'
         AND g.data->>'tenancy_id'=t.id::text AND g.data->>'connection_id'=c.id::text)
      )))
  THEN RAISE EXCEPTION 'PRESENCE_CHECK_SOURCE_UNVERIFIED'; END IF;
  RETURN NEW;
 END IF;
 IF (to_jsonb(NEW)-'state'-'attempt_id'-'attempt_number'-'started_at'-'checked_at'-'results'-'evidence_event_id')
    IS DISTINCT FROM
    (to_jsonb(OLD)-'state'-'attempt_id'-'attempt_number'-'started_at'-'checked_at'-'results'-'evidence_event_id')
    OR OLD.state NOT IN ('queued','reading')
 THEN RAISE EXCEPTION 'PRESENCE_CHECK_IMMUTABLE'; END IF;
 IF NEW.state='reading' THEN
  IF NEW.attempt_number<>OLD.attempt_number+1 OR NEW.attempt_id IS NOT DISTINCT FROM OLD.attempt_id
  THEN RAISE EXCEPTION 'PRESENCE_CHECK_ATTEMPT_INVALID'; END IF;
  RETURN NEW;
 END IF;
 IF OLD.state<>'reading' OR NEW.state NOT IN ('complete','unavailable','superseded')
    OR NEW.attempt_id IS DISTINCT FROM OLD.attempt_id
    OR NEW.attempt_number<>OLD.attempt_number OR NEW.started_at IS DISTINCT FROM OLD.started_at
 THEN RAISE EXCEPTION 'PRESENCE_CHECK_ATTEMPT_INVALID'; END IF;
 IF NOT EXISTS(SELECT 1 FROM public.audit_event e JOIN public.otm_operation o
    ON o.workspace_id=e.workspace_id AND o.id=e.operation_id
    WHERE e.workspace_id=NEW.workspace_id AND e.operation_id=NEW.operation_id
      AND e.id=NEW.evidence_event_id AND e.kind='required_user_check_outcome'
      AND o.kind='required_user_check' AND o.state='running'
      AND e.contract_version='user-presence-check-1' AND e.at=NEW.checked_at
      AND e.data->>'operation_id'=NEW.operation_id::text
      AND e.data->>'tenancy_id'=NEW.tenancy_id::text
      AND e.data->>'context_hash'=NEW.context_hash AND e.data->>'state'=NEW.state
      AND (e.data->>'started_at')::timestamptz=NEW.started_at AND e.data->'results'=NEW.results)
 THEN RAISE EXCEPTION 'PRESENCE_CHECK_EVIDENCE_INVALID'; END IF;
 FOR i IN 0..1 LOOP
  item := NEW.results->i; subject := NEW.context->'subjects'->i;
  IF item->'target' IS DISTINCT FROM subject
    OR item->'context'->>'workspace_id' IS DISTINCT FROM NEW.workspace_id
    OR item->'context'->>'operation_id' IS DISTINCT FROM NEW.operation_id::text
    OR item->'context'->>'attempt_id' IS DISTINCT FROM NEW.attempt_id::text
    OR item->'context'->>'execution_generation' IS DISTINCT FROM NEW.attempt_number::text
    OR item->'context'->>'connection_id' IS DISTINCT FROM NEW.context->>'connection_id'
    OR item->'context'->>'connection_revision' IS DISTINCT FROM NEW.context->>'connection_revision'
    OR NEW.state='superseded' AND item->>'state' IS DISTINCT FROM 'unknown'
  THEN RAISE EXCEPTION 'PRESENCE_CHECK_RESULT_SCOPE_INVALID'; END IF;
 END LOOP;
 RETURN NEW;
END $$;

-- Operator audit writes must never impersonate the worker that performed a provider check.
CREATE FUNCTION public.otm_presence_worker_audit_guard() RETURNS trigger LANGUAGE plpgsql
 SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
 IF NEW.kind='required_user_check_outcome' AND NOT pg_catalog.has_table_privilege(
   current_user,'public.otm_managed_object_binding','INSERT')
 THEN RAISE EXCEPTION 'OCI_WORKER_REQUIRED'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER presence_worker_audit_guard BEFORE INSERT ON public.audit_event
 FOR EACH ROW WHEN (NEW.kind='required_user_check_outcome')
 EXECUTE FUNCTION public.otm_presence_worker_audit_guard();
