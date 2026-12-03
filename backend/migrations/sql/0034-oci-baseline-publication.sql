-- Publication is recipe metadata only; this change does not qualify or enable OCI mutation.
ALTER TABLE public.otm_baseline_version DROP CONSTRAINT ck_baseline_qualification;
ALTER TABLE public.otm_baseline_version ADD CONSTRAINT ck_baseline_qualification CHECK (
 (published_at IS NULL AND publication_mode IS NULL AND published_by_name IS NULL) OR
 (published_at IS NOT NULL AND publication_mode IS NOT NULL AND publication_mode IN ('simulated','oci') AND published_by_name IS NOT NULL)
);
CREATE OR REPLACE FUNCTION public.otm_guard_default_baseline() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $$
BEGIN
 IF NEW.current_baseline_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM public.otm_baseline_version WHERE workspace_id=NEW.id AND id=NEW.current_baseline_id AND published_at IS NOT NULL AND publication_mode IN ('simulated','oci')) THEN
  RAISE EXCEPTION 'published scoped baseline required' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END;
$$;
