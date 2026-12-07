import { useCallback, useEffect, useRef, useState } from "react";

import { encodeImage, type EncodeFailure } from "@/lib/imageEncode";
import { loadOrCreateClientId } from "@/lib/bootstrap";
import { uploadSessionFiles } from "@/lib/terraagent-client";

/** Lifecycle stages of one attachment:
 *
 * - ``encoding``  — image posted to the Worker; chip shows a spinner
 * - ``uploading`` — file posted to the TerraAgent upload service
 * - ``ready``     — ``dataUrl`` / ``ref`` available, or a deferred file is staged
 * - ``error``     — validation / decode failure; chip shows inline error
 */
export type AttachmentStatus = "encoding" | "uploading" | "ready" | "error";
export type AttachmentKind = "image" | "file";

export interface AttachedImage {
  id: string;
  file: File;
  kind: AttachmentKind;
  /** Optimistic ``blob:`` preview URL; revoked on ``remove`` / ``clear`` /
   * unmount. */
  previewUrl: string;
  status: AttachmentStatus;
  /** Populated when ``status === "ready"``. */
  dataUrl?: string;
  /** Populated for TerraAgent multipart uploads when ``status === "ready"``. */
  ref?: string;
  uploadedName?: string;
  /** Size of the final encoded payload (base64 bytes decoded). */
  encodedBytes?: number;
  /** Whether the Worker re-encoded the image to hit the size budget. */
  normalized?: boolean;
  /** Human-readable validation / encoding error when ``status === "error"``. */
  error?: AttachmentError;
}

/** Machine-readable rejection reasons surfaced as inline chip errors.
 *
 * Callers localize these via the ``composer.imageRejected.*`` i18n table. */
export type AttachmentError =
  | "unsupported_type"   // server whitelist excludes this MIME
  | "too_many_images"    // per-message cap (4) reached before enqueue
  | "magic_mismatch"     // extension lies about the real content
  | "decode_failed"      // Worker couldn't decode / re-encode
  | "too_large"          // even after normalization we exceed the budget
  | "upload_failed"      // multipart upload failed
  | "io";                // file read failed at the browser layer

export const MAX_IMAGES_PER_MESSAGE = 4;
export const ATTACHMENT_ACCEPT_ATTR = [
  "image/png",
  "image/jpeg",
  "image/webp",
  "image/gif",
  ".tif",
  ".tiff",
  ".shp",
  ".gpkg",
  ".geojson",
  ".kml",
  ".kmz",
  ".zip",
  ".nc",
  ".hdf",
  ".h5",
  ".jp2",
  ".vrt",
  ".las",
  ".laz",
].join(",");

/** MIME whitelist — mirrors the server's and the ``<input accept>`` attr. */
const ACCEPTED_MIMES: ReadonlySet<string> = new Set([
  "image/png",
  "image/jpeg",
  "image/webp",
  "image/gif",
]);

const ACCEPTED_FILE_EXTENSIONS: ReadonlySet<string> = new Set([
  ".tif",
  ".tiff",
  ".shp",
  ".gpkg",
  ".geojson",
  ".kml",
  ".kmz",
  ".zip",
  ".nc",
  ".hdf",
  ".h5",
  ".jp2",
  ".vrt",
  ".las",
  ".laz",
]);

function uuid(): string {
  if (typeof crypto !== "undefined" && "randomUUID" in crypto) {
    return (crypto as Crypto).randomUUID();
  }
  return `img-${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

function mapEncodeFailure(reason: EncodeFailure["reason"]): AttachmentError {
  switch (reason) {
    case "invalid_mime":
    case "magic_mismatch":
      return "magic_mismatch";
    case "too_large_after_normalize":
      return "too_large";
    case "io":
      return "io";
    case "decode_failed":
    default:
      return "decode_failed";
  }
}

function fileExtension(file: File): string {
  const idx = file.name.lastIndexOf(".");
  return idx >= 0 ? file.name.slice(idx).toLowerCase() : "";
}

export interface UseAttachedImagesApi {
  images: AttachedImage[];
  /** Enqueue new files. Returns the list of rejected files so the caller can
   * surface inline errors. Files rejected client-side (wrong MIME, limit) are
   * *not* added to ``images`` — only recoverable encoding failures show up as
   * error chips. */
  enqueue: (files: Iterable<File>) => {
    rejected: Array<{ file: File; reason: AttachmentError }>;
  };
  remove: (id: string) => { nextFocusId: string | null };
  /** Revoke every staged blob URL and drop all attachments. Called after a
   * successful submit — the optimistic bubble holds onto an independent
   * ``data:`` URL so tearing down blob previews here is safe. */
  clear: () => void;
  /** ``true`` when at least one attachment is still preparing — Send should wait. */
  encoding: boolean;
  /** ``true`` when we've hit ``MAX_IMAGES_PER_MESSAGE``. */
  full: boolean;
}

/** Manage the lifecycle of images attached to the Composer.
 *
 * Responsibilities in one place:
 *   - validation (MIME whitelist, count cap)
 *   - blob URL creation + revocation
 *   - Worker orchestration
 *   - focus bookkeeping so keyboard delete doesn't strand the user
 */
export function useAttachedImages({ chatId }: { chatId?: string | null } = {}): UseAttachedImagesApi {
  const [images, setImages] = useState<AttachedImage[]>([]);
  // Ref mirror so ``enqueue`` can see the authoritative length when invoked
  // multiple times in a single tick (rapid file selection, drag of many
  // files, paste storms). ``state`` is stale for that second + call.
  const imagesRef = useRef<AttachedImage[]>([]);
  imagesRef.current = images;

  const setEntry = useCallback((id: string, patch: Partial<AttachedImage>) => {
    setImages((prev) => {
      const next = prev.map((img) => (img.id === id ? { ...img, ...patch } : img));
      imagesRef.current = next;
      return next;
    });
  }, []);

  const enqueue = useCallback(
    (files: Iterable<File>) => {
      const rejected: Array<{ file: File; reason: AttachmentError }> = [];
      const toAdd: AttachedImage[] = [];
      let slot = MAX_IMAGES_PER_MESSAGE
        - imagesRef.current.filter((entry) => entry.kind === "image").length;

      for (const file of files) {
        if (ACCEPTED_MIMES.has(file.type)) {
          if (slot <= 0) {
            rejected.push({ file, reason: "too_many_images" });
            continue;
          }
          slot -= 1;
          toAdd.push({
            id: uuid(),
            file,
            kind: "image",
            previewUrl: URL.createObjectURL(file),
            status: "encoding",
          });
          continue;
        }
        if (ACCEPTED_FILE_EXTENSIONS.has(fileExtension(file))) {
          toAdd.push({
            id: uuid(),
            file,
            kind: "file",
            previewUrl: "",
            status: chatId ? "uploading" : "ready",
          });
          continue;
        }
        rejected.push({ file, reason: "unsupported_type" });
      }

      if (toAdd.length > 0) {
        const next = [...imagesRef.current, ...toAdd];
        imagesRef.current = next;
        setImages(next);
        // Fire the Worker after the commit so chips render first (good INP).
        for (const entry of toAdd) {
          queueMicrotask(() => {
            if (entry.kind === "file") {
              if (!chatId) {
                return;
              }
              uploadSessionFiles(chatId!, [entry.file], loadOrCreateClientId()).then(
                ([result]) => {
                  if (result?.ref) {
                    setEntry(entry.id, {
                      status: "ready",
                      ref: result.ref,
                      uploadedName: result.name,
                    });
                  } else {
                    setEntry(entry.id, {
                      status: "error",
                      error: "upload_failed",
                    });
                  }
                },
                () => {
                  setEntry(entry.id, {
                    status: "error",
                    error: "upload_failed",
                  });
                },
              );
              return;
            }
            encodeImage(entry.file).then(
              (result) => {
                if (result.ok) {
                  setEntry(entry.id, {
                    status: "ready",
                    dataUrl: result.dataUrl,
                    encodedBytes: result.bytes,
                    normalized: result.normalized,
                  });
                } else {
                  setEntry(entry.id, {
                    status: "error",
                    error: mapEncodeFailure(result.reason),
                  });
                }
              },
              () => {
                setEntry(entry.id, {
                  status: "error",
                  error: "decode_failed",
                });
              },
            );
          });
        }
      }
      return { rejected };
    },
    [chatId, setEntry],
  );

  const remove = useCallback((id: string) => {
    let nextFocusId: string | null = null;
    setImages((prev) => {
      const idx = prev.findIndex((img) => img.id === id);
      if (idx === -1) return prev;
      const target = prev[idx];
      if (target.previewUrl) {
        try {
          URL.revokeObjectURL(target.previewUrl);
        } catch {
          // No-op: previewUrl revocation is best-effort.
        }
      }
      const next = [...prev.slice(0, idx), ...prev.slice(idx + 1)];
      imagesRef.current = next;
      // Prefer moving focus to the chip at the same index, else previous.
      const candidate = next[idx] ?? next[idx - 1];
      nextFocusId = candidate?.id ?? null;
      return next;
    });
    return { nextFocusId };
  }, []);

  const clear = useCallback(() => {
    setImages((prev) => {
      for (const img of prev) {
        if (img.previewUrl) {
          try {
            URL.revokeObjectURL(img.previewUrl);
          } catch {
            // revoke is best-effort
          }
        }
      }
      imagesRef.current = [];
      return [];
    });
  }, []);

  // Final safety net: revoke any outstanding blob URLs on unmount. Safe
  // under StrictMode double-invoke because revoked blob URLs are only
  // referenced from in-hook chip state, which is rebuilt on remount.
  useEffect(() => {
    return () => {
      for (const img of imagesRef.current) {
        if (img.previewUrl) {
          try {
            URL.revokeObjectURL(img.previewUrl);
          } catch {
            // best-effort cleanup on unmount
          }
        }
      }
    };
  }, []);

  const encoding = images.some((img) => img.status === "encoding" || img.status === "uploading");
  const full = images.filter((img) => img.kind === "image").length >= MAX_IMAGES_PER_MESSAGE;

  return { images, enqueue, remove, clear, encoding, full };
}
