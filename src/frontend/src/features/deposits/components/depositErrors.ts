import i18n from "i18next";
import { ApiError } from "@/features/api/client";
import { userFacingError } from "@/features/utils/user-facing-error";

function reasonOf(err: unknown): string | undefined {
  if (!(err instanceof ApiError)) return undefined;
  return (err.body as { reason?: string } | undefined)?.reason;
}

// What to tell a depositor when a step fails. The backend's reasons first,
// then the generic upload / network messages.
export function depositErrorMessage(err: unknown): string {
  const reason = reasonOf(err);
  const t = i18n.t.bind(i18n);
  if (err instanceof ApiError && err.status === 429) {
    return t("Too many deposits or code requests for now. Try again later.");
  }
  switch (reason) {
    case "recipient_not_allowed":
      return t("Files can't be sent to this address here.");
    case "not_found":
      return t("This deposit link does not exist.");
    case "disabled":
      return t("Sending files without an account is not available here.");
    case "expired":
      return t("This code has expired. Ask for a new one.");
    case "too_many_attempts":
      return t("Too many wrong codes. Ask for a new one.");
    case "session":
      return t(
        "Your deposit session has ended. Your files may already have been sent: check your email for a confirmation before starting again.",
      );
    case "closed":
      return t("This recipient no longer accepts deposits.");
    case "scan_blocked":
      return t("A virus was detected. Your deposit was blocked and not sent.");
    case "scan_file_error":
      return t(
        "A file could not be scanned and was blocked. Remove it to send the others.",
      );
    case "scan_error":
      return t("The antivirus scan could not complete. Try sending again.");
  }
  // A field the backend refused: only the email fields can be, past the
  // browser's own checks.
  if (err instanceof ApiError && err.status === 400) {
    const body = err.body as Record<string, unknown> | undefined;
    if (body?.depositor_email) return t("Your email address is not valid.");
    if (body?.recipient_email) return t("The recipient's email address is not valid.");
  }
  if (err instanceof Error && err.message === "finalize_timeout") {
    return t("Sending is taking too long. Please try again.");
  }
  return userFacingError(err);
}
