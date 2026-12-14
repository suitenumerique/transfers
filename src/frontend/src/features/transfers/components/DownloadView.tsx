import { useEffect, useRef, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { useQueryClient } from "@tanstack/react-query";
import { Alert, Button, FileIcon, FilePreview, Input, Modal, ModalSize, Tooltip, VariantType } from "@gouvfr-lasuite/ui-components";
import { Checkmark, CheckmarkShield, Copy, Download, ExternalLink, Eye, FolderDrive, Globe, Lock, Warning } from "@gouvfr-lasuite/ui-components/icons";
import type { DownloadTransferFull, ScanStatus } from "@/features/api/types";
import { loginAndReturn, useAuth } from "@/features/auth";
import { useConfig } from "@/features/providers/config";
import { formatFileSize } from "@/features/utils/string-helper";
import { RelativeDate } from "@/features/ui/components/relative-date";
import { addToast, ToasterItem } from "@/features/ui/components/toaster";
import { downloadFile, downloadFileInIframe } from "../api/useDownload";
import { useDriveSave, type DriveSaveFailure } from "../api/useDriveSave";
import {
  ensureEncryptionServiceWorker,
  onDownloadNotice,
  previewUrl,
  registerEncryptionKey,
  startServiceWorkerKeepalive,
  streamingDownloadUrl,
  unregisterEncryptionKey,
} from "../upload/encryptionServiceWorker";
import {
  hasUnscannedFiles,
  requiresUnscannedAck,
  unscannedDepositFiles,
} from "../utils/scanStatus";
import { useDeadlineFlag } from "../utils/useDeadlineFlag";
import {
  isPreviewable,
  PDF_ASSETS_URL,
  PDF_WORKER_SRC,
  releasePdfPreviews,
} from "../utils/preview";
import { ButtonSpinner } from "./ButtonSpinner";
import { DepositorMeta } from "./DepositorMeta";
import { FileItem } from "./FileItem";
import { PreviewDetails } from "./PreviewDetails";

// The "copy link" pill hands the recipient a link to forward. Drop the
// personal ``?r=`` first: a forwarded link would otherwise attribute the
// next person's downloads to the original recipient. The fragment (key)
// survives untouched.
function stripRecipientToken(href: string): string {
  try {
    const u = new URL(href);
    u.searchParams.delete("r");
    return u.toString();
  } catch {
    return href;
  }
}

interface DownloadViewProps {
  transfer: DownloadTransferFull;
  token: string;
  // Recipient attribution token from the emailed link (``?r=``); forwarded
  // on every download call so the sender sees who opened / downloaded.
  recipientToken?: string;
  isOwner?: boolean;
  // Inside the agent's transfer page, which already shows the title, the
  // meta line and the notices: only the files and their downloads.
  embedded?: boolean;
  // The key of a confidential transfer when the page already knows it: a
  // deposit to an end-to-end space, whose key this browser kept.
  knownKey?: string | null;
  // Buttons of the page around it, on the same row as "Download all".
  actions?: ReactNode;
}


export function DownloadView({
  transfer,
  token,
  recipientToken,
  isOwner = false,
  embedded = false,
  knownKey,
  actions,
}: DownloadViewProps) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);
  // A deposit (inbound) comes from someone without an account: the first
  // download of a file the antivirus could not check asks to confirm.
  const isInbound = transfer.direction === "inbound";
  const needsAck = requiresUnscannedAck(
    transfer.direction,
    transfer.files,
    (f) => f.scan_status,
  );
  const unscannedIds = new Set(
    unscannedDepositFiles(transfer.direction, transfer.files, (f) => f.scan_status).map(
      (f) => f.id,
    ),
  );
  const [acknowledged, setAcknowledged] = useState(false);
  // The download held back until the agent confirms.
  const [pendingAck, setPendingAck] = useState<(() => void) | null>(null);
  const confirmFirst = (fileIds: string[], run: () => void) => {
    if (acknowledged || !fileIds.some((id) => unscannedIds.has(id))) {
      run();
      return;
    }
    setPendingAck(() => run);
  };
  // Every finalized transfer is encrypted; ``encryption_chunk_size`` is only
  // null for legacy plaintext transfers, which skip the SW decrypt path.
  const isEncrypted = transfer.encryption_chunk_size != null;
  // The fragment, read at mount and then held here: the effect below strips
  // it from the visible URL, so reading window.location.hash again after a
  // rerun (a new ``transfer.files`` reference is enough) would see it gone
  // and wrongly fall back to the paste screen. State rather than a ref
  // because it can also arrive later — see the hashchange listener below.
  const [keyFragment, setKeyFragment] = useState<string>(
    () =>
      knownKey ||
      (typeof window !== "undefined"
        ? window.location.hash.replace(/^#/, "")
        : ""),
  );
  // The key we hand the SW. Non-confidential transfers get it from the
  // backend (``encryption_key``); confidential transfers get it from the URL
  // fragment or, if that's missing, from the recipient pasting it.
  const autoKey = !transfer.confidential
    ? transfer.encryption_key || null
    : keyFragment || null;

  // Decryption plumbing state: register the key with the SW before enabling
  // downloads. `ready` (go), `loading` (SW handshake), `need-key`
  // (confidential + no key yet, show the paste box), `error` (SW/registration
  // failed). Resolved synchronously here so the effect only does async work.
  type EncryptionState = "loading" | "ready" | "need-key" | "error";
  const [encryptionState, setEncryptionState] = useState<EncryptionState>(() => {
    if (!isEncrypted) return "ready";
    if (typeof window === "undefined") return "loading";
    if (!autoKey) return "need-key";
    return "loading";
  });
  // Snapshot the URL on first render, *before* the effect strips the
  // fragment. The "copy link" pill keeps this complete value so a forwarding
  // recipient still gets a working link, while the visible URL bar no longer
  // leaks the key. Refreshed by the hashchange handler below — a link that
  // arrives after mount is just as much the link to forward.
  const initialUrlRef = useRef<string>(
    typeof window !== "undefined" ? stripRecipientToken(window.location.href) : "",
  );
  const downloadUrl = initialUrlRef.current;
  // Counts registration attempts, so re-arriving at the *same* key is still
  // an attempt. State, not a ref: it sits in the registration effect's
  // dependencies, and changing a ref would not rerun it.
  const [registerAttempt, setRegisterAttempt] = useState(0);
  // Pasting the full link again while the page is already open only changes
  // the fragment, so the browser navigates within the document: nothing
  // remounts and the key would go unread until a reload. Treat that hash
  // like the one read at mount — it is the same link arriving twice.
  useEffect(() => {
    const onHashChange = () => {
      // Only a confidential transfer takes its key from the fragment; for
      // any other one a hash change is someone else's navigation, and
      // flipping to `loading` here would hide the UI for a registration
      // that is never retried.
      if (!transfer.confidential) return;
      const fragment = window.location.hash.replace(/^#/, "");
      if (!fragment) return;
      initialUrlRef.current = stripRecipientToken(window.location.href);
      setKeyFragment(fragment);
      // Re-pasting the link after a failed handshake sends the same
      // fragment, so `keyFragment` doesn't change and `autoKey` with it:
      // without this bump the effect would not rerun, and the spinner we
      // are about to show would never resolve.
      setRegisterAttempt((n) => n + 1);
      // Even from `ready`: the key in the SW is about to be replaced, and a
      // click before the new handshake lands would re-register the old one.
      setEncryptionState("loading");
    };
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, [transfer.confidential]);
  const [pastedKey, setPastedKey] = useState("");
  const [pasteError, setPasteError] = useState(false);
  // Files clicked whose first decrypted bytes haven't left the SW yet. The
  // browser shows nothing until they do (a whole ciphertext chunk has to
  // be fetched and authenticated first — on Firefox the download UI only
  // appears at that point), so the button spins in the meantime. Cleared
  // by the SW's notice; the hidden iframe that carries the request is
  // dropped a moment later, once the download manager owns the stream.
  // No timer: removing the iframe before the first byte aborts the
  // request, which on a slow link is exactly when a 25 MiB first chunk
  // is still downloading.
  // Keyed by a per-click request id (also in the iframe URL), so a notice
  // from the SW is matched to this click only — never to another tab's or
  // an earlier click's download of the same file.
  const [pending, setPending] = useState<Map<string, string>>(() => new Map());
  const iframesRef = useRef<Map<string, HTMLIFrameElement>>(new Map());
  // Every request id this page issued (→ file id), kept after the iframe
  // is gone: the SW's "interrupted" notice comes minutes later, when the
  // recipient pauses or cancels from the browser's download manager.
  const requestsRef = useRef<Map<string, string>>(new Map());
  // Files whose download the browser interrupted (paused or cancelled
  // from its download manager). The next click on such a file is sent as
  // a resume, which a one-shot transfer needs to hand the file out again.
  // Not surfaced: a recipient who sees the download stop clicks the file
  // again (docs/ENCRYPTION.md, "Interrupted downloads").
  const interruptedRef = useRef<Set<string>>(new Set());
  // Files the viewer opened. The backend counts a preview as a download, so
  // on a one-shot transfer the next download must carry the resume capability.
  const previewedRef = useRef<Set<string>>(new Set());
  const preparingIds = new Set(pending.values());
  const settle = (requestId: string) =>
    setPending((prev) => {
      if (!prev.has(requestId)) return prev;
      const next = new Map(prev);
      next.delete(requestId);
      return next;
    });
  const dropIframe = (requestId: string) => {
    const iframe = iframesRef.current.get(requestId);
    if (!iframe) return;
    iframesRef.current.delete(requestId);
    iframe.remove();
  };
  useEffect(
    () =>
      onDownloadNotice((notice) => {
        const fileId = requestsRef.current.get(notice.requestId);
        if (!fileId) return; // not ours
        if (notice.kind === "interrupted") {
          // Also reached before any byte went out (the download cancelled
          // while "preparing"): nothing will stream, so settle the click
          // here too.
          settle(notice.requestId);
          dropIframe(notice.requestId);
          interruptedRef.current.add(fileId);
          return;
        }
        settle(notice.requestId);
        if (notice.kind === "failed") {
          dropIframe(notice.requestId);
          // The link may already count this file as downloaded.
          interruptedRef.current.add(fileId);
        } else {
          setTimeout(() => dropIframe(notice.requestId), 5_000);
        }
      }),
    [],
  );
  // Clicks belong to the transfer they were made on: drop them (and
  // their iframes) when the token changes in place, or on unmount.
  useEffect(() => {
    const iframes = iframesRef.current;
    const requests = requestsRef.current;
    const interrupted = interruptedRef.current;
    return () => {
      for (const iframe of iframes.values()) iframe.remove();
      iframes.clear();
      requests.clear();
      interrupted.clear();
      setPending(new Map());
    };
  }, [token]);
  // Tracks whether the SW currently holds this transfer's key, so the unmount
  // cleanup only unregisters when there's something to drop (set by both the
  // auto-effect and the paste handler).
  const registeredRef = useRef(false);
  // A stale attempt (cleaned up mid-handshake) must not unregister the key a
  // newer one has since registered under the same token.
  const registerAttemptRef = useRef(0);
  // Flipped to false in the unmount cleanup below so async paste handlers can
  // tell "still on the page" from "resolved after the user navigated away".
  const mountedRef = useRef(true);

  const totalSize = transfer.files.reduce(
    (a, f) => a + (f.plaintext_size ?? f.size),
    0,
  );
  const expired = useDeadlineFlag(transfer.expires_at);

  // The raw key string that's currently registered with the SW. Kept in a
  // ref (not state) so it survives re-renders without causing them, and so
  // ``triggerDownload`` can re-register it synchronously right before a
  // download click without waiting for a state update to flush. Cleared on
  // unmount. Populated by ``registerKey`` for both the auto path and the
  // paste path — the paste input can be cleared safely once this is set.
  const activeKeyRef = useRef<string | null>(null);
  // Hand a key to the SW and flip to `ready`. Shared by the auto-effect
  // (backend key / URL fragment) and the paste box. A malformed key (wrong
  // length/base64) throws inside registerEncryptionKey → surfaces as an error the
  // caller maps to its state.
  const registerKey = async (keyStr: string): Promise<boolean> => {
    const chunkSize = transfer.encryption_chunk_size;
    if (!chunkSize) return false;
    const sw = await ensureEncryptionServiceWorker();
    if (!sw) return false;
    await registerEncryptionKey(
      sw,
      token,
      keyStr,
      transfer.files,
      chunkSize,
      transfer.expires_at,
    );
    if (!mountedRef.current) {
      // Resolved after the unmount cleanup already cleared these refs. Don't
      // resurrect them — the caller decides whether to drop the key SW-side.
      return true;
    }
    activeKeyRef.current = keyStr;
    registeredRef.current = true;
    return true;
  };

  // Belt-and-suspenders against the keepalive missing a tick (mobile tab
  // suspend, background-throttled setInterval, a browser that killed the
  // SW despite the pings): re-register the same key right before every
  // download click. Idempotent — the SW's ``REGISTRY.set`` overwrites,
  // handshake is a ~10ms postMessage round-trip when the worker is alive,
  // and a click that would otherwise 500 with "Decryption key not loaded"
  // now spins the worker back up + reloads the key transparently. Returns
  // ``false`` when we've got nothing to re-register (should never happen
  // once ``encryptionState === "ready"``, defensive nonetheless).
  const refreshEncryptionKey = async (): Promise<boolean> => {
    const keyStr = activeKeyRef.current;
    if (!keyStr) return false;
    try {
      return await registerKey(keyStr);
    } catch {
      return false;
    }
  };

  useEffect(() => {
    if (!isEncrypted || !autoKey) return;
    // Confidential + fragment in URL: strip it from the visible URL (shoulder
    // surfing, history, copy-from-address-bar). The page keeps it in memory.
    // Non-confidential has no fragment to strip. Preserve the query string.
    if (transfer.confidential) {
      try {
        window.history.replaceState(
          null,
          "",
          window.location.pathname + window.location.search,
        );
      } catch {
        // replaceState can throw under exotic sandboxing; the URL stays as-is.
      }
    }
    const attempt = ++registerAttemptRef.current;
    let cancelled = false;
    (async () => {
      try {
        const ok = await registerKey(autoKey);
        if (cancelled) {
          // Cleanup already ran while the handshake was in flight — drop the
          // key we just registered so it doesn't linger in the SW. While
          // still mounted, skip if a newer attempt superseded us: its key is
          // the one now under this token, and unregistering would break its
          // decryption. After unmount nobody owns the token any more, so
          // every successful registration gets dropped — a later attempt
          // may have failed (ack timeout) and left ours as the survivor.
          if (
            ok &&
            (!mountedRef.current || registerAttemptRef.current === attempt)
          ) {
            unregisterEncryptionKey(token);
          }
          return;
        }
        setEncryptionState(ok ? "ready" : "error");
      } catch {
        if (!cancelled) setEncryptionState("error");
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [
    isEncrypted,
    autoKey,
    registerAttempt,
    transfer.confidential,
    transfer.encryption_chunk_size,
    transfer.files,
    token,
  ]);

  // Unmount-only. Deliberately not in the [token] effect below: that
  // cleanup also runs on an in-place token change (SPA navigation from one
  // /t/… link to another reuses this instance), and a false ``mountedRef``
  // would then turn every later paste and download click into a silent
  // no-op for the rest of the instance's life.
  useEffect(() => {
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // Drop the key from the SW (its in-memory registry and its IndexedDB
  // copy) when the token goes away (unmount, or in-place token change).
  // Covers both the auto path and a pasted key. Also clear the page's
  // in-memory copy: keeping it around after the page is gone would let a
  // stray ``triggerDownload`` (from a lingering handler on a detached DOM
  // node, etc.) re-register a key the user was done with.
  useEffect(() => {
    return () => {
      activeKeyRef.current = null;
      if (registeredRef.current) unregisterEncryptionKey(token);
    };
  }, [token]);

  // Firefox (and Chrome) terminate an idle SW after ~30s. Once handleDownload
  // has returned the streamed Response via respondWith, no further events
  // reach the worker — the browser considers it idle mid-download, kills it,
  // and the ciphertext stream aborts. Ping every 10s while the download page
  // is up (and the SW is ready to serve) to keep it alive. Only spun up for
  // encrypted transfers — legacy plaintext downloads go 302 → S3 direct and
  // don't touch the SW.
  useEffect(() => {
    if (!isEncrypted || encryptionState !== "ready") return;
    return startServiceWorkerKeepalive();
  }, [isEncrypted, encryptionState]);

  // Coming back to the tab (or a bfcache restore): the keepalive was
  // throttled while hidden and the worker may have been replaced. The
  // store covers the next download either way; re-registering here just
  // warms the new instance so the click doesn't pay the IDB round-trip.
  useEffect(() => {
    if (!isEncrypted || encryptionState !== "ready") return;
    const onVisible = () => {
      if (document.visibilityState === "visible") void refreshEncryptionKey();
    };
    document.addEventListener("visibilitychange", onVisible);
    window.addEventListener("pageshow", onVisible);
    return () => {
      document.removeEventListener("visibilitychange", onVisible);
      window.removeEventListener("pageshow", onVisible);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isEncrypted, encryptionState]);

  const submitPastedKey = async () => {
    const key = pastedKey.trim();
    if (!key) return;
    setPasteError(false);
    setEncryptionState("loading");
    ++registerAttemptRef.current;
    try {
      const ok = await registerKey(key);
      if (!mountedRef.current) {
        // The recipient navigated away mid-registration. Drop the key we
        // just parked in the SW so it doesn't outlive the page. No
        // "newer attempt" exemption here: after unmount nobody owns the
        // token, and a later attempt may have failed and left ours behind.
        if (ok) {
          unregisterEncryptionKey(token);
          registeredRef.current = false;
        }
        return;
      }
      setEncryptionState(ok ? "ready" : "need-key");
      if (!ok) setPasteError(true);
    } catch {
      if (!mountedRef.current) return;
      // Malformed key (bad base64 / wrong length). A valid-length but wrong
      // key registers fine and instead fails at download time.
      setEncryptionState("need-key");
      setPasteError(true);
    }
  };

  const copyLink = async () => {
    if (!downloadUrl) return;
    try {
      await navigator.clipboard.writeText(downloadUrl);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      // clipboard unavailable on insecure contexts — silent
    }
  };

  // "Tout télécharger" — there's no server-side zip endpoint yet, so we
  // fan out one presigned download per file. Iframes (rather than anchor
  // clicks) sidestep the browser's user-gesture throttling that silently
  // drops the 2nd+ download when several fire in close succession. The
  // 800ms stagger still leaves time for the "allow multiple downloads"
  // prompt the first time it appears. A real bulk-zip endpoint would
  // replace this entirely. Only clean files are eligible — pending / blocked
  // files are skipped rather than triggering a 202/403 from the backend.
  // "skipped" = scanning disabled on this instance: never scanned, no badge,
  // but downloadable just like "clean".
  const isDownloadable = (s: ScanStatus) =>
    s === "clean" ||
    s === "skipped" ||
    s === "too_large" ||
    s === "unscannable";
  const downloadableFiles = transfer.files.filter((f) =>
    isDownloadable(f.scan_status),
  );
  const refreshKeyForClick = async (): Promise<boolean> => {
    // Re-register the key immediately before a click reaches the SW. In the
    // healthy path the SW is already alive (the keepalive is ticking) and
    // this is a cheap idempotent no-op (~10ms handshake). In the edge
    // case where the SW died anyway (mobile tab was backgrounded long
    // enough for setInterval to be throttled below the idle threshold,
    // browser bug, etc.), this spins it back up + reloads the key so
    // the click doesn't 500 with "Decryption key not loaded". Fail
    // closed (false) if the refresh didn't succeed — better a
    // no-op click than a broken download.
    ++registerAttemptRef.current;
    const ok = await refreshEncryptionKey();
    if (!mountedRef.current) {
      // The recipient navigated away while the handshake was in flight.
      // The unmount cleanup already sent an unregister, but the SW
      // applies registrations asynchronously (importKey), so ours may
      // have landed *after* that delete and the key would outlive the
      // page. Drop it again — unconditionally, nobody owns the token
      // after unmount — and don't bolt an iframe onto a page that's
      // gone. Same guard as submitPastedKey and the auto-register effect.
      if (ok) {
        unregisterEncryptionKey(token);
        registeredRef.current = false;
      }
      return false;
    }
    return ok;
  };
  // Encrypted and legacy-plaintext paths both go through an iframe rather
  // than an anchor click. For plaintext the reason is gesture throttling for
  // multi-file downloads. For encrypted the iframe also avoids a Firefox
  // race: an anchor click triggers a top-level navigation the SW sometimes
  // doesn't intercept on the first click; sub-frame requests don't hit that
  // path and the Content-Disposition header still triggers a download.
  const triggerDownload = async (file: (typeof transfer.files)[number]) => {
    if (isEncrypted) {
      if (!(await refreshKeyForClick())) return;
      const requestId = crypto.randomUUID();
      requestsRef.current.set(requestId, file.id);
      setPending((prev) => new Map(prev).set(requestId, file.id));
      const afterPreview = previewedRef.current.delete(file.id);
      const resume = interruptedRef.current.delete(file.id) || afterPreview;
      const iframe = document.createElement("iframe");
      iframe.style.display = "none";
      iframe.src = streamingDownloadUrl(
        token,
        file.id,
        file.filename,
        recipientToken,
        requestId,
        resume,
      );
      document.body.appendChild(iframe);
      iframesRef.current.set(requestId, iframe);
    } else {
      downloadFile(token, file.id, recipientToken);
    }
  };
  const anyPreparing = preparingIds.size > 0;

  // Previews go through the decryption worker, so encrypted transfers only.
  const [previewedId, setPreviewedId] = useState<string | null>(null);
  const queryClient = useQueryClient();
  useEffect(() => {
    if (previewedId) previewedRef.current.add(previewedId);
  }, [previewedId]);
  const previewed = transfer.files.find((f) => f.id === previewedId);
  const canPreview = (file: (typeof transfer.files)[number]) =>
    isEncrypted &&
    isDownloadable(file.scan_status) &&
    isPreviewable(file.mime_type, file.plaintext_size ?? file.size);
  // The viewer's arrows go through all of them.
  const previewableFiles = transfer.files.filter(canPreview);
  const toPreviewFile = (file: (typeof transfer.files)[number]) => {
    const url = previewUrl(token, file.id, file.filename, recipientToken);
    return {
      id: file.id,
      title: file.filename,
      mimetype: file.mime_type,
      size: file.plaintext_size ?? file.size,
      url,
      url_preview: url,
    };
  };
  const openPreview = async (file: (typeof transfer.files)[number]) => {
    if (await refreshKeyForClick()) setPreviewedId(file.id);
  };

  // The backend decrypts the file for Drive, so it needs the key: never for
  // a confidential transfer.
  const drive = useConfig().DRIVE;
  const { user } = useAuth();
  const canSaveToDrive =
    !!drive?.save_enabled &&
    !!user &&
    !transfer.confidential &&
    !!transfer.encryption_key;
  const fitsDrive = (file: (typeof transfer.files)[number]) =>
    !!drive && (file.plaintext_size ?? file.size) <= drive.save_max_file_size;
  const onDriveFailure = (fileId: string, failure: DriveSaveFailure) => {
    if (!drive) return;
    const name = transfer.files.find((f) => f.id === fileId)?.filename ?? "";
    if (failure === "account_refused") {
      addToast(
        <ToasterItem
          type="warning"
          actions={[
            {
              label: t("Open {{app}}", { app: drive.app_name }),
              showLabel: true,
              onClick: () =>
                window.open(drive.base_url, "_blank", "noopener,noreferrer"),
            },
          ]}
        >
          {t("{{app}} did not accept your account. Open {{app}} once, then try again.", {
            app: drive.app_name,
          })}
        </ToasterItem>,
        { autoClose: 10_000, toastId: "drive-account-refused" },
      );
      return;
    }
    if (failure === "reauth") {
      addToast(
        <ToasterItem
          type="warning"
          actions={[
            {
              label: t("Sign in again"),
              showLabel: true,
              onClick: () => loginAndReturn(),
            },
          ]}
        >
          {t("Sign in again to save files to {{app}}.", {
            app: drive.app_name,
          })}
        </ToasterItem>,
        { autoClose: 10_000, toastId: "drive-reauth" },
      );
      return;
    }
    addToast(
      <ToasterItem type="error">
        {failure === "rejected"
          ? t(
              "{{app}} refused {{name}}: file type not allowed, or storage full.",
              { app: drive.app_name, name },
            )
          : t("{{name}} could not be saved to {{app}}. Try again.", {
              app: drive.app_name,
              name,
            })}
      </ToasterItem>,
      { toastId: `drive-${fileId}` },
    );
  };
  const { states: driveStates, save: saveToDrive } = useDriveSave(
    token,
    recipientToken,
    onDriveFailure,
  );
  const saveToDriveAndNotify = async (fileIds: string[]) => {
    const saved = await saveToDrive(fileIds);
    if (!drive || saved.length === 0) return;
    const single =
      saved.length === 1
        ? transfer.files.find((f) => f.id === saved[0].fileId)
        : undefined;
    addToast(
      <ToasterItem
        actions={
          single
            ? [
                {
                  label: t("Open"),
                  showLabel: true,
                  onClick: () =>
                    window.open(saved[0].url, "_blank", "noopener,noreferrer"),
                },
              ]
            : []
        }
      >
        {single
          ? t("{{name}} saved to {{app}}, in My files.", {
              name: single.filename,
              app: drive.app_name,
            })
          : t("{{count}} files saved to {{app}}, in My files.", {
              count: saved.length,
              app: drive.app_name,
            })}
      </ToasterItem>,
    );
  };
  const anyDriveSaving = [...driveStates.values()].some(
    (s) => s.kind === "saving",
  );
  const driveSavableFiles = downloadableFiles.filter(fitsDrive);
  const driveUnsavedIds = driveSavableFiles
    .filter((f) => {
      const kind = driveStates.get(f.id)?.kind;
      return kind !== "done" && kind !== "saving";
    })
    .map((f) => f.id);
  const saveAllToDrive = () =>
    confirmFirst(
      driveUnsavedIds,
      () => void saveToDriveAndNotify(driveUnsavedIds),
    );
  const driveAction = (
    file: (typeof transfer.files)[number],
    downloadable: boolean,
  ) => {
    if (!canSaveToDrive || !drive || !fitsDrive(file)) return null;
    const state = driveStates.get(file.id);
    if (state?.kind === "done") {
      return (
        <Button
          color="neutral"
          variant="tertiary"
          icon={<ExternalLink />}
          href={state.url}
          target="_blank"
          rel="noopener noreferrer"
          aria-label={t("Open {{name}} in {{app}}", {
            name: file.filename,
            app: drive.app_name,
          })}
          title={t("Open in {{app}}", { app: drive.app_name })}
        />
      );
    }
    const saving = state?.kind === "saving";
    return (
      <Button
        color="neutral"
        variant="tertiary"
        icon={saving ? <ButtonSpinner /> : <FolderDrive />}
        disabled={!downloadable || expired || saving}
        onClick={() =>
          confirmFirst([file.id], () => void saveToDriveAndNotify([file.id]))
        }
        aria-label={t("Save {{name}} to {{app}}", {
          name: file.filename,
          app: drive.app_name,
        })}
        title={
          saving
            ? t("Saving to {{app}}…", { app: drive.app_name })
            : t("Save to {{app}}", { app: drive.app_name })
        }
      />
    );
  };
  const downloadAll = () =>
    confirmFirst(downloadableFiles.map((f) => f.id), downloadAllNow);
  const downloadAllNow = () => {
    downloadableFiles.forEach((file, i) => {
      setTimeout(() => {
        if (isEncrypted) {
          void triggerDownload(file);
        } else {
          downloadFileInIframe(token, file.id, recipientToken);
        }
      }, i * 800);
    });
  };

  // Infected / pending never reach a recipient (the scan gates creation). What
  // does reach them is files never scanned at all — say so: "clean" is a claim
  // we can only make when we actually looked.
  const scanBadge = (status: ScanStatus) => {
    if (status === "clean") {
      return (
        <Tooltip content={t("Scanned, no virus found")} placement="top">
          <span className="file-item__scan file-item__scan--clean">
            <CheckmarkShield />
          </span>
        </Tooltip>
      );
    }
    if (
      status === "too_large" ||
      status === "unscannable" ||
      status === "skipped"
    ) {
      const reason =
        status === "too_large"
          ? t("This file was not scanned for viruses because it is too large.")
          : status === "unscannable"
            ? t(
                "This file was not scanned for viruses: it could not be examined (an encrypted or unreadable archive).",
              )
            : transfer.confidential
              ? t(
                  "Confidential transfer: this file is encrypted, so our antivirus couldn't check it.",
                )
              : t("This file was not scanned for viruses.");
      return (
        <Tooltip content={reason} placement="top">
          <span className="file-item__scan file-item__scan--warning">
            <Warning />
            {t("Not scanned")}
          </span>
        </Tooltip>
      );
    }
    return null;
  };

  return (
    <div className={`download-view${embedded ? " download-view--embedded" : ""}`}>
      {!embedded && (
        <>
          <h1 className="download-view__title">
            {transfer.title || t("Transfer")}
          </h1>

          <div className="download-view__meta">
            {isInbound ? (
              <DepositorMeta
                transfer={transfer}
                className="download-view__meta-item"
              />
            ) : (
              <span className="download-view__meta-item">
                <Globe />
                {t("Public link")}
              </span>
            )}
            <span className="download-view__meta-sep">·</span>
            <span>
              {expired ? t("Expired") : t("Expires")}{" "}
              <RelativeDate iso={transfer.expires_at} />
            </span>
            <span className="download-view__meta-sep">·</span>
            <span>{t("{{count}} file", { count: transfer.files.length })}</span>
            <span className="download-view__meta-sep">·</span>
            <span>{formatFileSize(totalSize)}</span>
            {transfer.auto_archive_on_download && (
              <>
                <span className="download-view__meta-sep">·</span>
                <Tooltip
                  content={
                    isOwner
                      ? t("Single-use link. Deactivates once another user has downloaded or previewed every file.")
                      : t("Single-use link. Deactivates once every file is downloaded or previewed.")
                  }
                  placement="top"
                >
                  <span className="download-view__meta-item">
                    {t("Single use")}
                  </span>
                </Tooltip>
              </>
            )}
            {transfer.confidential && (
              <>
                <span className="download-view__meta-sep">·</span>
                <Tooltip
                  content={t(
                    "Confidential transfer. Only your browser can decrypt it, using a key we never received.",
                  )}
                  placement="top"
                >
                  <span className="download-view__meta-item download-view__meta-item--encryption">
                    <Lock />
                    {t("Confidential")}
                  </span>
                </Tooltip>
              </>
            )}
          </div>

          <hr className="download-view__divider" />
        </>
      )}

      {/* Page-level callouts, kept few: at most one blocking error, then the
          sender's notice, then one security notice (confidential, no
          account, or files not scanned: mutually exclusive). Anything else
          goes in the meta line, a field's help text or the file's row. */}
      {isEncrypted && encryptionState === "error" && (
        <Alert
          type={VariantType.ERROR}
          className="download-view__encryption-error-alert"
        >
          {t(
            "We couldn't set up decryption in your browser. Try a different browser or make sure yours is up to date.",
          )}
        </Alert>
      )}

      {isOwner && recipientToken && transfer.notify_on_download && (
        <Alert type={VariantType.INFO} className="download-view__owner-alert">
          {t(
            "You are signed in as the sender: your own visits and downloads are not recorded, so this recipient's status won't change and no download receipt will be sent. Open the link in a private window to test it.",
          )}
        </Alert>
      )}

      {/* Addressed to whoever receives the files: not shown to the sender on
          their own transfer page, which has its own notice. */}
      {transfer.confidential &&
        transfer.files.length > 0 &&
        !(embedded && !isInbound) && (
        <Alert
          type={VariantType.WARNING}
          className="download-view__scan-alert"
        >
          {t(
            "Confidential transfer: the sender encrypted these files and only your browser can open them. Our antivirus couldn't check them, so make sure you know the sender before opening them.",
          )}
        </Alert>
      )}

      {needsAck && !embedded && (
        <Alert type={VariantType.ERROR} className="download-view__scan-alert">
          {t(
            "This person has no account and the antivirus could not check some of the files. Only open them if you know the sender.",
          )}
        </Alert>
      )}

      <Modal
        size={ModalSize.SMALL}
        isOpen={pendingAck !== null}
        onClose={() => setPendingAck(null)}
        title={t("Files not checked by the antivirus")}
        rightActions={
          <>
            <Button
              color="neutral"
              variant="secondary"
              onClick={() => setPendingAck(null)}
            >
              {t("Cancel")}
            </Button>
            <Button
              color="error"
              onClick={() => {
                const run = pendingAck;
                setAcknowledged(true);
                setPendingAck(null);
                run?.();
              }}
            >
              {t("Download anyway")}
            </Button>
          </>
        }
      >
        <p>
          {t(
            "This person has no account and the antivirus could not check some of the files. Only open them if you know the sender.",
          )}
        </p>
        <ul>
          {transfer.files
            .filter((f) => unscannedIds.has(f.id))
            .map((f) => (
              <li key={f.id}>{f.filename}</li>
            ))}
        </ul>
      </Modal>

      {!transfer.confidential &&
        !needsAck &&
        !embedded &&
        hasUnscannedFiles(transfer.files, (f) => f.scan_status) && (
          <Alert
            type={VariantType.WARNING}
            className="download-view__scan-alert"
          >
            {t(
              "Some files in this transfer couldn't be scanned for viruses. Open them with caution.",
            )}
          </Alert>
        )}

      {/* Email-mode transfers reach the recipient via the notification
          email itself — re-surfacing the URL here invites accidental
          forwarding (the link is single-channel by design). Keep the
          copy pill only for "link" mode. */}
      {/* A deposit's link opens for its owner alone: nothing to share. */}
      {downloadUrl &&
        transfer.sharing_mode === "link" &&
        !isInbound &&
        !embedded && (
        <div className="download-view__link-box">
          <Input
            readOnly
            hideLabel
            label={t("Download link")}
            value={downloadUrl}
            variant="classic"
            fullWidth
            onFocus={(e) => e.currentTarget.select()}
          />
          <Button
            size="small"
            color="neutral"
            variant="tertiary"
            icon={copied ? <Checkmark /> : <Copy />}
            onClick={copyLink}
            aria-label={copied ? t("Link copied!") : t("Copy link")}
            title={copied ? t("Link copied!") : t("Copy link")}
          />
        </div>
      )}

      {transfer.files.length > 0 && (
        <ul
          className="download-view__file-list"
          aria-label={t("Files ({{count}})", {
            count: transfer.files.length,
          })}
        >
          {transfer.files.map((file) => {
            const downloadable = isDownloadable(file.scan_status);
            return (
              <FileItem
                key={file.id}
                icon={
                  <FileIcon
                    file={{ title: file.filename, mimetype: file.mime_type }}
                    type="normal"
                    size={28}
                  />
                }
                name={file.filename}
                size={formatFileSize(file.plaintext_size ?? file.size)}
                state={
                  file.scan_status === "infected" ||
                  file.scan_status === "error"
                    ? "error"
                    : "done"
                }
                extras={
                  <>
                    {transfer.confidential && (
                      <Tooltip
                        content={t("Confidential file")}
                        placement="top"
                      >
                        <span className="file-item__scan file-item__scan--encrypted">
                          <Lock />
                        </span>
                      </Tooltip>
                    )}
                    {scanBadge(file.scan_status)}
                  </>
                }
                action={
                  <span className="file-item__actions">
                    {canPreview(file) && (
                      <Button
                        color="neutral"
                        variant="tertiary"
                        icon={<Eye />}
                        disabled={expired || encryptionState !== "ready"}
                        onClick={() =>
                          confirmFirst(
                            previewableFiles.map((f) => f.id),
                            () => void openPreview(file),
                          )
                        }
                        aria-label={t("Preview {{name}}", {
                          name: file.filename,
                        })}
                        title={t("Preview")}
                      />
                    )}
                    {driveAction(file, downloadable)}
                    <Button
                      color="neutral"
                      variant="tertiary"
                      icon={
                        preparingIds.has(file.id) ? <ButtonSpinner /> : <Download />
                      }
                      disabled={
                        !downloadable ||
                        expired ||
                        encryptionState !== "ready" ||
                        preparingIds.has(file.id)
                      }
                      onClick={() =>
                        confirmFirst([file.id], () => void triggerDownload(file))
                      }
                      aria-label={t("Download {{name}}", { name: file.filename })}
                      title={
                        expired
                          ? t("This transfer has expired.")
                          : !downloadable
                            ? t("Available once the antivirus scan passes")
                            : encryptionState === "ready" &&
                                !preparingIds.has(file.id)
                              ? t("Download")
                              : t("Preparing your download…")
                      }
                    />
                  </span>
                }
              />
            );
          })}
        </ul>
      )}

      {previewed && (
        <FilePreview
          isOpen
          onClose={() => {
            setPreviewedId(null);
            releasePdfPreviews(queryClient);
          }}
          files={previewableFiles.map(toPreviewFile)}
          openedFileId={previewed.id}
          onChangeFile={(file) => {
            if (!file) return;
            setPreviewedId(file.id);
            releasePdfPreviews(queryClient, file.url_preview);
          }}
          handleDownloadFile={() => void triggerDownload(previewed)}
          sidebarContent={
            <PreviewDetails
              name={previewed.filename}
              mimeType={previewed.mime_type}
              size={previewed.plaintext_size ?? previewed.size}
            >
              <dt>{t("Antivirus")}</dt>
              <dd>
                {previewed.scan_status === "clean"
                  ? t("Scanned, no virus found")
                  : t("Not scanned")}
              </dd>
              {transfer.confidential && (
                <>
                  <dt>{t("Encryption")}</dt>
                  <dd>{t("Confidential file")}</dd>
                </>
              )}
            </PreviewDetails>
          }
          pdfWorkerSrc={PDF_WORKER_SRC}
          pdfAssetsUrl={PDF_ASSETS_URL}
        />
      )}

      {isEncrypted && encryptionState === "need-key" && (
        <div className="download-view__key-box">
          <div className="download-view__key-input">
            <Input
              label={t("Decryption key")}
              value={pastedKey}
              onChange={(e) => {
                setPastedKey(e.currentTarget.value);
                setPasteError(false);
              }}
              onKeyDown={(e) => {
                if (e.key === "Enter") void submitPastedKey();
              }}
              variant="classic"
              fullWidth
              state={pasteError ? "error" : "default"}
              text={
                pasteError
                  ? t("That key didn't work. Check it and try again.")
                  : t("Shared with you separately by the sender.")
              }
            />
            <Button
              color="brand"
              onClick={() => void submitPastedKey()}
              disabled={!pastedKey.trim()}
            >
              {t("Unlock")}
            </Button>
          </div>
        </div>
      )}
      {(downloadableFiles.length > 0 || actions) && (
        <div className="download-view__actions">
          {downloadableFiles.length > 0 && (
            <Button
              color="brand"
              icon={
                (isEncrypted && encryptionState === "loading") || anyPreparing ? (
                  <ButtonSpinner />
                ) : (
                  <Download />
                )
              }
              fullWidth
              onClick={downloadAll}
              disabled={
                expired || encryptionState !== "ready" || anyPreparing
              }
              className="download-view__download-all"
            >
              {expired
                ? t("Transfer expired")
                : (isEncrypted && encryptionState === "loading") || anyPreparing
                  ? t("Preparing your download…")
                  : t("Download all")}
            </Button>
          )}
          {canSaveToDrive && drive && driveSavableFiles.length > 0 && (
            <Button
              color="neutral"
              variant="secondary"
              icon={anyDriveSaving ? <ButtonSpinner /> : <FolderDrive />}
              onClick={saveAllToDrive}
              disabled={
                expired || anyDriveSaving || driveUnsavedIds.length === 0
              }
            >
              {anyDriveSaving
                ? t("Saving to {{app}}…", { app: drive.app_name })
                : t("Save all to {{app}}", { app: drive.app_name })}
            </Button>
          )}
          {actions}
        </div>
      )}
    </div>
  );
}
