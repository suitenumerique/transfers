// The key of a confidential transfer never reaches the server: the browser
// that sent it keeps it, so the sender can open the files and copy the full
// link again from this browser. The key alone opens nothing: the link token
// stays behind the sender's account. Each key goes once its transfer expires.
const KEY_PREFIX = "transfer-key:";
const keyStorageName = (transferId: string) => `${KEY_PREFIX}${transferId}`;

interface StoredKey {
  fragment: string;
  expiresAt: string;
}

// Also kept for this page's life, should storage be blocked.
const sessionKeys = new Map<string, StoredKey>();

function parse(raw: string | null): StoredKey | null {
  try {
    const stored = JSON.parse(raw ?? "") as Partial<StoredKey>;
    return typeof stored.fragment === "string" &&
      typeof stored.expiresAt === "string"
      ? (stored as StoredKey)
      : null;
  } catch {
    return null;
  }
}

const hasExpired = (stored: StoredKey) =>
  !(Date.parse(stored.expiresAt) > Date.now());

let purged = false;

// Also drops entries this code cannot read, such as keys stored without a date.
function purgeExpiredTransferKeys() {
  if (purged) return;
  purged = true;
  try {
    for (let i = localStorage.length - 1; i >= 0; i--) {
      const name = localStorage.key(i);
      if (!name?.startsWith(KEY_PREFIX)) continue;
      const stored = parse(localStorage.getItem(name));
      if (!stored || hasExpired(stored)) localStorage.removeItem(name);
    }
  } catch {
    // Storage blocked: nothing stored.
  }
}

export function rememberTransferKey(
  transferId: string,
  fragment: string,
  expiresAt: string,
) {
  purgeExpiredTransferKeys();
  sessionKeys.set(transferId, { fragment, expiresAt });
  try {
    localStorage.setItem(
      keyStorageName(transferId),
      JSON.stringify({ fragment, expiresAt } satisfies StoredKey),
    );
  } catch {
    // Storage blocked: the sender only gets the link once, on creation.
  }
}

export function recallTransferKey(transferId: string): string | null {
  purgeExpiredTransferKeys();
  let stored = sessionKeys.get(transferId) ?? null;
  try {
    stored ??= parse(localStorage.getItem(keyStorageName(transferId)));
  } catch {
    // Storage blocked: only this page's keys.
  }
  if (!stored) return null;
  if (hasExpired(stored)) {
    forgetTransferKey(transferId);
    return null;
  }
  return stored.fragment;
}

export function forgetTransferKey(transferId: string) {
  sessionKeys.delete(transferId);
  try {
    localStorage.removeItem(keyStorageName(transferId));
  } catch {
    // Nothing stored.
  }
}
