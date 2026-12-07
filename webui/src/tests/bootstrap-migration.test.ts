import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  clearSavedSecret,
  fetchBootstrap,
  loadOrCreateClientId,
  loadSavedSecret,
} from "@/lib/bootstrap";

const LEGACY_CLIENT_ID_KEY = "nanobot-webui.client-id";
const CLIENT_ID_KEY = "terraagent-webui.client-id";
const CLIENT_ID_MIGRATION_KEY = "terraagent-webui.client-id-migrated-v1";
const LEGACY_SECRET_KEY = "nanobot-webui.bootstrap-secret";
const SECRET_KEY = "terraagent-webui.bootstrap-secret";

beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("bootstrap storage migration", () => {
  it("migrates the legacy browser identity", () => {
    localStorage.setItem(LEGACY_CLIENT_ID_KEY, "webui-legacy");

    expect(loadOrCreateClientId()).toBe("webui-legacy");
    expect(localStorage.getItem(CLIENT_ID_KEY)).toBe("webui-legacy");
    expect(localStorage.getItem(CLIENT_ID_MIGRATION_KEY)).toBe("1");
    expect(localStorage.getItem(LEGACY_CLIENT_ID_KEY)).toBeNull();
  });

  it("recovers the legacy identity after the broken build generated a new one", () => {
    localStorage.setItem(LEGACY_CLIENT_ID_KEY, "webui-legacy");
    localStorage.setItem(CLIENT_ID_KEY, "webui-generated-by-broken-build");

    expect(loadOrCreateClientId()).toBe("webui-legacy");
    expect(localStorage.getItem(CLIENT_ID_KEY)).toBe("webui-legacy");
    expect(localStorage.getItem(CLIENT_ID_MIGRATION_KEY)).toBe("1");
    expect(localStorage.getItem(LEGACY_CLIENT_ID_KEY)).toBeNull();
  });

  it("does not reapply the legacy identity after migration", () => {
    localStorage.setItem(LEGACY_CLIENT_ID_KEY, "webui-legacy");
    localStorage.setItem(CLIENT_ID_KEY, "webui-current");
    localStorage.setItem(CLIENT_ID_MIGRATION_KEY, "1");

    expect(loadOrCreateClientId()).toBe("webui-current");
  });

  it("keeps an existing current identity when there is no legacy identity", () => {
    localStorage.setItem(CLIENT_ID_KEY, "webui-current");

    expect(loadOrCreateClientId()).toBe("webui-current");
    expect(localStorage.getItem(CLIENT_ID_MIGRATION_KEY)).toBe("1");
  });

  it("generates one stable identity when neither key exists", () => {
    const generated = loadOrCreateClientId();

    expect(generated).toMatch(/^webui-/);
    expect(loadOrCreateClientId()).toBe(generated);
    expect(localStorage.getItem(CLIENT_ID_MIGRATION_KEY)).toBe("1");
  });

  it("uses the migrated identity for the bootstrap sender header", async () => {
    localStorage.setItem(LEGACY_CLIENT_ID_KEY, "webui-legacy");
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ token: "tawt_test", ws_path: "/", expires_in: 300 }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );

    await fetchBootstrap();

    expect(fetchMock).toHaveBeenCalledWith(
      "/webui/bootstrap",
      expect.objectContaining({
        headers: expect.objectContaining({
          "X-TerraAgent-Sender-Id": "webui-legacy",
        }),
      }),
    );
  });

  it("migrates a legacy bootstrap secret", () => {
    localStorage.setItem(LEGACY_SECRET_KEY, "legacy-secret");

    expect(loadSavedSecret()).toBe("legacy-secret");
    expect(localStorage.getItem(SECRET_KEY)).toBe("legacy-secret");
    expect(localStorage.getItem(LEGACY_SECRET_KEY)).toBeNull();
  });

  it("keeps a current bootstrap secret and removes a stale legacy copy", () => {
    localStorage.setItem(LEGACY_SECRET_KEY, "legacy-secret");
    localStorage.setItem(SECRET_KEY, "current-secret");

    expect(loadSavedSecret()).toBe("current-secret");
    expect(localStorage.getItem(LEGACY_SECRET_KEY)).toBeNull();
  });

  it("clears both current and legacy bootstrap secrets", () => {
    localStorage.setItem(LEGACY_SECRET_KEY, "legacy-secret");
    localStorage.setItem(SECRET_KEY, "current-secret");

    clearSavedSecret();

    expect(localStorage.getItem(LEGACY_SECRET_KEY)).toBeNull();
    expect(localStorage.getItem(SECRET_KEY)).toBeNull();
    expect(loadSavedSecret()).toBe("");
  });
});
