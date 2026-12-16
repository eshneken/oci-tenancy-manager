-- Existing workspaces require an authenticated full upload to establish trust.
ALTER TABLE public.org_workspace ADD COLUMN manual_seed_feed_id UUID;
ALTER TABLE public.org_workspace ADD CONSTRAINT fk_org_manual_seed
    FOREIGN KEY (id, manual_seed_feed_id) REFERENCES public.org_feed(workspace_id, id)
    DEFERRABLE INITIALLY DEFERRED;
