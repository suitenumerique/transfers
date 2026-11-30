// The key of a confidential transfer never reaches the server: the browser
// that sent it keeps it, so the sender can open the files and copy the full
// link again from this browser.
const keyStorageName = (transferId: string) => `transfer-key:${transferId}`;
// Also kept for this page's life, should storage be blocked.
const sessionKeys = new Map<string, string>();

export function rememberTransferKey(transferId: string, fragment: string) {
  sessionKeys.set(transferId, fragment);
  try {
    localStorage.setItem(keyStorageName(transferId), fragment);
  } catch {
    // Storage blocked: the sender only gets the link once, on creation.
  }
}

export function recallTransferKey(transferId: string): string | null {
  const known = sessionKeys.get(transferId);
  if (known) return known;
  try {
    return localStorage.getItem(keyStorageName(transferId));
  } catch {
    return null;
  }
}

export function forgetTransferKey(transferId: string) {
  sessionKeys.delete(transferId);
  try {
    localStorage.removeItem(keyStorageName(transferId));
  } catch {
    // Nothing stored.
  }
}
