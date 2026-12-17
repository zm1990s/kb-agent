"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { useTranslations } from "next-intl";
import NavBar from "@/components/NavBar";
import { api, ApiError } from "@/lib/api";
import { useAuthGuard } from "@/lib/useAuthGuard";

interface ApiKey {
  id: string;
  name: string;
  key_prefix: string;
  is_active: boolean;
  last_used_at: string | null;
  expires_at: string | null;
  created_at: string;
}

interface ApiKeyCreated extends ApiKey {
  full_key: string;
}

function fmt(iso: string | null): string {
  if (!iso) return "—";
  return new Date(iso).toLocaleString();
}

export default function ApiKeysPage() {
  const t = useTranslations("apiKeys");
  const ready = useAuthGuard();

  const [keys, setKeys] = useState<ApiKey[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  // MCP status
  const [mcpEnabled, setMcpEnabled] = useState<boolean | null>(null);

  // Create form
  const [name, setName] = useState("");
  const [expiryPreset, setExpiryPreset] = useState<"60" | "90" | "120" | "custom" | "never">("90");
  const [customExpiry, setCustomExpiry] = useState("");
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState<string | null>(null);

  // Newly created key (shown once)
  const [newKey, setNewKey] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const [copiedPrompt, setCopiedPrompt] = useState(false);

  // Revoke confirm
  const [revoking, setRevoking] = useState<string | null>(null);

  // Base URL for MCP connection guide
  const [mcpUrl, setMcpUrl] = useState("");

  useEffect(() => {
    if (typeof window !== "undefined") {
      setMcpUrl(window.location.origin + "/api/mcp");
    }
  }, []);

  async function fetchKeys() {
    setLoading(true);
    setError(null);
    try {
      const data = await api.get<ApiKey[]>("/api-keys");
      setKeys(data);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "Failed to load API keys");
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    if (!ready) return;
    fetchKeys();
    api.get<{ mcp_enabled: boolean }>("/settings/mcp/status")
      .then((d) => setMcpEnabled(d.mcp_enabled))
      .catch(() => setMcpEnabled(null));
  }, [ready]);

  function computeExpiresAt(): string | undefined {
    if (expiryPreset === "never") return undefined;
    if (expiryPreset === "custom") {
      return customExpiry ? new Date(customExpiry).toISOString() : undefined;
    }
    const days = parseInt(expiryPreset, 10);
    const d = new Date();
    d.setDate(d.getDate() + days);
    return d.toISOString();
  }

  async function handleCreate(e: React.FormEvent) {
    e.preventDefault();
    if (!name.trim()) return;
    setCreating(true);
    setCreateError(null);
    try {
      const expiresAt = computeExpiresAt();
      const payload: { name: string; expires_at?: string } = { name: name.trim() };
      if (expiresAt) payload.expires_at = expiresAt;
      const created = await api.post<ApiKeyCreated>("/api-keys", payload);
      setNewKey(created.full_key);
      setName("");
      setExpiryPreset("90");
      setCustomExpiry("");
      await fetchKeys();
    } catch (e) {
      setCreateError(e instanceof ApiError ? e.message : "Failed to create key");
    } finally {
      setCreating(false);
    }
  }

  async function handleRevoke(keyId: string) {
    setRevoking(keyId);
    try {
      await api.del(`/api-keys/${keyId}`);
      setKeys((prev) => prev.filter((k) => k.id !== keyId));
    } catch {
      // ignore
    } finally {
      setRevoking(null);
    }
  }

  async function copyKey() {
    if (!newKey) return;
    await navigator.clipboard.writeText(newKey);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  }

  function buildAiPrompt(key: string): string {
    const url = mcpUrl || window.location.origin + "/api/mcp";
    const config = JSON.stringify(
      {
        mcpServers: {
          "kb-agent": {
            type: "streamable-http",
            url,
            headers: { "x-api-key": key },
          },
        },
      },
      null,
      2
    );
    return `Please connect to the KB-Agent knowledge base MCP server using the following settings:

MCP Server URL: ${url}
API Key: ${key}
Protocol: MCP Streamable HTTP 2025-03-26

MCP configuration JSON (add to your MCP client config):
${config}

After connecting, you have access to these tools:
- list_workspaces — list all accessible knowledge domains
- list_documents(workspace_id, query?) — browse or search documents in a workspace
- get_document_text(document_id) — read the full extracted text of a document
- get_document_download_url(document_id) — get a 1-hour signed download URL for the original file

Workflow: start with list_workspaces → pick a workspace → list_documents → get_document_text or get_document_download_url as needed.`;
  }

  async function copyAiPrompt() {
    if (!newKey) return;
    await navigator.clipboard.writeText(buildAiPrompt(newKey));
    setCopiedPrompt(true);
    setTimeout(() => setCopiedPrompt(false), 2000);
  }

  if (!ready) return null;

  return (
    <div className="flex min-h-screen flex-col bg-gray-50">
      <NavBar />

      <main className="mx-auto w-full max-w-2xl flex-1 px-4 py-8 space-y-6">
        {/* Back link + title */}
        <div>
          <Link
            href="/account"
            className="text-xs text-gray-400 hover:text-gray-600 transition-colors"
          >
            ← {t("back_to_account")}
          </Link>
          <h1 className="mt-3 text-lg font-semibold text-gray-900">{t("title")}</h1>
          <p className="mt-1 text-xs text-gray-500">{t("subtitle")}</p>
        </div>

        {/* MCP disabled warning */}
        {mcpEnabled === false && (
          <div className="rounded-lg border border-yellow-200 bg-yellow-50 px-4 py-3 text-sm text-yellow-800">
            {t("mcp_disabled_warning")}
          </div>
        )}

        {/* Newly created key banner */}
        {newKey && (
          <div className="rounded-xl border border-green-200 bg-green-50 p-5 space-y-4 shadow-sm">
            <p className="text-sm font-semibold text-green-700">{t("new_key_notice")}</p>

            {/* Raw key */}
            <div>
              <p className="text-xs font-medium text-gray-600 mb-1.5">{t("raw_key_label")}</p>
              <div className="flex items-center gap-2">
                <code className="flex-1 rounded-lg border border-green-200 bg-white px-3 py-2 text-sm font-mono text-green-700 break-all select-all">
                  {newKey}
                </code>
                <button
                  onClick={copyKey}
                  className="shrink-0 rounded-lg bg-green-600 px-3 py-2 text-xs font-medium text-white hover:bg-green-700 transition-colors"
                >
                  {copied ? t("copied") : t("copy")}
                </button>
              </div>
            </div>

            {/* AI setup prompt */}
            <div className="rounded-lg border border-blue-200 bg-blue-50 p-4 space-y-3">
              <div className="flex items-center justify-between gap-2">
                <div>
                  <p className="text-sm font-semibold text-blue-800">{t("ai_prompt_title")}</p>
                  <p className="text-xs text-gray-500 mt-0.5">{t("ai_prompt_desc")}</p>
                </div>
                <button
                  onClick={copyAiPrompt}
                  className="shrink-0 rounded-lg bg-blue-600 px-4 py-2 text-xs font-medium text-white hover:bg-blue-700 transition-colors whitespace-nowrap"
                >
                  {copiedPrompt ? t("copied") : t("ai_prompt_copy_btn")}
                </button>
              </div>
              <pre className="rounded-lg border border-blue-100 bg-white px-3 py-3 text-xs font-mono text-gray-700 whitespace-pre-wrap break-all overflow-x-auto max-h-56 overflow-y-auto">
                {buildAiPrompt(newKey)}
              </pre>
            </div>

            <button
              onClick={() => setNewKey(null)}
              className="text-xs text-gray-400 hover:text-gray-600 transition-colors"
            >
              {t("dismiss")}
            </button>
          </div>
        )}

        {/* Create new key */}
        <section className="rounded-xl border border-gray-200 bg-white p-6 shadow-sm">
          <h2 className="mb-4 text-sm font-medium text-gray-700">{t("create_title")}</h2>
          <form onSubmit={handleCreate} className="space-y-4">
            <div>
              <label className="mb-1.5 block text-xs font-medium text-gray-600">{t("key_name_label")}</label>
              <input
                type="text"
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder={t("key_name_placeholder")}
                maxLength={100}
                className="w-full rounded-lg border border-gray-300 px-3 py-2 text-sm text-gray-900 placeholder-gray-400 focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
              />
            </div>
            <div>
              <label className="mb-1.5 block text-xs font-medium text-gray-600">{t("expires_label")}</label>
              <div className="flex flex-wrap gap-2">
                {(["60", "90", "120", "never", "custom"] as const).map((preset) => (
                  <button
                    key={preset}
                    type="button"
                    onClick={() => setExpiryPreset(preset)}
                    className={`rounded-lg px-3 py-1.5 text-xs font-medium border transition-colors ${
                      expiryPreset === preset
                        ? "bg-blue-600 border-blue-600 text-white"
                        : "bg-white border-gray-300 text-gray-600 hover:bg-gray-50"
                    }`}
                  >
                    {preset === "never" ? t("expires_never") : preset === "custom" ? t("expires_custom") : t("expires_days", { days: preset })}
                  </button>
                ))}
              </div>
              {expiryPreset === "custom" && (
                <input
                  type="datetime-local"
                  value={customExpiry}
                  onChange={(e) => setCustomExpiry(e.target.value)}
                  className="mt-2 rounded-lg border border-gray-300 px-3 py-2 text-sm text-gray-900 focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
                />
              )}
            </div>
            {createError && (
              <p className="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700">
                {createError}
              </p>
            )}
            <button
              type="submit"
              disabled={creating || !name.trim()}
              className="rounded-lg bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
            >
              {creating ? t("creating") : t("create_btn")}
            </button>
          </form>
        </section>

        {/* Existing keys */}
        <section className="rounded-xl border border-gray-200 bg-white p-6 shadow-sm">
          <h2 className="mb-4 text-sm font-medium text-gray-700">{t("existing_title")}</h2>
          {loading ? (
            <p className="text-sm text-gray-400">{t("loading")}</p>
          ) : error ? (
            <p className="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700">{error}</p>
          ) : keys.length === 0 ? (
            <p className="text-sm text-gray-400">{t("no_keys")}</p>
          ) : (
            <div className="divide-y divide-gray-100">
              {keys.map((k) => (
                <div key={k.id} className="flex items-center gap-4 py-3 first:pt-0 last:pb-0">
                  <div className="flex-1 min-w-0">
                    <div className="flex items-center gap-2">
                      <span className="text-sm font-medium text-gray-900 truncate">{k.name}</span>
                      {!k.is_active && (
                        <span className="text-xs rounded-full bg-red-100 text-red-600 px-2 py-0.5 font-medium">
                          {t("revoked")}
                        </span>
                      )}
                    </div>
                    <code className="text-xs font-mono text-gray-400">{k.key_prefix}...</code>
                    <div className="mt-0.5 flex flex-wrap gap-x-4 text-xs text-gray-400">
                      <span>{t("created")}: {fmt(k.created_at)}</span>
                      <span>{t("last_used")}: {fmt(k.last_used_at)}</span>
                      {k.expires_at && (
                        <span>{t("expires")}: {fmt(k.expires_at)}</span>
                      )}
                    </div>
                  </div>
                  {k.is_active && (
                    <button
                      onClick={() => handleRevoke(k.id)}
                      disabled={revoking === k.id}
                      className="shrink-0 rounded-lg border border-red-200 px-3 py-1.5 text-xs text-red-600 hover:bg-red-50 disabled:opacity-50 transition-colors"
                    >
                      {revoking === k.id ? t("revoking") : t("revoke")}
                    </button>
                  )}
                </div>
              ))}
            </div>
          )}
        </section>

        {/* MCP Connection Guide */}
        <section className="rounded-xl border border-gray-200 bg-white p-6 shadow-sm space-y-4">
          <div>
            <h2 className="text-sm font-medium text-gray-700">{t("guide_title")}</h2>
            <p className="mt-1 text-xs text-gray-500">{t("guide_intro")}</p>
          </div>

          <div className="space-y-4">
            <div>
              <p className="text-xs font-medium text-gray-500 uppercase tracking-wide mb-1.5">{t("guide_endpoint")}</p>
              <code className="block rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 text-sm font-mono text-blue-600 break-all">
                {mcpUrl}
              </code>
            </div>

            <div>
              <p className="text-xs font-medium text-gray-500 uppercase tracking-wide mb-1.5">{t("guide_auth")}</p>
              <code className="block rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 text-sm font-mono text-gray-700 whitespace-pre">
                {`x-api-key: kba_your_key_here\n# or\nAuthorization: Bearer kba_your_key_here`}
              </code>
            </div>

            <div>
              <p className="text-xs font-medium text-gray-500 uppercase tracking-wide mb-1.5">{t("guide_tools")}</p>
              <ul className="space-y-1.5">
                {[
                  ["list_workspaces", t("tool_list_ws")],
                  ["list_documents", t("tool_list_docs")],
                  ["get_document_text", t("tool_get_text")],
                  ["get_document_download_url", t("tool_get_url")],
                ].map(([name, desc]) => (
                  <li key={name} className="flex items-start gap-2 text-sm text-gray-600">
                    <code className="shrink-0 rounded bg-blue-50 px-1.5 py-0.5 text-xs font-mono text-blue-700">{name}</code>
                    <span className="text-xs text-gray-500 mt-0.5">{desc}</span>
                  </li>
                ))}
              </ul>
            </div>

            <div>
              <p className="text-xs font-medium text-gray-500 uppercase tracking-wide mb-1.5">{t("guide_example")}</p>
              <code className="block rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 text-xs font-mono text-gray-700 whitespace-pre overflow-x-auto">
                {`curl -X POST ${mcpUrl} \\\n  -H "Content-Type: application/json" \\\n  -H "x-api-key: kba_your_key_here" \\\n  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'`}
              </code>
            </div>

            <div>
              <p className="text-xs font-medium text-gray-500 uppercase tracking-wide mb-1.5">{t("guide_mcp_config")}</p>
              <code className="block rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 text-xs font-mono text-gray-700 whitespace-pre overflow-x-auto">
                {`{\n  "mcpServers": {\n    "kb-agent": {\n      "type": "streamable-http",\n      "url": "${mcpUrl}",\n      "headers": {\n        "x-api-key": "kba_your_key_here"\n      }\n    }\n  }\n}`}
              </code>
            </div>
          </div>
        </section>
      </main>
    </div>
  );
}
