import { useEffect, useRef, useState } from "react";
import { FilePreview } from "@gouvfr-lasuite/ui-components";
import { useQueryClient } from "@tanstack/react-query";
import {
  PDF_ASSETS_URL,
  PDF_WORKER_SRC,
  releasePdfPreviews,
} from "../utils/preview";
import { PreviewDetails } from "./PreviewDetails";

export interface LocalFile {
  id: string;
  file: File;
}

interface Opened {
  files: (LocalFile & { url: string })[];
  currentId: string;
}

// Preview of files still in the browser (dropped, not sent yet): the viewer
// reads them through blob: URLs, released when the preview closes.
export function useLocalPreview() {
  const [opened, setOpened] = useState<Opened | null>(null);
  const queryClient = useQueryClient();
  const urlsRef = useRef<string[]>([]);

  const release = () => {
    urlsRef.current.forEach((url) => URL.revokeObjectURL(url));
    urlsRef.current = [];
  };
  useEffect(() => release, []);

  // ``files`` are the ones the viewer's arrows go through.
  const open = (files: LocalFile[], currentId: string) => {
    release();
    const withUrls = files.map((f) => ({
      ...f,
      url: URL.createObjectURL(f.file),
    }));
    urlsRef.current = withUrls.map((f) => f.url);
    setOpened({ files: withUrls, currentId });
  };
  const close = () => {
    release();
    setOpened(null);
    releasePdfPreviews(queryClient);
  };

  const current = opened?.files.find((f) => f.id === opened.currentId);
  const preview = opened && current && (
    <FilePreview
      isOpen
      onClose={close}
      openedFileId={current.id}
      onChangeFile={(file) => {
        if (file && file.id !== opened.currentId) {
          setOpened({ ...opened, currentId: file.id });
          releasePdfPreviews(queryClient, file.url_preview);
        }
      }}
      files={opened.files.map((f) => ({
        id: f.id,
        title: f.file.name,
        mimetype: f.file.type,
        size: f.file.size,
        url: f.url,
        url_preview: f.url,
      }))}
      sidebarContent={
        <PreviewDetails
          name={current.file.name}
          mimeType={current.file.type}
          size={current.file.size}
        />
      }
      pdfWorkerSrc={PDF_WORKER_SRC}
      pdfAssetsUrl={PDF_ASSETS_URL}
    />
  );

  return { open, preview };
}
