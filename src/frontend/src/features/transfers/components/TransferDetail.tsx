import { ComponentType, ReactNode, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Alert, Button, Input, Modal, ModalSize, Tooltip, useModal, VariantType } from "@gouvfr-lasuite/ui-components";
import { FileIcon, Spinner } from "@gouvfr-lasuite/ui-components";
import { Archive, ArrowUpRight, Ban, Checkmark, CheckmarkShield, ChevronDown, Clock, Copy, Download, Edit, Eye, FileDelete, FolderPlus, Globe, History, Hourglass, Inbox, ExternalLink, Lock, Mail, Perso, Retry, Send, Trash, UserCheck, Warning } from "@gouvfr-lasuite/ui-components/icons";
import type { ScanStatus, TransferDetail as TransferDetailType, TransferEvent } from "@/features/api/types";
import { ApiError } from "@/features/api/client";
import { formatFileSize } from "@/features/utils/string-helper";
import { RelativeDate } from "@/features/ui/components/relative-date";
import { useNavigate } from "@tanstack/react-router";
import { useAuth } from "@/features/auth";
import {
  downloadFile,
  transferBaseUrl,
  useDownloadTransfer,
} from "../api/useDownload";
import { useRenameTransfer } from "../api/useRenameTransfer";
import { useResendTransfer } from "../api/useResendTransfer";
import { useDeactivateTransfer } from "../api/useDeactivateTransfer";
import { useHardDeleteTransfer } from "../api/useHardDeleteTransfer";
import { useTransferEvents } from "../api/useTransferEvents";
import { useDeadlineFlag } from "../utils/useDeadlineFlag";
import { hasUnscannedFiles } from "../utils/scanStatus";
import { recallSpaceKey } from "@/features/deposits/spaces";
import { forgetTransferKey, recallTransferKey } from "../utils/transferKeys";
import { DepositorMeta } from "./DepositorMeta";
import { DownloadView } from "./DownloadView";
import { FileItem } from "./FileItem";
import { RecipientStatusList } from "./RecipientStatusList";
import { TransferStatusBadge } from "./TransferStatusBadge";

const EVENT_LABELS: Record<string, string> = {
  transfer_created: "Transfer created",
  email_sent: "Notification email sent",
  invitations_resent: "Invitations resent",
  link_opened: "Link opened",
  file_downloaded: "File downloaded",
  transfer_deactivated_manually: "Transfer deactivated",
  transfer_deactivated_after_first_download: "Deactivated after download",
  transfer_deactivated_after_expiry: "Transfer expired",
  // file_deleted carries ``filename`` in its payload — interpolated below
  // so the row reads "Fichier screenshot.png supprimé" rather than a
  // generic label that forces the user to cross-reference the file list.
  file_deleted: "File {{filename}} deleted",
  deposit_received: "Files deposited",
  inbound_claimed: "Collected",
  transfer_renamed: "Renamed to {{new_title}}",
};

// The history row's icon, by event type.
const EVENT_ICONS: Record<string, ComponentType> = {
  transfer_created: FolderPlus,
  email_sent: Mail,
  invitations_resent: Send,
  link_opened: ExternalLink,
  file_downloaded: Download,
  transfer_deactivated_manually: Ban,
  transfer_deactivated_after_first_download: Archive,
  transfer_deactivated_after_expiry: Hourglass,
  file_deleted: FileDelete,
  transfer_deleted: Trash,
  deposit_received: Inbox,
  inbound_claimed: UserCheck,
  transfer_renamed: Edit,
};

function eventIcon(ev: TransferEvent): ComponentType {
  const payload = ev.payload as Record<string, unknown>;
  if (ev.event_type === "file_downloaded") {
    if (payload.preview === true) return Eye;
    if (payload.resume === true) return Retry;
  }
  return EVENT_ICONS[ev.event_type] ?? History;
}

// What the row's tooltip shows on hover, from the event payload: the file
// for a download, the address for a sent notification. Null when the
// payload has nothing to add (or predates the field).
function eventDetail(ev: TransferEvent): string | null {
  const payload = ev.payload as Record<string, unknown>;
  if (ev.event_type === "file_downloaded" && typeof payload.filename === "string") {
    return payload.filename;
  }
  if (ev.event_type === "email_sent" && typeof payload.email === "string") {
    return payload.email;
  }
  return null;
}

// Turn "amed.benarfa@email.fr" into "Amed Ben Arfa" — purely cosmetic so the
// avatar picks a deterministic color per person. Falls back to the raw email
// when the local-part is uninformative (single segment, digits-only, etc.).

export function TransferDetail({
  transfer,
}: {
  transfer: TransferDetailType;
}) {
  const { t } = useTranslation();
  const { user } = useAuth();
  const deactivateTransfer = useDeactivateTransfer();
  const renameTransfer = useRenameTransfer(transfer.id);
  // The title being edited; null when not editing.
  const [titleDraft, setTitleDraft] = useState<string | null>(null);
  // Set once Enter, Escape or blur ended the edit: closing the input blurs
  // it, and that blur must not save again (or save after Escape).
  const titleDoneRef = useRef(false);
  const startRename = () => {
    titleDoneRef.current = false;
    renameTransfer.reset();
    setTitleDraft(transfer.title);
  };
  const saveTitle = () => {
    if (titleDoneRef.current) return;
    titleDoneRef.current = true;
    const title = titleDraft?.trim();
    setTitleDraft(null);
    if (title && title !== transfer.title) renameTransfer.mutate(title);
  };
  const hardDeleteTransfer = useHardDeleteTransfer();
  const navigate = useNavigate();
  const resendTransfer = useResendTransfer();
  const [copied, setCopied] = useState(false);
  const [recipientsOpen, setRecipientsOpen] = useState(true);
  // True between hitting the resend endpoint and the recipient-invitation
  // task stamping ``notifications_completed_at`` again. Drives the button
  // spinner and triggers a poll of the transfer query so per-recipient
  // statuses refresh in place when the retry lands.
  const [isAwaitingRetry, setIsAwaitingRetry] = useState(false);
  // Snapshots the ``notifications_completed_at`` value at click time so
  // the completion effect waits for a *new* timestamp (not just non-null);
  // otherwise the still-cached previous timestamp would resolve the wait
  // before the task has even re-run.
  const seenCompletionRef = useRef<string | null>(null);
  const deactivateModal = useModal();
  const hardDeleteModal = useModal();
  const events = useTransferEvents(transfer.id);

  // The recipients list below polls the transfer query itself while
  // ``notifications_completed_at`` is null (resend clears it), so the prop
  // updates with the new statuses; this only detects when the retry is done.
  useEffect(() => {
    if (!isAwaitingRetry) return;
    const current = transfer.notifications_completed_at;
    if (current !== null && current !== seenCompletionRef.current) {
      setIsAwaitingRetry(false);
    }
  }, [transfer.notifications_completed_at, isAwaitingRetry]);

  const handleResend = () => {
    seenCompletionRef.current = transfer.notifications_completed_at;
    resendTransfer.mutate(transfer.id, {
      onSuccess: () => setIsAwaitingRetry(true),
    });
  };
  const isRetrying = resendTransfer.isPending || isAwaitingRetry;

  const baseUrl = transferBaseUrl(transfer.public_token);
  // Every finalized transfer is encrypted; null chunk size = legacy plaintext.
  // Encrypted files need the recipient SW to decrypt, which this detail page
  // doesn't run — so per-file download is disabled and the sender uses the
  // link instead.
  const isEncrypted = transfer.encryption_chunk_size != null;
  // A deposit: files sent to this agent by someone without an account. Its
  // link opens for the owner alone, so there is nothing to share.
  const isInbound = transfer.direction === "inbound";
  // A confidential key never reaches the server: only the browser that sent
  // the transfer, or created the deposit's space, knows it.
  const knownKey = !transfer.confidential
    ? null
    : isInbound
      ? transfer.deposit_space
        ? recallSpaceKey(transfer.deposit_space)
        : null
      : recallTransferKey(transfer.id);
  // Normal transfers get a bare, working link (the backend serves the key);
  // a confidential one only from the browser that kept its key.
  const downloadUrl = !transfer.confidential
    ? baseUrl
    : knownKey && baseUrl
      ? `${baseUrl}#${knownKey}`
      : "";
  const canDelete = transfer.owner === user?.id;
  const deleteButton = (
    <Button
      color="error"
      variant="secondary"
      onClick={hardDeleteModal.open}
      disabled={hardDeleteTransfer.isPending}
    >
      {t("Delete permanently")}
    </Button>
  );
  const isPublicLink = transfer.sharing_mode === "link" && !isInbound;
  // Files are opened right here whenever this page can decrypt them: the
  // download endpoint hands the owner a normal transfer's key, and the
  // owner's own downloads are not journaled.
  const ownerDownload = useDownloadTransfer(
    transfer.status === "active" &&
      (isInbound || !transfer.confidential || knownKey)
      ? (transfer.public_token ?? undefined)
      : undefined,
  );
  // The deposit's files show with their "Download all", which takes the
  // delete button on its row.
  const deleteInDownloadView =
    isInbound && Boolean(ownerDownload.data && transfer.public_token);
  // Events recorded through a recipient's personal link carry their id;
  // name them in the history instead of a generic "Recipient".
  const recipientEmailById = new Map(
    transfer.recipients.map((r) => [r.id, r.email]),
  );
  // For encryption, ``size`` is the ciphertext sitting in S3. The user-facing
  // total should be the plaintext bytes they'll eventually save to disk.
  const totalSize = transfer.files.reduce(
    (sum, f) => sum + (f.plaintext_size ?? f.size),
    0,
  );
  // Past ``expires_at`` the link is closed, even while the row stays ACTIVE
  // until the expiry task runs: show it expired, as the backend treats it.
  const deadlinePassed = useDeadlineFlag(
    transfer.expires_at,
    transfer.status === "active",
  );
  const isActive = transfer.status === "active" && !deadlinePassed;
  // A closed transfer never opens again: its key is of no use any more.
  useEffect(() => {
    if (transfer.confidential && !isActive) forgetTransferKey(transfer.id);
  }, [transfer.confidential, transfer.id, isActive]);
  // Only recipients whose first send failed (or never happened) can be
  // retried — backend resend task filters on email_sent_at IS NULL.
  const hasPendingRecipients = transfer.recipients.some(
    (r) => r.email_sent_at === null,
  );

  // Meta summary: single line, single reason. For non-active transfers the
  // "why is it dead" signal replaces the expiry date (which is noise once the
  // transfer is terminal). The deactivation_reason column on the server is the
  // source of truth — we no longer infer it from a mix of status + flags on
  // the client. Active/expired show the expiry as a relative date (+ hover).
  let metaReason: ReactNode;
  if (isActive) {
    metaReason = (
      <>
        {t("Expires")} <RelativeDate iso={transfer.expires_at} />
      </>
    );
  } else if (deadlinePassed || transfer.deactivation_reason === "expired") {
    metaReason = (
      <>
        {t("Expired")} <RelativeDate iso={transfer.expires_at} />
      </>
    );
  } else if (transfer.deactivation_reason === "first_download") {
    metaReason = t("Deactivated after download");
  } else if (transfer.deactivation_reason === "manual" || !transfer.deactivation_reason) {
    metaReason = t("Deactivated by you");
  } else {
    metaReason = t("Deactivated");
  }

  const copyLink = async () => {
    if (!downloadUrl) return;
    try {
      await navigator.clipboard.writeText(downloadUrl);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      // clipboard API unavailable (insecure context) — silently swallow
    }
  };

  const handleDownload = (fileId: string) => {
    if (!transfer.public_token) return;
    // Encrypted files need the recipient SW to decrypt, which this page
    // doesn't run — the button is disabled below. Only legacy plaintext
    // transfers use the plain backend redirect.
    if (isEncrypted) return;
    downloadFile(transfer.public_token, fileId);
  };

  const handleDeactivateConfirm = () => {
    deactivateModal.close();
    deactivateTransfer.mutate(transfer.id);
  };

  const handleHardDeleteConfirm = () => {
    // Close the modal + nav away ONLY on success. On failure (the
    // backend refuses ACTIVE for defense-in-depth, and the S3 wipe on
    // PENDING_FILE_DELETION can fail transiently — "try again in a
    // moment" per the viewset), leaving the modal open lets the user
    // see the error message and retry from the same click. The confirm
    // button already disables via ``isPending`` so no double-fire.
    hardDeleteTransfer.mutate(transfer.id, {
      onSuccess: () => {
        forgetTransferKey(transfer.id);
        hardDeleteModal.close();
        void navigate({ to: "/" });
      },
    });
  };

  const closeHardDeleteModal = () => {
    // Clear a lingering error state so re-opening the modal (or the
    // ``Cancel`` after a failed attempt) starts from a clean slate
    // instead of surfacing the previous attempt's message.
    hardDeleteTransfer.reset();
    hardDeleteModal.close();
  };

  const hardDeleteErrorMessage = (): string | null => {
    if (!hardDeleteTransfer.isError) return null;
    // DRF ValidationError body is ``{field: ["message"]}``; grab the
    // first message we find so the user sees the backend's own copy
    // ("Deactivate it first…" / "Try again in a moment.") instead of
    // a generic "Bad Request".
    const err = hardDeleteTransfer.error;
    if (err instanceof ApiError && err.body && typeof err.body === "object") {
      for (const val of Object.values(err.body as Record<string, unknown>)) {
        if (typeof val === "string") return val;
        if (Array.isArray(val) && typeof val[0] === "string") return val[0];
      }
    }
    return err instanceof Error ? err.message : t("Something went wrong. Please try again.");
  };

  // Sender-side mirror of the recipient's antivirus badge. The recap shows
  // the same state the recipient sees so that, when a recipient flags an
  // infected file, the sender can confirm it from their own view. The
  // useTransfer query polls while anything is "pending", so a freshly
  // uploaded file flips from "scanning…" to clean/blocked without a reload.
  // A finalized transfer's files are always clean (scan gates creation), so the
  // recap badge is just the "validated" mark. "skipped" (scanning off) = none.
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
    if (status === "too_large" || status === "unscannable") {
      return (
        <Tooltip
          content={
            status === "too_large"
              ? t(
                  "File too large to scan. The transfer can still be created, but the recipient will be told this file was not scanned.",
                )
              : t(
                  "This file could not be scanned (an encrypted or unreadable archive). It was sent unscanned, and the recipient is told so.",
                )
          }
          placement="top"
        >
          <span className="file-item__scan file-item__scan--warning">
            <Warning />
          </span>
        </Tooltip>
      );
    }
    return null;
  };

  return (
    <div className="transfer-detail">
      <header className="transfer-detail__header">
        {titleDraft === null ? (
          <>
            <h1 className="transfer-detail__title">
              {transfer.title || t("Untitled")}
            </h1>
            <Button
              color="neutral"
              variant="tertiary"
              size="small"
              icon={<Edit />}
              onClick={startRename}
              // Reopened mid-save, the editor would show the old title.
              disabled={renameTransfer.isPending}
              aria-label={t("Rename")}
              title={t("Rename")}
            />
          </>
        ) : (
          <form
            className="transfer-detail__title-form"
            onSubmit={(e) => {
              e.preventDefault();
              saveTitle();
            }}
          >
            <input
              className="transfer-detail__title-input"
              value={titleDraft}
              onChange={(e) => setTitleDraft(e.currentTarget.value)}
              onBlur={saveTitle}
              onKeyDown={(e) => {
                if (e.key === "Escape") {
                  titleDoneRef.current = true;
                  setTitleDraft(null);
                }
              }}
              maxLength={80}
              aria-label={t("Title")}
              autoFocus
            />
          </form>
        )}
        {transfer.status !== "active" ? (
          <TransferStatusBadge status={transfer.status} />
        ) : (
          deadlinePassed && <TransferStatusBadge status="expired" />
        )}
      </header>
      {renameTransfer.isError && (
        <Alert type={VariantType.ERROR} className="transfer-detail__scan-alert">
          {t("The title could not be saved. Please try again.")}
        </Alert>
      )}

      <div className="transfer-detail__meta">
        {/* Both sharing modes expose a public token — the email flow is
            just a notified variant. Label stays "Public link" either way
            to match the recap mocks. */}
        {isInbound ? (
          <DepositorMeta
            transfer={transfer}
            className="transfer-detail__meta-item"
          />
        ) : (
          <span className="transfer-detail__meta-item">
            <Globe />
            {t("Public link")}
          </span>
        )}
        <span className="transfer-detail__meta-sep">·</span>
        <span>{metaReason}</span>
        <span className="transfer-detail__meta-sep">·</span>
        <span>{t("{{count}} file", { count: transfer.files.length })}</span>
        <span className="transfer-detail__meta-sep">·</span>
        <span>{formatFileSize(totalSize)}</span>
        {transfer.auto_archive_on_download && isActive && (
          <>
            <span className="transfer-detail__meta-sep">·</span>
            <Tooltip
              content={t(
                "Single-use link. Deactivates after full download by another user.",
              )}
              placement="top"
            >
              <span className="transfer-detail__meta-auto-archive">
                {t("Single use")}
              </span>
            </Tooltip>
          </>
        )}
        {transfer.confidential && (
          <>
            <span className="transfer-detail__meta-sep">·</span>
            <Tooltip
              content={
                knownKey && !isInbound
                  ? t(
                      "This transfer is confidential. Its decryption key is kept in this browser only; we never received it.",
                    )
                  : t(
                      "This transfer is confidential. The decryption key was only available when you created it; we never received it and don't keep it.",
                    )
              }
              placement="top"
            >
              <span className="transfer-detail__meta-item transfer-detail__meta-item--encryption">
                <Lock />
                {t("Confidential")}
              </span>
            </Tooltip>
          </>
        )}
      </div>

      {/* Page-level callouts — mirror TransferForm/TransferSuccess so the
          sender sees the same warnings on the recap view they saw before
          send. Confidential and "some files not scanned" are mutually
          exclusive: a confidential transfer bypasses the scan by design,
          and its banner already covers the "no scan" outcome. Strings
          reused from TransferForm to avoid a second translation surface. */}
      {/* A deposit was encrypted by its depositor, not by this agent: the
          download view below gives the recipient's notice instead. */}
      {transfer.confidential && !isInbound && transfer.files.length > 0 && (
        <Alert
          type={VariantType.INFO}
          className="transfer-detail__scan-alert"
        >
          {t(
            "These files are encrypted before they leave your browser and our servers can't open them, so the antivirus check is skipped. Anyone with the link and its decryption key can read them.",
          )}
        </Alert>
      )}

      {!transfer.confidential &&
        hasUnscannedFiles(transfer.files, (f) => f.scan_status) &&
        (isInbound ? (
          <Alert
            type={VariantType.ERROR}
            className="transfer-detail__scan-alert"
          >
            {t(
              "This person has no account and the antivirus could not check some of the files. Only open them if you know the sender.",
            )}
          </Alert>
        ) : (
          <Alert
            type={VariantType.WARNING}
            className="transfer-detail__scan-alert"
          >
            {t(
              "Some files couldn't be scanned for viruses. The recipient will see the same notice.",
            )}
          </Alert>
        ))}

      {downloadUrl && !isInbound && (
        <div className="transfer-detail__link-box">
          <Input
            readOnly
            hideLabel
            label={t("Download link")}
            value={downloadUrl}
            variant="classic"
            fullWidth
            onFocus={(e) => e.currentTarget.select()}
          />
          {/* Link stays visible on deactivated transfers for reference,
              but copying is disabled, the URL no longer resolves. */}
          <Button
            size="small"
            color="neutral"
            variant="tertiary"
            icon={copied ? <Checkmark /> : <Copy />}
            onClick={copyLink}
            disabled={!isActive}
            aria-label={copied ? t("Link copied!") : t("Copy link")}
            title={copied ? t("Link copied!") : t("Copy link")}
          />
        </div>
      )}

      {!isPublicLink && transfer.recipients.length > 0 && (
        <section
          className={`transfer-detail__recipients-box${
            recipientsOpen ? " transfer-detail__recipients-box--open" : ""
          }`}
        >
          <button
            type="button"
            className="transfer-detail__recipients-toggle"
            onClick={() => setRecipientsOpen((o) => !o)}
            aria-expanded={recipientsOpen}
          >
            <span className="transfer-detail__recipients-chevron">
              <ChevronDown />
            </span>
            <span>
              {t("Recipients ({{count}})", {
                count: transfer.recipients.length,
              })}
            </span>
          </button>
          {recipientsOpen && <RecipientStatusList transfer={transfer} />}
        </section>
      )}

      {ownerDownload.isLoading ? (
        <Spinner />
      ) : ownerDownload.isError ? (
        <Alert type={VariantType.ERROR} className="transfer-detail__scan-alert">
          {t("The files could not be loaded.")}{" "}
          <Button
            size="small"
            color="neutral"
            variant="tertiary"
            onClick={() => void ownerDownload.refetch()}
          >
            {t("Retry")}
          </Button>
        </Alert>
      ) : ownerDownload.data && transfer.public_token ? (
        <DownloadView
          // Remounted per deposit: its key and confirmation are its own.
          key={transfer.public_token}
          transfer={ownerDownload.data}
          token={transfer.public_token}
          isOwner
          embedded
          // Beside "Download all" rather than on a row of its own.
          actions={isInbound && canDelete ? deleteButton : undefined}
          knownKey={knownKey}
        />
      ) : (
        <ul
          className="transfer-detail__file-list"
          aria-label={t("Files ({{count}})", { count: transfer.files.length })}
        >
          {transfer.files.map((file) => {
            const downloadable =
              file.scan_status === "clean" ||
              file.scan_status === "skipped" ||
              file.scan_status === "too_large" ||
              file.scan_status === "unscannable";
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
                  <Button
                    color="neutral"
                    variant="tertiary"
                    icon={<Download />}
                    onClick={() => handleDownload(file.id)}
                    disabled={
                      !isActive ||
                      !transfer.public_token ||
                      !downloadable ||
                      isEncrypted
                    }
                    aria-label={t("Download {{name}}", { name: file.filename })}
                    title={
                      isEncrypted
                        ? t(
                            "Open the download link to get this file — it decrypts in your browser.",
                          )
                        : t("Download")
                    }
                  />
                }
              />
            );
          })}
        </ul>
      )}

      {isActive && !isInbound && (
        <div className="transfer-detail__actions">
          {isPublicLink && downloadUrl ? (
            // No downloadUrl for a confidential transfer whose key this
            // browser does not hold: hide the button rather than offer a
            // link that cannot open the files.
            <Button
              color="brand"
              icon={copied ? <Checkmark /> : <Copy />}
              onClick={copyLink}
            >
              {copied ? t("Link copied!") : t("Copy link")}
            </Button>
          ) : hasPendingRecipients ? (
            // Email mode: retries the backend resend task, which only
            // re-emails recipients whose first send failed (email_sent_at
            // is NULL). Hidden entirely when nothing is pending — there's
            // nothing meaningful to do. The spinner stays on through the
            // POST + the polling window until the task stamps
            // ``notifications_completed_at`` again.
            <Button
              color="brand"
              icon={isRetrying ? <Spinner size="sm" /> : <ArrowUpRight />}
              onClick={handleResend}
              disabled={isRetrying}
            >
              {isRetrying ? t("Sending...") : t("Retry sending")}
            </Button>
          ) : null}
          <Button
            color="error"
            variant="secondary"
            onClick={deactivateModal.open}
            disabled={deactivateTransfer.isPending}
          >
            {t("Deactivate")}
          </Button>
        </div>
      )}

      {/* Hard-delete: hidden on ``ACTIVE`` so an agent doesn't silently
          kill a live link — they have to click Deactivate first, which
          makes the "the link is going away" step explicit. On
          ``PENDING_FILE_DELETION`` (grace window running) and
          ``DEACTIVATED`` (S3 already purged) the button is safe:
          the backend wipes any remaining S3 bytes before dropping the
          row so the periodic sweep never sees orphaned keys. */}
      {/* A deposit has no link to close first: only its owners download
          it, so it is deleted at once, files included. A space's members
          read its deposits but cannot delete them. */}
      {(!isActive || isInbound) &&
        canDelete &&
        !deleteInDownloadView && (
        <div className="transfer-detail__actions">{deleteButton}</div>
      )}

      <section className="transfer-detail__history">
        <h2 className="transfer-detail__history-title">{t("History")}</h2>
        {events.isLoading ? (
          <Spinner />
        ) : !events.data || events.data.results.length === 0 ? (
          <p className="transfer-detail__history-empty">
            {t("No activity yet.")}
          </p>
        ) : (
          <div className="transfer-detail__history-table">
            <div className="transfer-detail__history-head">
              <div className="transfer-detail__history-col">
                {t("Activity")}
              </div>
              <div className="transfer-detail__history-col">
                <Clock />
                {t("Date")}
              </div>
              <div className="transfer-detail__history-col">
                <Perso />
                {t("By")}
              </div>
            </div>
            {events.data.results.map((ev) => {
              const payload = ev.payload as Record<string, unknown>;
              const label = t(
                ev.event_type === "file_downloaded" && payload.resume === true
                  ? "Download resumed"
                  : ev.event_type === "file_downloaded" &&
                      payload.preview === true
                    ? "File viewed"
                    : (EVENT_LABELS[ev.event_type] ?? ev.event_type),
                payload,
              );
              const by =
                ev.actor_type === "agent"
                  ? // A space's member acting on a shared deposit is not you.
                    ev.actor_id && user && ev.actor_id !== user.id
                    ? t("Another member")
                    : t("You")
                  : isInbound
                    ? transfer.depositor_email
                    : (recipientEmailById.get(ev.recipient_id ?? "") ??
                      t("Recipient"));
              const detail =
                ev.event_type === "transfer_renamed" &&
                typeof payload.old_title === "string"
                  ? t("Previous title: {{old_title}}", payload)
                  : eventDetail(ev);
              const EventIcon = eventIcon(ev);
              const activity = (
                <div className="transfer-detail__history-activity">
                  <span
                    className="transfer-detail__history-tile"
                    aria-hidden="true"
                  >
                    <EventIcon />
                  </span>
                  <span>{label}</span>
                </div>
              );
              return (
                <div key={ev.id} className="transfer-detail__history-row">
                  {detail ? (
                    <Tooltip content={detail} placement="top">
                      {activity}
                    </Tooltip>
                  ) : (
                    activity
                  )}
                  <div className="transfer-detail__history-date">
                    <RelativeDate iso={ev.created_at} />
                  </div>
                  <div
                    className="transfer-detail__history-actor"
                    title={by ?? undefined}
                  >
                    {by}
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </section>

      <Modal
        size={ModalSize.SMALL}
        isOpen={deactivateModal.isOpen}
        onClose={deactivateModal.close}
        title={t("Confirm deactivate")}
        rightActions={
          <>
            <Button
              color="neutral"
              variant="secondary"
              onClick={deactivateModal.close}
            >
              {t("Cancel")}
            </Button>
            <Button
              color="error"
              onClick={handleDeactivateConfirm}
              disabled={deactivateTransfer.isPending}
            >
              {t("Deactivate")}
            </Button>
          </>
        }
      >
        {t("This link will no longer work and files will be deleted.")}
      </Modal>

      <Modal
        size={ModalSize.SMALL}
        isOpen={hardDeleteModal.isOpen}
        onClose={closeHardDeleteModal}
        title={t("Delete permanently")}
        rightActions={
          <>
            <Button
              color="neutral"
              variant="secondary"
              onClick={closeHardDeleteModal}
            >
              {t("Cancel")}
            </Button>
            <Button
              color="error"
              onClick={handleHardDeleteConfirm}
              disabled={hardDeleteTransfer.isPending}
            >
              {t("Delete permanently")}
            </Button>
          </>
        }
      >
        {hardDeleteTransfer.isError && (
          <Alert
            type={VariantType.ERROR}
            className="transfer-detail__hard-delete-error"
          >
            {hardDeleteErrorMessage()}
          </Alert>
        )}
        {isInbound
          ? t(
              "This is irreversible. Permanently deletes these files. The activity log is kept for audit.",
            )
          : t(
              "This is irreversible. Permanently deletes this transfer and its recipients. The activity log is kept for audit.",
            )}
      </Modal>
    </div>
  );
}
