import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, apiFetch } from "@/features/api/client";
import { withRecipient } from "./useDownload";

export type DriveExportStatus =
  | "pending"
  | "uploading"
  | "uploaded"
  | "done"
  | "failed";

export interface DriveExport {
  id: string;
  file_id: string;
  status: DriveExportStatus;
  error: string;
  // Set once the file is in Drive.
  drive_url: string | null;
}

export type DriveSaveState = { kind: "saving" } | { kind: "done"; url: string };

// "rejected": Drive refused the file (type not allowed, storage full).
// "reauth": the Drive call needs a fresh sign-in (expired OIDC access token).
// "account_refused": Drive refused a valid token, usually because the user
// never opened Drive.
export type DriveSaveFailure =
  | "rejected"
  | "error"
  | "reauth"
  | "account_refused";

export interface DriveSavedFile {
  fileId: string;
  url: string;
}

const POLL_INTERVAL_MS = 2000;
// Drive or the network can fail for a moment: the export stays open on the
// backend, so polling it again is enough.
const MAX_TRANSIENT_ERRORS = 5;

const FAILURES: readonly string[] = [
  "rejected",
  "error",
  "reauth",
  "account_refused",
];
// These fail every file the same way: stop the rest of the queue.
const BLOCKING: readonly string[] = ["reauth", "account_refused"];

function isFailure(outcome: string | null): outcome is DriveSaveFailure {
  return outcome !== null && FAILURES.includes(outcome);
}

export function failureFromExport(exp: DriveExport): DriveSaveFailure | null {
  if (exp.status !== "failed") return null;
  return exp.error === "rejected" ? "rejected" : "error";
}

export function failureFromError(error: unknown): DriveSaveFailure {
  if (!(error instanceof ApiError)) return "error";
  const reason = (error.body as { reason?: string } | undefined)?.reason;
  if (reason === "drive_reauth") return "reauth";
  if (reason === "drive_account_refused") return "account_refused";
  if (reason === "drive_rejected") return "rejected";
  return "error";
}

async function startSave(
  token: string,
  fileId: string,
  recipientToken?: string,
): Promise<DriveExport> {
  const exp = await apiFetch<DriveExport>(
    withRecipient(
      `/downloads/${token}/files/${fileId}/save-to-drive/`,
      recipientToken,
    ),
    { method: "POST" },
  );
  // A 202 without an export: the antivirus still holds the file back.
  if (!exp?.id) throw new Error("The file is not available yet.");
  return exp;
}

// The backend closes the upload on Drive in this same call once the worker
// has sent the bytes, so it doubles as the progress poll.
function completeSave(exportId: string): Promise<DriveExport> {
  return apiFetch<DriveExport>(`/drive-exports/${exportId}/complete/`, {
    method: "POST",
  });
}

// Copies transfer files into the signed-in user's Drive, one export per
// file, and tracks each until Drive has it. Keyed by file id. A failed file
// goes back to its initial state, and ``onFailure`` reports it. ``save``
// resolves with the files that reached Drive.
export function useDriveSave(
  token: string,
  recipientToken: string | undefined,
  onFailure: (fileId: string, failure: DriveSaveFailure) => void,
) {
  const [states, setStates] = useState<Map<string, DriveSaveState>>(
    () => new Map(),
  );
  const mountedRef = useRef(true);
  const onFailureRef = useRef(onFailure);
  useEffect(() => {
    onFailureRef.current = onFailure;
  });
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const setState = useCallback(
    (fileId: string, state: DriveSaveState | null) => {
      if (!mountedRef.current) return;
      setStates((prev) => {
        const next = new Map(prev);
        if (state) next.set(fileId, state);
        else next.delete(fileId);
        return next;
      });
    },
    [],
  );

  const saveOne = useCallback(
    async (fileId: string): Promise<DriveSaveFailure | string | null> => {
      setState(fileId, { kind: "saving" });
      const run = async (): Promise<DriveSaveFailure | string | null> => {
        let exp = await startSave(token, fileId, recipientToken);
        let transientErrors = 0;
        while (mountedRef.current) {
          if (exp.status === "done" && exp.drive_url) {
            setState(fileId, { kind: "done", url: exp.drive_url });
            return exp.drive_url;
          }
          const failure = failureFromExport(exp);
          if (failure) return failure;
          await new Promise((r) => setTimeout(r, POLL_INTERVAL_MS));
          try {
            exp = await completeSave(exp.id);
            transientErrors = 0;
          } catch (error) {
            const transient = failureFromError(error) === "error";
            if (!transient || ++transientErrors >= MAX_TRANSIENT_ERRORS) {
              throw error;
            }
          }
        }
        return null;
      };
      let outcome: DriveSaveFailure | string | null;
      try {
        outcome = await run();
      } catch (error) {
        outcome = failureFromError(error);
      }
      if (isFailure(outcome)) {
        setState(fileId, null);
        if (mountedRef.current) onFailureRef.current(fileId, outcome);
      }
      return outcome;
    },
    [token, recipientToken, setState],
  );

  // One file after the other: Drive's upload URL expires about a minute
  // after the export starts, so an export must not wait in the worker queue
  // behind another one. A failure that hits every file stops the queue.
  const save = useCallback(
    async (fileIds: string[]): Promise<DriveSavedFile[]> => {
      const saved: DriveSavedFile[] = [];
      for (const fileId of fileIds) setState(fileId, { kind: "saving" });
      for (const [index, fileId] of fileIds.entries()) {
        if (!mountedRef.current) break;
        const outcome = await saveOne(fileId);
        if (outcome && BLOCKING.includes(outcome)) {
          for (const rest of fileIds.slice(index + 1)) setState(rest, null);
          break;
        }
        if (outcome && !isFailure(outcome))
          saved.push({ fileId, url: outcome });
      }
      return saved;
    },
    [saveOne, setState],
  );

  return { states, save };
}
