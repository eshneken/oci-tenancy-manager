-- Staging bootstrap only. Run in the dedicated application database as the
-- migration owner. Bind all three psql variables from reviewed deployment inputs.
\set ON_ERROR_STOP on
BEGIN;
SELECT current_database() = :'app_db'
   AND current_database() NOT IN ('postgres', 'template0', 'template1')
   AND current_user = :'migration_owner'
   AND current_user <> :'inspection_login'
   AND EXISTS (SELECT FROM pg_roles WHERE rolname = :'inspection_login' AND rolcanlogin)
   AND EXISTS (SELECT FROM pg_namespace WHERE nspname = 'public'
               AND (nspowner = current_user::regrole OR
                    (nspowner = 'pg_database_owner'::regrole AND
                     pg_has_role(current_user, nspowner, 'MEMBER'))))
   AS expected_target \gset
\if :expected_target
-- Defaults belong to the object creator, not to inherited roles. Sequence
-- SELECT permits inspection without granting nextval or setval.
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO :"inspection_login";
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON SEQUENCES TO :"inspection_login";
GRANT USAGE ON SCHEMA public TO :"inspection_login";
GRANT SELECT ON ALL TABLES IN SCHEMA public TO :"inspection_login";
GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO :"inspection_login";
-- A partial grant can produce only a warning. Abort rather than report success.
DO $verify$
BEGIN
    IF EXISTS (
        SELECT FROM pg_class
        WHERE relnamespace = 'public'::regnamespace
          AND relkind IN ('r','p','v','m','f','S')
          AND relowner <> current_user::regrole
    ) THEN
        RAISE EXCEPTION 'Unexpected object owner; review staging schema before proceeding';
    END IF;
END
$verify$;
COMMIT;
\else
ROLLBACK;
\echo Refusing unexpected staging database, owner or inspection login.
DO $$ BEGIN RAISE EXCEPTION 'Staging inspection target mismatch'; END $$;
\endif
