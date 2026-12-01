"use client";

import Image from "next/image";
import React, { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  deleteVideoThumbnails,
  generateVideoPostingText,
  generateVideoThumbnail,
  getVideoPostProcessing,
  saveVideoPostProcessing,
  uploadVideoThumbnail,
  type MediaAsset,
  type VideoPostProcessing,
  type VideoPostProcessingEdit,
} from "@/lib/api";

function thumbnailBusy(data?: VideoPostProcessing) {
  return data?.thumbnail_status === "queued" || data?.thumbnail_status === "generating";
}

type Props = {
  asset: MediaAsset;
  defaults: VideoPostProcessingEdit;
  onClose: () => void;
};

export function VideoPostProcessingDialog({ asset, defaults, onClose }: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const resizeOrigin = useRef<{ x: number; y: number; width: number; height: number } | null>(null);
  const [size, setSize] = useState<{ width: number; height: number }>();

  function resize(width: number, height: number) {
    const maxWidth = Math.max(0, window.innerWidth - 32);
    const maxHeight = Math.max(0, window.innerHeight - 32);
    setSize({
      width: Math.min(maxWidth, Math.max(400, width)),
      height: Math.min(maxHeight, Math.max(300, height)),
    });
  }

  const query = useQuery({
    queryKey: ["video-post-processing", asset.id],
    queryFn: () => getVideoPostProcessing(asset.id),
    refetchInterval: (query) => thumbnailBusy(query.state.data) ? 1500 : false,
  });

  useEffect(() => {
    const element = dialog.current;
    if (element && !element.open) element.showModal();
  }, []);

  return (
    <dialog ref={dialog} className="render-params-dialog video-post-processing-dialog" style={size} aria-labelledby="video-post-processing-title" onClose={onClose}>
      <div className="video-post-processing-scroll">
        <div className="render-params-heading">
          <h2 id="video-post-processing-title">Post-processing</h2>
          <button type="button" className="toast-close" aria-label="Close post-processing" onClick={() => dialog.current?.close()}>×</button>
        </div>
        {query.data ? <PostProcessingEditor asset={asset} initial={query.data} defaults={defaults} /> :
          query.isError ? <p role="alert">{query.error.message}</p> : <p role="status">Loading post-processing…</p>}
      </div>
      <button
        type="button"
        className="video-post-processing-resize"
        aria-label="Resize post-processing view"
        title="Drag to resize or use arrow keys"
        onPointerDown={(event) => {
          if (event.button !== 0 || !dialog.current) return;
          const { width, height } = dialog.current.getBoundingClientRect();
          resizeOrigin.current = { x: event.clientX, y: event.clientY, width, height };
          event.currentTarget.setPointerCapture(event.pointerId);
        }}
        onPointerMove={(event) => {
          const origin = resizeOrigin.current;
          if (!origin) return;
          // Both edges move because the modal remains centered.
          resize(origin.width + 2 * (event.clientX - origin.x), origin.height + 2 * (event.clientY - origin.y));
        }}
        onLostPointerCapture={() => { resizeOrigin.current = null; }}
        onKeyDown={(event) => {
          const bounds = dialog.current?.getBoundingClientRect();
          if (!bounds || !["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(event.key)) return;
          event.preventDefault();
          const width = bounds.width + (event.key === "ArrowRight" ? 24 : event.key === "ArrowLeft" ? -24 : 0);
          const height = bounds.height + (event.key === "ArrowDown" ? 24 : event.key === "ArrowUp" ? -24 : 0);
          resize(width, height);
        }}
      >
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 19 19 5M11 19l8-8m-2 8 2-2" /></svg>
      </button>
    </dialog>
  );
}

function PostProcessingEditor({ asset, initial, defaults }: Omit<Props, "onClose"> & { initial: VideoPostProcessing }) {
  const queryClient = useQueryClient();
  const queryKey = ["video-post-processing", asset.id];
  const current = initial;
  const [fields, setFields] = useState<VideoPostProcessingEdit>(() => ({
    ...defaults,
    ...(initial.saved ? {
      title: initial.title,
      description: combinedDescription(initial.description, initial.tags),
      tags: "",
      thumbnail_prompt: initial.thumbnail_prompt,
      thumbnail_title: initial.thumbnail_title,
      thumbnail_template: initial.thumbnail_template ?? "custom",
      thumbnail_color: initial.thumbnail_color ?? "preserve",
      thumbnail_orientation: initial.thumbnail_orientation ?? "auto",
    } : { description: combinedDescription(defaults.description, defaults.tags), tags: "" }),
    selected_thumbnail_id: initial.selected_thumbnail_id ?? null,
  }));
  const [feedback, setFeedback] = useState("");
  const video = useRef<HTMLVideoElement>(null);
  const titleInput = useRef<HTMLInputElement>(null);
  const descriptionInput = useRef<HTMLTextAreaElement>(null);
  const [frameReady, setFrameReady] = useState(false);
  const [videoDimensions, setVideoDimensions] = useState("");
  const save = useMutation({
    mutationFn: () => saveVideoPostProcessing(asset.id, fields),
    onSuccess: (result) => {
      queryClient.setQueryData(queryKey, result);
      setFeedback("Saved.");
    },
  });
  const generate = useMutation({
    mutationFn: (useFrame: boolean) => generateVideoThumbnail(asset.id, fields, video.current?.currentTime ?? 0, useFrame),
    onSuccess: (result) => queryClient.setQueryData(queryKey, result),
    onSettled: () => queryClient.invalidateQueries({ queryKey }),
  });
  const generateText = useMutation({
    mutationFn: () => generateVideoPostingText(asset.id),
    onSuccess: ({ title, description, hashtags }) => {
      setFields((previous) => ({ ...previous, title, description: combinedDescription(description, hashtags.join(" ")), tags: "" }));
    },
  });
  const remove = useMutation({
    mutationFn: (thumbnailId: string | undefined) => deleteVideoThumbnails(asset.id, thumbnailId),
    onSuccess: (result) => {
      queryClient.setQueryData(queryKey, result);
      setFields((previous) => result.thumbnails.some(({ id }) => id === previous.selected_thumbnail_id)
        ? previous
        : { ...previous, selected_thumbnail_id: null });
    },
    onSettled: () => queryClient.invalidateQueries({ queryKey }),
  });
  const upload = useMutation({
    mutationFn: (file: File) => uploadVideoThumbnail(asset.id, file, fields.thumbnail_orientation),
    onSuccess: (result) => {
      queryClient.setQueryData(queryKey, result);
      setFields((previous) => ({ ...previous, selected_thumbnail_id: result.selected_thumbnail_id }));
    },
    onSettled: () => queryClient.invalidateQueries({ queryKey }),
  });
  const busy = thumbnailBusy(current) || generate.isPending;
  const error = upload.error ?? remove.error ?? generateText.error ?? generate.error ?? save.error;
  const thumbnailTitle = fields.thumbnail_title ?? fields.title;
  const thumbnails = current.thumbnails ?? [];
  const selectedReference = thumbnails.find(({ id }) => id === fields.selected_thumbnail_id);

  function edit<Key extends keyof VideoPostProcessingEdit>(key: Key, value: VideoPostProcessingEdit[Key]) {
    setFields((previous) => ({ ...previous, [key]: value }));
    setFeedback("");
  }

  async function copyField(field: HTMLInputElement | HTMLTextAreaElement | null, label: string) {
    if (!field) return;
    if (navigator.clipboard?.writeText) {
      try {
        await navigator.clipboard.writeText(field.value);
        setFeedback(`${label} copied.`);
        return;
      } catch {
        // Some browser sessions deny Clipboard API access.
      }
    }

    field.focus();
    field.select();
    try {
      if (document.execCommand?.("copy")) {
        setFeedback(`${label} copied.`);
        return;
      }
    } catch {
      // The selection is still available for a manual copy.
    }
    setFeedback(`${label} selected. Use your browser’s Copy command.`);
  }

  return <div className="video-post-processing-editor">
    <div className="video-post-processing-columns">
      <section className="video-post-processing-section" aria-label="Posting text">
        <div className="video-post-processing-copy-field">
          <label className="field-label">Video title<input ref={titleInput} maxLength={200} value={fields.title} disabled={generateText.isPending} onChange={(event) => edit("title", event.target.value)} /></label>
          <CopyFieldButton label="Copy title" disabled={!fields.title.trim()} onClick={() => void copyField(titleInput.current, "Title")} />
        </div>
        <div className="video-post-processing-copy-field">
          <label className="field-label">Description<textarea ref={descriptionInput} rows={7} maxLength={12002} value={fields.description} disabled={generateText.isPending} onChange={(event) => edit("description", event.target.value)} /></label>
          <CopyFieldButton label="Copy description" disabled={!fields.description.trim()} onClick={() => void copyField(descriptionInput.current, "Description")} />
        </div>
        <div className="video-post-processing-actions">
          <button type="button" className="button button-secondary" disabled={generateText.isPending || save.isPending || generate.isPending} onClick={() => { setFeedback(""); generateText.mutate(); }}>{generateText.isPending ? "Generating posting text…" : "Generate posting text"}</button>
          <button type="button" className="button button-primary" disabled={save.isPending || generate.isPending || generateText.isPending || remove.isPending || upload.isPending} onClick={() => { setFeedback(""); save.mutate(); }}>Save</button>
        </div>
        <video ref={video} controls preload="metadata" src={`${asset.download_url}?inline=true`} onLoadedData={() => setFrameReady(true)} onLoadedMetadata={(event) => {
          setFrameReady(true);
          const { videoWidth, videoHeight } = event.currentTarget;
          if (videoWidth && videoHeight) setVideoDimensions(`${videoWidth} × ${videoHeight}`);
        }} aria-label="Video frame for thumbnail" />
        <button type="button" className="button button-secondary" disabled={!frameReady || busy || save.isPending || remove.isPending || upload.isPending} onClick={() => { setFeedback(""); generate.mutate(true); }}>Use current frame</button>
      </section>
      <section className="video-post-processing-section" aria-label="Thumbnail">
        <label className="field-label">Thumbnail title<input maxLength={200} value={thumbnailTitle} onChange={(event) => setFields((previous) => ({ ...previous, thumbnail_title: event.target.value || null }))} /></label>
        <ThumbnailTemplates value={fields.thumbnail_template} onChange={(value) => edit("thumbnail_template", value)} />
        <label className="field-label">Upload thumbnail image
          <input type="file" accept="image/png,image/jpeg,image/webp" disabled={busy || upload.isPending || remove.isPending || save.isPending} onChange={(event) => {
            const file = event.target.files?.[0];
            if (file) upload.mutate(file);
            event.target.value = "";
          }} />
        </label>
        {selectedReference && <div className="video-thumbnail-reference-summary" aria-label="Selected thumbnail reference">
          <Image src={selectedReference.url} alt="Selected thumbnail reference" width={56} height={56} unoptimized />
          <span>{selectedReference.filename ?? "Selected thumbnail reference"}</span>
        </div>}
        {upload.isPending && <p role="status">Uploading image…</p>}
        <label className="field-label">Screen ratio
          <select value={fields.thumbnail_orientation} onChange={(event) => edit("thumbnail_orientation", event.target.value as VideoPostProcessingEdit["thumbnail_orientation"])}>
            <option value="auto">Match video{videoDimensions ? ` (${videoDimensions})` : ""}</option>
            <option value="16:9">16:9 · Wide</option>
            <option value="9:16">9:16 · Vertical</option>
            <option value="3:4">3:4 · Portrait</option>
            <option value="1:1">1:1 · Square</option>
            {fields.thumbnail_orientation === "landscape" && <option value="landscape">Wide (video ratio)</option>}
            {fields.thumbnail_orientation === "portrait" && <option value="portrait">Vertical (video ratio)</option>}
          </select>
        </label>
        <label className="field-label">Color preset
          <select value={fields.thumbnail_color} onChange={(event) => edit("thumbnail_color", event.target.value as VideoPostProcessingEdit["thumbnail_color"])}>
            <option value="preserve">Preserve reference colors</option>
            <option value="bright">Bright / White</option>
            <option value="warm">Warm</option>
            <option value="studio">Studio</option>
          </select>
        </label>
        <label className="field-label">Thumbnail prompt<textarea rows={3} maxLength={4000} value={fields.thumbnail_prompt} onChange={(event) => edit("thumbnail_prompt", event.target.value)} /></label>
        <small className="field-hint">Generate uses OpenAI to create a thumbnail with this title.</small>
        <button type="button" className="button button-primary" disabled={busy || save.isPending || generateText.isPending || remove.isPending || upload.isPending || !thumbnailTitle.trim()} onClick={() => { setFeedback(""); generate.mutate(false); }}>Generate thumbnail</button>
        {busy && <p role="status">{current.thumbnail_status === "generating" ? "Generating thumbnail…" : "Thumbnail queued…"}</p>}
        {thumbnails.length > 0 && <ThumbnailCarousel
          thumbnails={thumbnails}
          filename={asset.filename}
          selectedId={fields.selected_thumbnail_id}
          disabled={busy || save.isPending || remove.isPending || upload.isPending}
          onSelect={(id) => edit("selected_thumbnail_id", id === fields.selected_thumbnail_id ? null : id)}
          onDelete={(id) => remove.mutate(id)}
        />}
      </section>
    </div>
    {(error || current.thumbnail_error) && <p role="alert">{error?.message ?? current.thumbnail_error}</p>}
    {feedback && <p role="status">{feedback}</p>}
  </div>;
}


function combinedDescription(description: string, tags: string): string {
  const cleanDescription = description.trim();
  const cleanTags = tags.trim();
  return cleanTags && !cleanDescription.endsWith(cleanTags)
    ? [cleanDescription, cleanTags].filter(Boolean).join("\n\n")
    : cleanDescription;
}

const THUMBNAIL_TEMPLATES = [
  { id: "bold", label: "Bold headline", image: "/thumbnail-templates/bold.webp" },
  { id: "editorial", label: "Clean editorial", image: "/thumbnail-templates/editorial.webp" },
  { id: "cinematic", label: "Cinematic", image: "/thumbnail-templates/cinematic.webp" },
  { id: "minimal", label: "Minimal", image: "/thumbnail-templates/minimal.webp" },
  { id: "split", label: "Split Screen", image: "/thumbnail-templates/split.webp" },
  { id: "lifestyle", label: "Lifestyle", image: "/thumbnail-templates/lifestyle.webp" },
  { id: "banner", label: "Pop-out Banner", image: "/thumbnail-templates/banner.webp" },
  { id: "amanda_banner", label: "Amanda · Angled Banner", image: "/thumbnail-templates/amanda-banner.webp" },
  { id: "amanda_panel", label: "Amanda · Framed Panel", image: "/thumbnail-templates/amanda-panel.webp" },
] as const;

function ThumbnailTemplates({ value, onChange }: {
  value: VideoPostProcessingEdit["thumbnail_template"];
  onChange: (value: VideoPostProcessingEdit["thumbnail_template"]) => void;
}) {
  const [preview, setPreview] = useState<(typeof THUMBNAIL_TEMPLATES)[number] | null>(null);

  return <fieldset className="video-thumbnail-templates">
    <legend>Thumbnail template</legend>
    <div>
      <button type="button" className="video-thumbnail-template video-thumbnail-template-custom" aria-pressed={value === "custom"} onClick={() => onChange("custom")}>Custom</button>
      {THUMBNAIL_TEMPLATES.map((template) => (
        <div className="video-thumbnail-template" key={template.id} data-selected={value === template.id}>
          <button type="button" className="video-thumbnail-template-select" aria-label={`Select ${template.label} template`} aria-pressed={value === template.id} onClick={() => onChange(template.id)}>
            <Image className="video-thumbnail-template-preview" src={template.image} alt="" width={160} height={284} unoptimized />
            <span>{template.label}</span>
          </button>
          <button type="button" className="job-media-icon video-thumbnail-template-open" aria-label={`Preview ${template.label} template`} title="Preview template" onClick={() => setPreview(template)}>
            <svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="10.5" cy="10.5" r="5.5" /><path d="m15 15 4 4M8 10.5h5m-2.5-2.5v5" /></svg>
          </button>
        </div>
      ))}
    </div>
    {preview && <ThumbnailPreview
      image={preview.image}
      label={`${preview.label} template`}
      onClose={() => setPreview(null)}
      onApply={() => onChange(preview.id)}
    />}
  </fieldset>;
}

function CopyFieldButton({ label, disabled, onClick }: { label: string; disabled: boolean; onClick: () => void }) {
  return <button type="button" className="job-media-icon video-post-processing-copy" aria-label={label} title={label} disabled={disabled} onClick={onClick}>
    <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="8" y="8" width="12" height="12" rx="2" /><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2" /></svg>
  </button>;
}


function ThumbnailCarousel({
  thumbnails, filename, selectedId, disabled, onSelect, onDelete,
}: {
  thumbnails: VideoPostProcessing["thumbnails"];
  filename: string;
  selectedId: string | null;
  disabled: boolean;
  onSelect: (id: string) => void;
  onDelete: (id?: string) => void;
}) {
  const track = useRef<HTMLDivElement>(null);
  const previousCount = useRef(0);
  const [confirmDeleteAll, setConfirmDeleteAll] = useState(false);
  const [previewId, setPreviewId] = useState<string | null>(null);
  const preview = thumbnails.find(({ id }) => id === previewId);
  useEffect(() => {
    if (track.current && thumbnails.length > previousCount.current) {
      track.current.scrollLeft = track.current.scrollWidth;
    }
    previousCount.current = thumbnails.length;
  }, [thumbnails.length]);

  function scroll(direction: number) {
    const element = track.current;
    if (!element) return;
    const card = element.firstElementChild;
    element.scrollBy({ left: direction * ((card?.clientWidth ?? element.clientWidth) + 6), behavior: "smooth" });
  }

  return <section className="video-thumbnail-carousel" aria-label="Thumbnail carousel">
    <div className="video-thumbnail-carousel-nav">
      {confirmDeleteAll ? <>
        <span>Delete all thumbnails?</span>
        <button type="button" className="button button-danger button-small" disabled={disabled} onClick={() => { setConfirmDeleteAll(false); onDelete(); }}>Delete all</button>
        <button type="button" className="button button-secondary button-small" onClick={() => setConfirmDeleteAll(false)}>Cancel</button>
      </> : <button type="button" className="job-media-icon danger" aria-label="Delete all thumbnails" title="Delete all thumbnails" disabled={disabled} onClick={() => setConfirmDeleteAll(true)}>
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 7h13M7 7V4h5v3M5 7l1 12h8l1-12M9 10v6m3-6v6m7-7v10m-2-8h4m-4 3h4" /></svg>
      </button>}
      {thumbnails.length > 1 && <>
        <button type="button" className="job-media-icon" aria-label="Previous thumbnail" onClick={() => scroll(-1)}>‹</button>
        <button type="button" className="job-media-icon" aria-label="Next thumbnail" onClick={() => scroll(1)}>›</button>
      </>}
    </div>
    <div className="video-thumbnail-track" ref={track} tabIndex={0} aria-label="Generated thumbnails">
      {thumbnails.map(({ id, url }, index) => (
        <div className="video-thumbnail-card" key={id}>
          <button type="button" className="video-thumbnail-select" aria-label={`Preview thumbnail ${index + 1}`} data-selected={selectedId === id} onClick={() => setPreviewId(id)}>
            <Image className="video-post-processing-thumbnail" src={url} alt={`Generated thumbnail ${index + 1}`} width={140} height={96} unoptimized />
          </button>
          <div className="video-thumbnail-actions">
            <button type="button" className="job-media-icon video-thumbnail-reference" aria-label={`Use thumbnail ${index + 1} as reference`} title="Use as reference" aria-pressed={selectedId === id} disabled={disabled} onClick={() => onSelect(id)}>
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="m5 12 5 5 9-10" /></svg>
            </button>
            <a className="job-media-icon" href={`${url}&download=true`} aria-label={`Download thumbnail ${index + 1}`} title="Download thumbnail" download={`${filename.replace(/\.[^.]+$/, "")}-thumbnail-${index + 1}.png`}>
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v12m0 0 5-5m-5 5-5-5M5 21h14" /></svg>
            </a>
            <button type="button" className="job-media-icon danger" disabled={disabled} aria-label={`Delete thumbnail ${index + 1}`} title="Delete thumbnail" onClick={() => onDelete(id)}>
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M10 11v6m4-6v6M9 7l1-2h4l1 2m-9 0 1 14h8l1-14" /></svg>
            </button>
          </div>
        </div>
      ))}
    </div>
    {preview && <ThumbnailPreview image={preview.url} onClose={() => setPreviewId(null)} />}
  </section>;
}


function ThumbnailPreview({ image, label = "Thumbnail preview", onClose, onApply }: {
  image: string;
  label?: string;
  onClose: () => void;
  onApply?: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    if (dialog.current && !dialog.current.open) dialog.current.showModal();
  }, []);

  function close() {
    dialog.current?.close();
    onClose();
  }

  return <dialog
    ref={dialog}
    className="render-params-dialog video-thumbnail-preview-dialog"
    aria-label={label}
    onClose={onClose}
    onClick={(event) => {
      if (event.target !== event.currentTarget) return;
      const { left, top, right, bottom } = event.currentTarget.getBoundingClientRect();
      if (event.clientX < left || event.clientX > right || event.clientY < top || event.clientY > bottom) {
        close();
      }
    }}
  >
    <div className="video-thumbnail-preview-actions">
      {onApply && <button type="button" className="button button-primary button-small" onClick={() => { onApply(); close(); }}>Use template</button>}
      <button type="button" className="toast-close" aria-label={`Close ${label.toLowerCase()}`} onClick={close}>×</button>
    </div>
    <Image src={image} alt={label} width={960} height={960} unoptimized />
  </dialog>;
}
