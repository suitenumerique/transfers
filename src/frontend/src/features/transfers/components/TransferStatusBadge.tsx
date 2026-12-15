import { useTranslation } from "react-i18next";
import { Badge } from "@gouvfr-lasuite/ui-components";

import type { TransferStatus } from "@/features/api/types";

// ``expired`` is UI-only: the row is still ACTIVE server-side, but its
// ``expires_at`` has passed, which already closes the link; the expiry
// task only catches up on the status.
//
// pending_file_deletion shares the "deactivated" look with deactivated:
// from the agent's point of view the transfer is already dead (link
// closed). The remaining S3 purge is communicated in the meta line, not
// the badge, so we keep the badge honest and uniform across terminal
// states.
type BadgeStatus = TransferStatus | "expired";

const STATUS_MAP: Record<
  BadgeStatus,
  { labelKey: string; type: "success" | "warning" | "danger" }
> = {
  active: { labelKey: "Active", type: "success" },
  expired: { labelKey: "Expired", type: "danger" },
  pending_file_deletion: { labelKey: "Deactivated", type: "danger" },
  deactivated: { labelKey: "Deactivated", type: "danger" },
};

export function TransferStatusBadge({ status }: { status: BadgeStatus }) {
  const { t } = useTranslation();
  const { labelKey, type } = STATUS_MAP[status];
  return <Badge type={type}>{t(labelKey)}</Badge>;
}
