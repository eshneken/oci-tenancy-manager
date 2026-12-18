-- No browser tokens, state, nonce or plaintext PKCE material in database snapshots.
CREATE TABLE otm_oidc_attempt (
    binding bytea PRIMARY KEY CHECK (octet_length(binding) = 32),
    sealed bytea NOT NULL,
    expires_at timestamptz NOT NULL
);

-- A process loss between dispatch and acknowledgement must never reopen a write.
CREATE TABLE otm_enrollment_hold (
    key text PRIMARY KEY CHECK (length(key) = 64),
    owner uuid NOT NULL,
    action text CHECK (action IN ('add','remove'))
);
