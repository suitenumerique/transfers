import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const FUTURE = "2999-01-01T00:00:00Z";
const PAST = "2000-01-01T00:00:00Z";

// Each test loads a fresh module: the purge runs once per page load.
const load = () => import("./transferKeys");

describe("transferKeys", () => {
  beforeEach(() => {
    vi.resetModules();
    localStorage.clear();
  });
  afterEach(() => localStorage.clear());

  it("keeps a key until its transfer expires", async () => {
    const keys = await load();
    keys.rememberTransferKey("t1", "secret", FUTURE);
    vi.resetModules();
    expect((await load()).recallTransferKey("t1")).toBe("secret");
  });

  it("purges expired and undated keys on the first use", async () => {
    localStorage.setItem(
      "transfer-key:old",
      JSON.stringify({ fragment: "a", expiresAt: PAST }),
    );
    localStorage.setItem("transfer-key:undated", "raw-fragment");
    localStorage.setItem("other", "kept");

    expect((await load()).recallTransferKey("old")).toBeNull();
    expect(localStorage.getItem("transfer-key:old")).toBeNull();
    expect(localStorage.getItem("transfer-key:undated")).toBeNull();
    expect(localStorage.getItem("other")).toBe("kept");
  });

  it("drops a key that expires while the page stays open", async () => {
    const keys = await load();
    keys.rememberTransferKey("t1", "secret", "2030-01-01T00:00:00Z");
    vi.useFakeTimers({ now: new Date("2030-01-02T00:00:00Z") });
    try {
      expect(keys.recallTransferKey("t1")).toBeNull();
      expect(localStorage.getItem("transfer-key:t1")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("forgets a key", async () => {
    const keys = await load();
    keys.rememberTransferKey("t1", "secret", FUTURE);
    keys.forgetTransferKey("t1");
    expect(keys.recallTransferKey("t1")).toBeNull();
    expect(localStorage.getItem("transfer-key:t1")).toBeNull();
  });
});
