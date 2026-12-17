-- API Keys for MCP Server access
-- Stores hashed API keys (never plaintext); users manage keys from the Account page.
-- MCP download tokens are short-lived (1h) signed tokens for agent file downloads.

CREATE TABLE api_keys (
    id          UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     UUID        NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name        VARCHAR(100) NOT NULL,
    -- First 12 chars of the full key for display (e.g. "kba_abc12345")
    key_prefix  VARCHAR(16)  NOT NULL,
    -- SHA-256 hex digest of the full key; never store the plaintext
    key_hash    VARCHAR(64)  NOT NULL UNIQUE,
    is_active   BOOLEAN      NOT NULL DEFAULT TRUE,
    last_used_at TIMESTAMPTZ,
    expires_at  TIMESTAMPTZ,
    created_at  TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE INDEX ix_api_keys_user   ON api_keys(user_id);
CREATE INDEX ix_api_keys_hash   ON api_keys(key_hash);

-- Temporary signed tokens issued by MCP get_document_download_url tool.
-- Token hash is SHA-256 of the random token string; expires in 1 hour.
CREATE TABLE mcp_download_tokens (
    id          UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    document_id UUID        NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    token_hash  VARCHAR(64) NOT NULL UNIQUE,
    expires_at  TIMESTAMPTZ NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX ix_mcp_dl_tokens_hash    ON mcp_download_tokens(token_hash);
CREATE INDEX ix_mcp_dl_tokens_expires ON mcp_download_tokens(expires_at);
