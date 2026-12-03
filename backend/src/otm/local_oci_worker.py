"""Consume only explicit OCI creation references on the isolated laptop workspace queue."""

import os
from datetime import UTC, datetime
from pathlib import Path

import procrastinate
from psycopg.conninfo import make_conninfo

from otm.local_development import database_url, read_state
from otm.local_oci import validate_local_oci
from otm.local_oci_creation import compose_laptop_creation
from otm.maintenance import maintenance_engine, require_runtime_role
from otm.operations.runner import (
    register_organization_task,
    register_recovery_password_task,
    register_signing_key_task,
)
from otm.secrets.directory import DirectorySecrets
from otm.settings import load_settings
from otm.storage.enqueue import ORGANIZATION_TASK, InspectionEnqueuer, workspace_queue


# Bind the direct entry point to the same private installation and worker URL as the launcher.
def require_oci_worker_installation(settings):
    config = Path(os.environ["OTM_APPLICATION_CONFIG"])
    DirectorySecrets(config.parent)
    state = read_state(config.parent)
    if (
        state.provider_mode != "oci"
        or settings != load_settings(config)
        or settings.local_server.public_origin != "https://127.0.0.1:8445"
        or os.environ.get("OTM_DATABASE_URL") != database_url(state, worker=True)
        or "OTM_MFA_SECRET_DIRECTORY" in os.environ
    ):
        raise ValueError("LOCAL_OCI_INSTALLATION_MISMATCH")


# This worker has no simulator, SMTP, inspection-import or tenancy-deletion task registration.
def run_laptop_oci_worker(settings, *, once=False):
    validate_local_oci(settings)
    require_oci_worker_installation(settings)
    if {"OTM_SANDBOX_CONFIG", "OTM_ORGANIZATION_CONFIG"} & os.environ.keys():
        raise ValueError("LOCAL_OCI_FIXTURES_FORBIDDEN")
    engine = maintenance_engine(os.environ["OTM_DATABASE_URL"], None)
    try:
        url = engine.url
        if url.host not in {"127.0.0.1", "localhost"}:
            raise ValueError("LOOPBACK_DATABASE_REQUIRED")
        require_runtime_role(engine)
        workspace = settings.local_auth.workspace_id
        queue = workspace_queue(workspace)

        # A settings change is rechecked by the operation authority before every external write.
        def current_settings():
            return load_settings(Path(os.environ["OTM_APPLICATION_CONFIG"]))

        # Use aware server UTC for authority, key lifetime and observed setup evidence.
        def clock():
            return datetime.now(UTC)

        # Only engine/clock are needed by this worker's controller; no human session is minted.
        from types import SimpleNamespace

        composed = compose_laptop_creation(
            SimpleNamespace(engine=engine),
            current_settings,
            clock,
            InspectionEnqueuer(queue=queue, task=ORGANIZATION_TASK),
            expected_settings=settings,
        )
        native = procrastinate.App(
            connector=procrastinate.PsycopgConnector(
                conninfo=make_conninfo(
                    host="127.0.0.1",
                    hostaddr="127.0.0.1",
                    port=url.port,
                    user=url.username,
                    password=url.password,
                    dbname=url.database,
                    connect_timeout=5,
                    sslmode="disable",
                    gssencmode="disable",
                    options="-c timezone=UTC -c statement_timeout=10000 -c lock_timeout=5000",
                ),
                min_size=1,
                max_size=2,
            )
        )
        register_organization_task(native, composed.worker, queue)
        if composed.management is None:
            raise ValueError("OCI_MANAGEMENT_COMPOSITION_REQUIRED")
        register_signing_key_task(native, composed.management.signing_worker, queue)
        register_recovery_password_task(native, composed.management.password_worker, queue)
        native.run_worker(
            queues=[queue],
            concurrency=1,
            wait=not once,
            listen_notify=False,
            fetch_job_polling_interval=1,
            shutdown_graceful_timeout=10,
            delete_jobs="never",
        )
    finally:
        engine.dispose()
