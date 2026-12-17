"""One-time hosted PostgreSQL provisioning. Application releases own all schema migrations."""

from psycopg import sql

ROLES = ("otm_migration", "otm_api", "otm_worker")
OWNER = ROLES[0]


# Throw only stable diagnostics. The job boundary must suppress driver exceptions and SQL text.
def require(condition, code):
    if not condition:
        raise ValueError(code)


# An interrupted CREATE DATABASE can leave all three marked roles. Never adopt, reset or
# grant access to an unrelated or privileged login, even if its name matches.
def ensure_roles(admin, passwords, marker, database_exists):
    rows = admin.execute(
        "SELECT rolname, shobj_description(oid,'pg_authid'), "
        "rolcanlogin AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication "
        "OR rolbypassrls) AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member=r.oid) "
        "FROM pg_roles r WHERE rolname=ANY(%s)",
        (list(ROLES),),
    ).fetchall()
    if rows or database_exists:
        require(
            len(rows) == len(ROLES) and all(tag == marker and safe for _, tag, safe in rows),
            "DATABASE_ROLE_CONFLICT",
        )
        return
    # Create the entire group atomically. Only SCRAM verifiers cross the SQL boundary.
    with admin.transaction():
        for name in ROLES:
            verifier = admin.pgconn.encrypt_password(
                passwords[name].encode(), name.encode(), b"scram-sha-256"
            ).decode()
            admin.execute(
                sql.SQL("CREATE ROLE {} LOGIN NOINHERIT PASSWORD {}").format(
                    sql.Identifier(name), sql.Literal(verifier)
                )
            )
            admin.execute(
                sql.SQL("COMMENT ON ROLE {} IS {}").format(
                    sql.Identifier(name), sql.Literal(marker)
                )
            )


# Grant inspection as the actual future object creator. Runtime DML rights depend on the
# deployed schema and cannot be assigned by a blanket default grant here.
def configure_database(owner, database, administrator):
    check = owner.execute(
        "SELECT current_database(), current_user, "
        "pg_has_role(current_user,nspowner,'MEMBER') FROM pg_namespace WHERE nspname='public'"
    ).fetchone()
    require(check == (database, OWNER, True), "DATABASE_SCHEMA_OWNER_CONFLICT")
    db = sql.Identifier(database)
    inspector = sql.Identifier(administrator)
    owner.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(db))
    owner.execute(
        sql.SQL("GRANT CONNECT ON DATABASE {} TO otm_api, otm_worker, {}").format(db, inspector)
    )
    owner.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
    owner.execute(
        sql.SQL("GRANT USAGE ON SCHEMA public TO otm_api, otm_worker, {}").format(inspector)
    )
    for kind in ("TABLES", "SEQUENCES"):
        owner.execute(
            sql.SQL("ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON {} TO {}").format(
                sql.SQL(kind), inspector
            )
        )
        owner.execute(
            sql.SQL("GRANT SELECT ON ALL {} IN SCHEMA public TO {}").format(
                sql.SQL(kind), inspector
            )
        )


# The caller supplies short-lived verify-full connections to a single reviewed endpoint.
# Session locking spans the nontransactional CREATE DATABASE and is released on disconnect.
def bootstrap(connect, environment, administrator, passwords):
    require(environment in ("staging", "production"), "HOSTED_ENVIRONMENT_REQUIRED")
    require(
        administrator not in ROLES
        and set(passwords) == set(ROLES)
        and len(set(passwords.values())) == len(ROLES)
        and all(isinstance(p, str) and len(p) >= 24 for p in passwords.values()),
        "DATABASE_CREDENTIAL_SCOPE",
    )
    database = "otm_" + environment
    with connect(administrator, "postgres") as admin:
        admin.autocommit = True
        require(
            admin.execute(
                "SELECT current_user,current_database(),pg_try_advisory_lock(5198925,2)"
            ).fetchone()
            == (administrator, "postgres", True),
            "DATABASE_BOOTSTRAP_UNAVAILABLE",
        )
        existing = admin.execute(
            "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname=%s", (database,)
        ).fetchone()
        require(existing in (None, (OWNER,)), "DATABASE_OWNER_CONFLICT")
        ensure_roles(admin, passwords, "otm-" + environment + "-database", existing is not None)
        if not existing:
            # PostgreSQL requires SET ROLE authority to assign a different database owner.
            # Remove only our temporary membership, including after a failed create.
            user = sql.Identifier(administrator)
            admin.execute(
                sql.SQL("GRANT otm_migration TO {} WITH SET TRUE, INHERIT FALSE").format(user)
            )
            try:
                admin.execute(
                    sql.SQL("CREATE DATABASE {} OWNER otm_migration TEMPLATE template0").format(
                        sql.Identifier(database)
                    )
                )
            finally:
                admin.execute(sql.SQL("REVOKE SET OPTION FOR otm_migration FROM {}").format(user))
        with connect(OWNER, database) as owner:
            configure_database(owner, database, administrator)
        for role in ROLES[1:]:
            with connect(role, database) as runtime:
                require(
                    runtime.execute(
                        "SELECT current_user, current_database(), "
                        "has_database_privilege(current_database(),'CREATE') OR "
                        "has_database_privilege(current_database(),'TEMP') OR "
                        "has_schema_privilege('public','CREATE') "
                        "OR pg_has_role('otm_migration','MEMBER')"
                    ).fetchone()
                    == (role, database, False),
                    "DATABASE_RUNTIME_PRIVILEGES",
                )
