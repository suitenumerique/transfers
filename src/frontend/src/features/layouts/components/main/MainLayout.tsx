import { type PropsWithChildren } from "react";
import { Link } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { MainLayout as UIKitLayout } from "@gouvfr-lasuite/ui-components";
import { Button } from "@gouvfr-lasuite/ui-components";
import { LanguagePicker } from "@/features/layouts/components/main/language-picker";
import { ShellLayout } from "@/features/layouts/components/shell";
import { Gaufre } from "../gaufre";
import { useAuth, loginAndReturn } from "@/features/auth";

export function MainLayout({ children }: PropsWithChildren) {
  const { t } = useTranslation();
  const { user } = useAuth();

  // Authenticated users get the app shell (sidebar + minimal top bar).
  if (user) {
    return <ShellLayout>{children}</ShellLayout>;
  }

  // Unauthenticated: keep the UI Kit header-only layout for the landing page.
  return (
    <UIKitLayout
      hideLeftPanelOnDesktop
      icon={
        <Link to="/" aria-label={t("Home")}>
          <img src="/images/transfers-logo.svg" alt="Transferts" height={40} />
        </Link>
      }
      rightHeaderContent={
        <>
          <Gaufre />
          <LanguagePicker size="small" compact />
          <Button size="small" onClick={() => loginAndReturn()}>
            {t("Sign in")}
          </Button>
        </>
      }
    >
      {children}
    </UIKitLayout>
  );
}
