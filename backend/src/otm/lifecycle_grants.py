"""Shared least-privilege workflow grants for the API and native worker."""


# Only fixed deployment roles may receive these privileges. Authentication tables and
# runtime login creation remain separate because hosted and laptop sign-in differ.
def grant_lifecycle(connection, *, hosted):
    # Only substitute literal role tokens in constant SQL. No caller supplies an identifier.
    def grant(statement):
        if hosted:
            statement = statement.replace("otm_local_api", "otm_api").replace(
                "otm_local_worker", "otm_worker"
            )
        connection.exec_driver_sql(statement)

    grant("REVOKE UPDATE(current_baseline_id) ON public.org_workspace FROM otm_local_api")
    grant(
        "GRANT UPDATE(published_by,published_at,published_by_name,publication_mode) "
        "ON public.otm_baseline_version TO otm_local_api"
    )
    grant("GRANT SELECT ON public.otm_baseline_version TO otm_local_api")
    grant(
        "GRANT INSERT(id,workspace_id,version_number,based_on_id,schema_version,policy_st"
        "atements,quota_statements,monthly_budget_amount,budget_currency,budget_period,ta"
        "g_namespace,tag_defaults,content_hash,edit_revision,created_by,created_at) ON pu"
        "blic.otm_baseline_version TO otm_local_api"
    )
    grant(
        "GRANT UPDATE(policy_statements,quota_statements,monthly_budget_amount,budget_cur"
        "rency,budget_period,tag_namespace,tag_defaults,content_hash,edit_revision) ON pu"
        "blic.otm_baseline_version TO otm_local_api"
    )

    # Organization may append immutable versions and advance guarded heads,
    # never delete history.
    grant(
        "GRANT SELECT,INSERT ON public.org_workspace,public.org_person,public.org_feed,"
        "public.org_version,public.org_member TO otm_local_api"
    )
    grant(
        "GRANT UPDATE(proposed_version_id,applied_version_id,configuration_id,configurati"
        "on,manual_seed_feed_id,registry_revision) "
        "ON public.org_workspace TO otm_local_api"
    )
    grant(
        "GRANT UPDATE(state,diagnostics,proposed_version_id,applied_version_id) "
        "ON public.org_feed TO otm_local_api"
    )
    grant("GRANT UPDATE(sealed) ON public.org_version TO otm_local_api")
    # Admission appends native jobs; cancellation can finish only operation metadata.
    grant("REVOKE UPDATE ON public.otm_operation_step FROM otm_local_api")
    grant("GRANT INSERT ON public.otm_operation_step TO otm_local_api")
    grant(
        "GRANT UPDATE(inputs,state,last_outcome,verified_at,evidence_event_id,"
        "attempt_number,current_attempt_id) ON public.otm_operation_step TO otm_local_api"
    )
    grant("GRANT INSERT ON public.otm_operation TO otm_local_api")
    # Taking responsibility changes only the live owner, preserving original intent.
    grant("GRANT UPDATE(responsible_actor_subject) ON public.otm_operation TO otm_local_api")
    grant(
        "GRANT UPDATE(state,stage,wait_reason,completed_at,updated_at,revision) "
        "ON public.otm_operation TO otm_local_api"
    )
    grant(
        "GRANT SELECT,INSERT ON"
        " public.procrastinate_jobs,public.procrastinate_events TO"
        " otm_local_api"
    )
    grant(
        "GRANT USAGE,SELECT ON SEQUENCE"
        " public.procrastinate_jobs_id_seq,"
        "public.procrastinate_events_id_seq TO otm_local_api"
    )
    grant(
        "GRANT SELECT,INSERT ON public.org_recommendation,public.otm_tenancy,public.otm_t"
        "enancy_membership TO otm_local_api"
    )
    grant(
        "GRANT UPDATE(directory_status,setup_required,setup_episode_id,removed_capture_at"
        ",pending_operation_id) ON public.org_person TO otm_local_api"
    )
    grant(
        "GRANT UPDATE(status,resolved_at,resolution,last_seen_at,version_id,operation_id)"
        " ON public.org_recommendation TO otm_local_api"
    )
    grant(
        "GRANT UPDATE(baseline_version_id,operation_id,last_operation_id,status,updated_at,"
        "revision) ON publi"
        "c.otm_tenancy TO otm_local_api"
    )
    grant(
        "GRANT UPDATE(status,person_id,operation_id,updated_at,revision,imported_access,"
        "user_ocid,compartment_ocid,compartment_name) ON public.otm_te"
        "nancy_membership TO otm_local_api"
    )
    grant(
        "GRANT SELECT ON"
        " public.otm_administrator,public.otm_operation,"
        "public.otm_operation_step,public.audit_event TO"
        " otm_local_worker"
    )
    grant(
        "GRANT"
        " UPDATE(state,stage,wait_reason,effect_knowledge,revision,"
        "updated_at,completed_at) ON public.otm_operation TO"
        " otm_local_worker"
    )
    grant("GRANT INSERT,UPDATE ON public.otm_operation_step TO otm_local_worker")
    grant("GRANT INSERT ON public.audit_event TO otm_local_worker")
    grant(
        "GRANT SELECT,INSERT,UPDATE,DELETE ON"
        " public.procrastinate_jobs,public.procrastinate_events,"
        "public.procrastinate_workers,"
        "public.procrastinate_periodic_defers TO otm_local_worker"
    )
    grant(
        "GRANT USAGE,SELECT ON SEQUENCE"
        " public.procrastinate_jobs_id_seq,"
        "public.procrastinate_events_id_seq,"
        "public.procrastinate_workers_id_seq,"
        "public.procrastinate_periodic_defers_id_seq TO"
        " otm_local_worker"
    )
    # The worker may lock the immutable administrator ID but cannot change grant identity.
    grant("GRANT UPDATE(id) ON public.otm_administrator TO otm_local_worker")
    grant(
        "GRANT SELECT ON public.otm_baseline_version,public.org_workspace,public.org_feed,"
        "public.org_version,public.o"
        "rg_member,public.org_person,public.org_recommendation,public.otm_tenancy,public."
        "otm_tenancy_membership TO otm_local_worker"
    )
    grant("GRANT UPDATE(registry_revision) ON public.org_workspace TO otm_local_worker")
    grant(
        "GRANT UPDATE(status,resolved_at,resolution,operation_id) "
        "ON public.org_recommendation TO otm_local_worker"
    )
    grant(
        "GRANT INSERT ON public.org_recommendation,public.otm_tenancy_membership TO otm_l"
        "ocal_worker"
    )
    grant(
        # Pending OCI registration follows a verified work request with SQL scope guards.
        "GRANT INSERT(id,workspace_id,name,tenancy_ocid,parent_tenancy_ocid,"
        "organization_id,home_region,kind,status,provider_mode,origin,revision,"
        "operation_id,last_operation_id,baseline_version_id,created_at,updated_at) "
        "ON public.otm_tenancy TO otm_local_worker"
    )
    grant(
        # Verified last-association cleanup may create a new directory setup episode.
        "GRANT UPDATE(directory_status,pending_operation_id,removed_capture_at,"
        "setup_required,setup_episode_id) ON public"
        ".org_person TO otm_local_worker"
    )
    grant(
        "GRANT UPDATE(verified_baseline_version_id,configuration_verified_at,"
        "configuration_observation,"
        "status,name,home_region,verified_at,operation_id,updated_at,revision)"
        " "
        "ON public.otm_"
        "tenancy TO otm_local_worker"
    )
    grant(
        # Verified ownership transfer may retain the exact identity as a member.
        "GRANT UPDATE(status,role,user_ocid,compartment_ocid,operation_id,updated_at,"
        "revision,cleanup_required) ON public.otm_tenancy_membership TO otm_local_worker"
    )
    grant(
        "GRANT SELECT,INSERT ON "
        "public.otm_tenancy_configuration,public.otm_configuration_plan,public.otm_c"
        "onfiguration_plan_target TO otm_local_api"
    )
    grant("GRANT UPDATE(desired_configuration_id) ON public.otm_tenancy TO otm_local_api")
    grant(
        "GRANT UPDATE(revision,updated_at,operation_id) ON "
        "public.otm_configuration_plan TO otm_local_api"
    )
    grant(
        "GRANT "
        "UPDATE(policy_choice,quota_choice,reviewed_by,reviewed_at,accepted_configur"
        "ation_id) ON public.otm_configuration_plan_target TO otm_local_api"
    )
    grant("GRANT SELECT ON public.otm_tenancy_configuration TO otm_local_worker")
    grant(
        "GRANT UPDATE(last_verified_configuration_id,desired_configuration_id) "
        "ON public.otm_tenancy TO otm_local_worker"
    )
    # Check history stays append-only; API reads and workers insert nonidentity fields.
    grant("GRANT SELECT ON public.otm_configuration_check TO otm_local_api,otm_local_worker")
    grant(
        "GRANT INSERT(id,workspace_id,tenancy_id,operation_id,contract_version,started_at,"
        "checked_at,context,context_hash,state,results,evidence_event_id) "
        "ON public.otm_configuration_check TO otm_local_worker"
    )
    # Lifecycle email freezes immutable intent; runtime writers change only delivery heads.
    grant("GRANT SELECT,INSERT ON public.otm_notification_outbox TO otm_local_api,otm_local_worker")
    grant(
        "GRANT UPDATE(state,safe_code,updated_at) ON public.otm_notification_outbox "
        "TO otm_local_api"
    )
    grant(
        "GRANT UPDATE(state,attempts,attempt_id,last_attempt_at,next_attempt_at,sent_at,"
        "safe_code,updated_at) ON public.otm_notification_outbox TO otm_local_worker"
    )
    # API admits bounded financial heads; only workers publish immutable observations.
    grant("GRANT SELECT,INSERT ON public.otm_financial_collection TO otm_local_api")
    grant("GRANT SELECT ON public.otm_financial_collection TO otm_local_worker")
    grant(
        "GRANT UPDATE(state,attempts,attempt_id,next_attempt_at,safe_code,updated_at) "
        "ON public.otm_financial_collection TO otm_local_worker"
    )
    grant("GRANT SELECT ON public.otm_financial_observation TO otm_local_api,otm_local_worker")
    grant("GRANT INSERT ON public.otm_financial_observation TO otm_local_worker")
    grant(
        "GRANT SELECT(id,workspace_id,issuer,subject,entitlement_reference,"
        "entitlement_revision,"
        "expires_at,revoked_at,idle_timeout_seconds,last_seen_at),UPDATE(id) "
        "ON public.otm_admin_session TO otm_local_worker"
    )
    # Identity mappings are worker-owned; APIs can read but cannot grant/rebind access.
    grant("GRANT SELECT ON public.otm_managed_object_binding TO otm_local_api,otm_local_worker")
    grant(
        "GRANT INSERT,UPDATE(state,retired_operation_id,updated_at) "
        "ON public.otm_managed_object_binding TO otm_local_worker"
    )
    grant("GRANT SELECT ON public.otm_user_presence_connection TO otm_local_api,otm_local_worker")
    grant(
        "GRANT INSERT,UPDATE(state,retired_operation_id,updated_at,"
        "automation_binding_id,revision) "
        "ON public.otm_user_presence_connection TO otm_local_worker"
    )
    grant("GRANT SELECT ON public.otm_user_presence_check TO otm_local_api,otm_local_worker")
    grant(
        "GRANT "
        "INSERT(operation_id,workspace_id,tenancy_id,context,context_hash,"
        "state,attempt_number,created_at) ON public.otm_user_presence_check "
        "TO otm_local_api"
    )
    grant(
        "GRANT USAGE,SELECT ON SEQUENCE "
        "public.otm_user_presence_check_acquisition_sequence_seq TO otm_local_api"
    )
    grant(
        "GRANT "
        "UPDATE(state,attempt_id,attempt_number,started_at,checked_at,results,"
        "evidence_event_id) ON public.otm_user_presence_check TO otm_local_worker"
    )
    # Password setup admits its child operation atomically in the lifecycle transaction.
    grant("GRANT INSERT ON public.otm_operation TO otm_local_worker")
    # Recovery grants/versions are append-only; only workers can stage verified custody.
    grant(
        "GRANT SELECT ON public.otm_credential,public.otm_credential_version,"
        "public.otm_human_access_grant TO otm_local_api,otm_local_worker"
    )
    grant("GRANT INSERT ON public.otm_credential,public.otm_credential_version TO otm_local_worker")
    grant("GRANT INSERT ON public.otm_human_access_grant TO otm_local_api")
    grant(
        "GRANT UPDATE(state,exposure_generation,first_disclosure_at,rotation_due_at,"
        "active_window_grant_id,rotation_operation_id,updated_at) "
        "ON public.otm_credential TO otm_local_api"
    )
    grant(
        "GRANT "
        "UPDATE(state,generation,current_version_id,staged_version_id,location,location_hash,"
        "first_disclosure_at,rotation_due_at,active_window_grant_id,updated_at,"
        "principal_binding_id,rotation_operation_id) "
        "ON public.otm_credential TO otm_local_worker"
    )
    # APIs may request a pause; only workers may create or switch managed key heads.
    grant("GRANT SELECT ON public.otm_signing_credential TO otm_local_api,otm_local_worker")
    grant("GRANT UPDATE(state,updated_at) ON public.otm_signing_credential TO otm_local_api")
    grant(
        "GRANT INSERT,UPDATE(current_key,current_hash,generation,state,retire_at,"
        "rotation_operation_id,updated_at,principal_binding_id,target,target_hash) "
        "ON public.otm_signing_credential "
        "TO otm_local_worker"
    )
