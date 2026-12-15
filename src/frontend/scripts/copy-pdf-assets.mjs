// The file preview loads the pdf.js worker, fonts, cmaps and decoders from
// public/pdfjs (see utils/preview.ts): the CSP allows no other origin for
// them. Copied from the pdfjs-dist that react-pdf resolves, so they stay on
// the worker's version.
import { cpSync, mkdirSync, rmSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join } from "node:path";

const require = createRequire(import.meta.url);
const pdfjs = dirname(require.resolve("pdfjs-dist/package.json"));
const target = join(import.meta.dirname, "..", "public", "pdfjs");

rmSync(target, { recursive: true, force: true });
mkdirSync(target, { recursive: true });
cpSync(
  join(pdfjs, "build", "pdf.worker.min.mjs"),
  join(target, "pdf.worker.min.mjs"),
);
for (const folder of ["cmaps", "standard_fonts", "wasm"]) {
  cpSync(join(pdfjs, folder), join(target, folder), { recursive: true });
}
