-- Existing canonical-binding INSERT privilege distinguishes worker/migration from API roles.
-- No extra login, secret or privileged SECURITY DEFINER function is introduced.
CREATE FUNCTION public.otm_oci_worker_evidence_guard() RETURNS trigger LANGUAGE plpgsql
 SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE protected boolean := false; mode text;
BEGIN
 IF TG_TABLE_NAME='audit_event' THEN
  protected := NEW.kind='onboarding_outcome' AND NEW.contract_version LIKE 'oci-%';
 ELSIF TG_TABLE_NAME='otm_operation_step' THEN
  protected := NEW.command_kind='oci_onboarding';
  IF TG_OP='UPDATE' THEN protected := protected OR OLD.command_kind='oci_onboarding'; END IF;
 ELSIF TG_TABLE_NAME='otm_tenancy' THEN
  protected := NEW.provider_mode='oci';
  IF TG_OP='UPDATE' THEN protected := protected OR OLD.provider_mode='oci'; END IF;
 ELSIF TG_TABLE_NAME='otm_tenancy_membership' THEN
  SELECT provider_mode INTO mode FROM public.otm_tenancy
   WHERE workspace_id=NEW.workspace_id AND id=NEW.tenancy_id;
  protected := mode IS DISTINCT FROM 'simulated';
  IF TG_OP='UPDATE' THEN
   SELECT provider_mode INTO mode FROM public.otm_tenancy
    WHERE workspace_id=OLD.workspace_id AND id=OLD.tenancy_id;
   protected := protected OR mode IS DISTINCT FROM 'simulated';
  END IF;
 END IF;
 IF protected AND NOT pg_catalog.has_table_privilege(current_user,
     'public.otm_managed_object_binding','INSERT')
 THEN RAISE EXCEPTION 'OCI_WORKER_REQUIRED'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER oci_worker_evidence_guard BEFORE INSERT ON public.audit_event
 FOR EACH ROW EXECUTE FUNCTION public.otm_oci_worker_evidence_guard();
CREATE TRIGGER oci_worker_step_guard BEFORE INSERT OR UPDATE ON public.otm_operation_step
 FOR EACH ROW EXECUTE FUNCTION public.otm_oci_worker_evidence_guard();
CREATE TRIGGER oci_worker_registry_guard BEFORE INSERT OR UPDATE ON public.otm_tenancy
 FOR EACH ROW EXECUTE FUNCTION public.otm_oci_worker_evidence_guard();
CREATE TRIGGER oci_worker_membership_guard BEFORE INSERT OR UPDATE ON public.otm_tenancy_membership
 FOR EACH ROW EXECUTE FUNCTION public.otm_oci_worker_evidence_guard();
