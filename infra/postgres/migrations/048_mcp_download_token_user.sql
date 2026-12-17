-- Add user_id to mcp_download_tokens so downloads can be attributed to the requesting user
ALTER TABLE mcp_download_tokens
    ADD COLUMN IF NOT EXISTS user_id UUID REFERENCES users(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS ix_mcp_dl_tokens_user ON mcp_download_tokens(user_id);
