-- Admit only explicit paired provider/contract values for authenticated management connections.
ALTER TABLE public.otm_user_presence_connection DROP CONSTRAINT ck_presence_connection_version;
ALTER TABLE public.otm_user_presence_connection ADD CONSTRAINT ck_presence_connection_version CHECK
 (revision=1 AND ((provider_mode='simulated' AND contract_version='simulated-user-presence-1')
 OR (provider_mode='oci' AND contract_version='oci-managed-connection-1')));
