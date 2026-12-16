-- Apply as owner after migration to a dedicated non-inheriting otm_org_feed login.
GRANT USAGE ON SCHEMA public TO otm_org_feed;
GRANT SELECT ON public.alembic_version, public.org_workspace TO otm_org_feed;
GRANT UPDATE (proposed_version_id, applied_version_id) ON public.org_workspace TO otm_org_feed;
GRANT SELECT, INSERT ON public.org_feed, public.org_person, public.org_version,
    public.org_member, public.org_recommendation TO otm_org_feed;
GRANT INSERT ON public.audit_event TO otm_org_feed;
GRANT UPDATE (state, diagnostics, proposed_version_id, applied_version_id)
    ON public.org_feed TO otm_org_feed;
GRANT UPDATE (sealed) ON public.org_version TO otm_org_feed;
GRANT UPDATE (directory_status, setup_required, setup_episode_id, removed_capture_at)
    ON public.org_person TO otm_org_feed;
GRANT UPDATE (last_seen_at, version_id, status, resolved_at, resolution)
    ON public.org_recommendation TO otm_org_feed;
GRANT SELECT (person_id, workspace_id, status) ON public.otm_tenancy_membership TO otm_org_feed;
