import { useEffect, useState } from "react";
import { createFileRoute, Link, Navigate } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { Button } from "@gouvfr-lasuite/ui-components";
import { ProConnectButton, Spinner, UserMenu } from "@gouvfr-lasuite/ui-components";
import { QuestionMark } from "@gouvfr-lasuite/ui-components/icons";
import { ApiError } from "@/features/api/client";
import { loginAndReturn, logout, useAuth } from "@/features/auth";
import { Gaufre } from "@/features/layouts/components/gaufre";
import { LanguagePicker } from "@/features/layouts/components/main/language-picker";
import { useConfig } from "@/features/providers/config";
import { useDownloadTransfer } from "@/features/transfers/api/useDownload";
import { DownloadView } from "@/features/transfers/components/DownloadView";

type DownloadErrorReason = "expired" | "deactivated" | "not_found";

function getErrorReason(error: unknown): DownloadErrorReason {
  if (error instanceof ApiError) {
    const body = error.body as { reason?: string } | undefined;
    if (
      body?.reason === "expired" ||
      body?.reason === "deactivated" ||
      body?.reason === "not_found"
    ) {
      return body.reason;
    }
  }
  return "not_found";
}

function DownloadPage() {
  const { t } = useTranslation();
  const { token } = Route.useParams();
  // ``?r=<recipient token>`` from the emailed link — see useDownload.
  const { r: recipientToken } = Route.useSearch();
  const config = useConfig();
  const { user } = useAuth();
  // Read before DownloadView strips the key fragment: signing in must come
  // back to the whole link, key included.
  const [returnTo, setReturnTo] = useState(() => {
    const { pathname, search, hash } = window.location;
    return `${pathname}${search}${hash}`;
  });
  // A link pasted again in this tab brings its key in a new fragment.
  // Read in the event itself: DownloadView strips it in a later effect.
  useEffect(() => {
    const onHashChange = () => {
      const { pathname, search, hash } = window.location;
      if (hash) setReturnTo(`${pathname}${search}${hash}`);
    };
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, []);

  const { data, isLoading, isError, error } = useDownloadTransfer(
    token,
    recipientToken,
  );

  const renderContent = () => {
    if (isLoading) {
      return (
        <div className="download-page__status" aria-label={t("Loading...")}>
          <Spinner size="lg" />
        </div>
      );
    }
    if (isError || !data) {
      const reason = getErrorReason(error);
      const messages: Record<DownloadErrorReason, string> = {
        expired: t("This link has expired. Contact the sender."),
        deactivated: t("This link has been deactivated by the sender."),
        not_found: t("This link does not exist."),
      };
      return (
        <p className="download-page__status">{messages[reason]}</p>
      );
    }
    // A deposit is read on the agent's own page, not on the recipients' one.
    if (data.direction === "inbound" && data.id) {
      return <Navigate to="/transfers/$id" params={{ id: data.id }} replace />;
    }
    return (
      <DownloadView
        // Remounted per link: its key and confirmation are its own.
        key={token}
        transfer={data}
        token={token!}
        recipientToken={recipientToken}
        isOwner={data.is_owner}
      />
    );
  };

  return (
    <div className="download-page">
      <header className="download-page__topbar">
        <Link
          to="/"
          className="download-page__brand"
          aria-label={t("Transferts")}
        >
          {/* The bundled "transfers-logo.svg" is the wordmark — icon +
              "Transfers" text already inside the SVG. Don't double up
              with a sibling label or you get two "Transfers" strings. */}
          <img
            src="/images/transfers-logo.svg"
            alt="Transferts"
            height={36}
          />
        </Link>
        <div className="download-page__topbar-right">
          <LanguagePicker size="small" compact />
          <Gaufre />
          {user ? (
            <UserMenu
              user={{
                full_name: user.full_name ?? undefined,
                email: user.email ?? "",
              }}
              logout={logout}
            />
          ) : (
            <ProConnectButton onClick={() => loginAndReturn(returnTo)} />
          )}
        </div>
      </header>

      <main className="download-page__main">{renderContent()}</main>

      {config.HELP_URL && (
        <Button
          color="neutral"
          variant="tertiary"
          size="small"
          icon={<QuestionMark />}
          aria-label={t("Help")}
          title={t("Help")}
          href={config.HELP_URL}
          target="_blank"
          rel="noopener noreferrer"
          className="download-page__help"
        />
      )}
    </div>
  );
}

export const Route = createFileRoute("/t/$token")({
  component: DownloadPage,
  validateSearch: (search: Record<string, unknown>): { r?: string } =>
    typeof search.r === "string" && search.r ? { r: search.r } : {},
});
