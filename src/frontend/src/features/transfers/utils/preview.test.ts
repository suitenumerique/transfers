// @vitest-environment node
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { PREVIEW_MIME_TYPES } from "./preview";

const SW = readFileSync(
  fileURLToPath(new URL("../../../../public/sw.js", import.meta.url)),
  "utf8",
);

describe("preview types", () => {
  it("matches the types the decryption worker serves inline", () => {
    const block = SW.match(/const INLINE_TYPES = new Set\(\[([^\]]*)\]\)/);
    if (!block) throw new Error("no INLINE_TYPES in sw.js");
    const inline = [...block[1].matchAll(/"([^"]+)"/g)].map((m) => m[1]);

    expect(new Set(inline)).toEqual(PREVIEW_MIME_TYPES);
  });

  it("never previews SVG, which can carry script", () => {
    expect(PREVIEW_MIME_TYPES.has("image/svg+xml")).toBe(false);
  });
});
