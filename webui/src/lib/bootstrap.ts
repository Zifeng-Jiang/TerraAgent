import type { BootstrapResponse } from "./types";

const SECRET_STORAGE_KEY = "terraagent-webui.bootstrap-secret";
const CLIENT_ID_STORAGE_KEY = "terraagent-webui.client-id";
const LEGACY_SECRET_STORAGE_KEY = "nanobot-webui.bootstrap-secret";
const LEGACY_CLIENT_ID_STORAGE_KEY = "nanobot-webui.client-id";
const CLIENT_ID_MIGRATION_KEY = "terraagent-webui.client-id-migrated-v1";

/** Read a previously saved bootstrap secret from localStorage. */
export function loadSavedSecret(): string {
  if (typeof window === "undefined") return "";
  try {
    const current = window.localStorage.getItem(SECRET_STORAGE_KEY);
    if (current !== null) {
      try {
        window.localStorage.removeItem(LEGACY_SECRET_STORAGE_KEY);
      } catch {
        // The current credential remains authoritative.
      }
      return current;
    }
    const legacy = window.localStorage.getItem(LEGACY_SECRET_STORAGE_KEY);
    if (legacy === null) return "";
    try {
      window.localStorage.setItem(SECRET_STORAGE_KEY, legacy);
      window.localStorage.removeItem(LEGACY_SECRET_STORAGE_KEY);
    } catch {
      // Keep using the legacy value when storage is temporarily read-only.
    }
    return legacy;
  } catch {
    return "";
  }
}

/** Persist the bootstrap secret so page reloads don't re-prompt. */
export function saveSecret(secret: string): void {
  try {
    window.localStorage.setItem(SECRET_STORAGE_KEY, secret);
  } catch {
    // ignore storage errors (private mode, etc.)
  }
}

/** Clear the saved bootstrap secret (sign out). */
export function clearSavedSecret(): void {
  try {
    window.localStorage.removeItem(SECRET_STORAGE_KEY);
  } catch {
    // ignore
  }
  try {
    window.localStorage.removeItem(LEGACY_SECRET_STORAGE_KEY);
  } catch {
    // ignore
  }
}

/** Stable browser identity used by the gateway before a real product account exists. */
export function loadOrCreateClientId(): string {
  if (typeof window === "undefined") return "webui-server";
  try {
    const migrationDone = window.localStorage.getItem(CLIENT_ID_MIGRATION_KEY) === "1";
    if (!migrationDone) {
      const legacy = window.localStorage.getItem(LEGACY_CLIENT_ID_STORAGE_KEY);
      if (legacy) {
        try {
          window.localStorage.setItem(CLIENT_ID_STORAGE_KEY, legacy);
          window.localStorage.setItem(CLIENT_ID_MIGRATION_KEY, "1");
          window.localStorage.removeItem(LEGACY_CLIENT_ID_STORAGE_KEY);
        } catch {
          // Return the stable legacy identity even if persistence is unavailable.
        }
        return legacy;
      }
      try {
        window.localStorage.setItem(CLIENT_ID_MIGRATION_KEY, "1");
      } catch {
        // Continue with the current identity or an in-memory fallback.
      }
    }
    const existing = window.localStorage.getItem(CLIENT_ID_STORAGE_KEY);
    if (existing) {
      if (migrationDone) {
        try {
          window.localStorage.removeItem(LEGACY_CLIENT_ID_STORAGE_KEY);
        } catch {
          // The migrated identity remains authoritative.
        }
      }
      return existing;
    }
    const generated = `webui-${crypto.randomUUID()}`;
    window.localStorage.setItem(CLIENT_ID_STORAGE_KEY, generated);
    return generated;
  } catch {
    return `webui-${Math.random().toString(36).slice(2, 14)}`;
  }
}

/**
 * Fetch a short-lived token + the WebSocket path from the gateway's
 * ``/webui/bootstrap`` endpoint.
 */
export async function fetchBootstrap(
  baseUrl: string = "",
  secret: string = "",
  clientId: string = loadOrCreateClientId(),
): Promise<BootstrapResponse> {
  const headers: Record<string, string> = {
    // WebUI uses its stable browser id as the unified sender_id (the only identity).
    "X-TerraAgent-Sender-Id": clientId,
  };
  if (secret) {
    headers["X-TerraAgent-Auth"] = secret;
  }
  const res = await fetch(`${baseUrl}/webui/bootstrap`, {
    method: "GET",
    credentials: "same-origin",
    headers,
  });
  if (!res.ok) {
    throw new Error(`bootstrap failed: HTTP ${res.status}`);
  }
  const body = (await res.json()) as BootstrapResponse;
  if (!body.token || !body.ws_path) {
    throw new Error("bootstrap response missing token or ws_path");
  }
  return body;
}

/** Derive a WebSocket URL from the current window location and the server-provided path.
 *
 * Keeps the path segment exactly as the server registered it: the root ``/``
 * stays ``/`` and non-root paths are not given an extra trailing slash. This
 * matters because some WS servers dispatch handshakes based on the literal
 * path, not a normalised form.
 */
export function deriveWsUrl(wsPath: string, token: string, clientId?: string): string {
  const path = wsPath && wsPath.startsWith("/") ? wsPath : `/${wsPath || ""}`;
  const params = new URLSearchParams({ token });
  if (clientId) {
    // sender_id is the unified identity field required by the gateway handshake.
    params.set("sender_id", clientId);
  }
  const query = `?${params.toString()}`;
  if (typeof window === "undefined") {
    return `ws://127.0.0.1:8765${path}${query}`;
  }
  const scheme = window.location.protocol === "https:" ? "wss" : "ws";
  const host = window.location.host;
  return `${scheme}://${host}${path}${query}`;
}
