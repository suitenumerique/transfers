import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { formatFileSize } from "@/features/utils/string-helper";

interface Props {
  name: string;
  mimeType: string;
  size: number;
  // Rows after type and size, as <dt>/<dd> pairs.
  children?: ReactNode;
}

// Content of the preview's information drawer (the (i) button).
export function PreviewDetails({ name, mimeType, size, children }: Props) {
  const { t } = useTranslation();
  return (
    <div className="preview-details">
      <h2 className="preview-details__title">{name}</h2>
      <dl className="preview-details__list">
        <dt>{t("File type")}</dt>
        <dd>{mimeType || t("Unknown")}</dd>
        <dt>{t("Size")}</dt>
        <dd>{formatFileSize(size)}</dd>
        {children}
      </dl>
    </div>
  );
}
