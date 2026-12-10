import type { QueryClient } from "@tanstack/react-query";

// Types the preview opens, mirrored by INLINE_TYPES in public/sw.js (the
// worker serves only these inline). SVG is left out: it can carry script.
export const PREVIEW_MIME_TYPES = new Set([
  "image/png",
  "image/jpeg",
  "image/gif",
  "image/webp",
  "image/avif",
  "image/bmp",
  "application/pdf",
]);

// The viewer holds the whole decrypted file in memory.
export const PREVIEW_MAX_SIZE = 100 * 1024 * 1024;

export function isPreviewable(mimeType: string, size: number): boolean {
  return PREVIEW_MIME_TYPES.has(mimeType) && size <= PREVIEW_MAX_SIZE;
}

// Copied into public/pdfjs by scripts/copy-pdf-assets.mjs.
export const PDF_WORKER_SRC = "/pdfjs/pdf.worker.min.mjs";
export const PDF_ASSETS_URL = "/pdfjs/";

// The ui-kit PDF viewer caches each whole file under ["pdf", url] and keeps
// it for gcTime after use. Up to PREVIEW_MAX_SIZE each, so let them go early.
export function releasePdfPreviews(queryClient: QueryClient, keepUrl?: string) {
  queryClient.removeQueries({
    queryKey: ["pdf"],
    predicate: (query) => query.queryKey[1] !== keepUrl,
  });
}
