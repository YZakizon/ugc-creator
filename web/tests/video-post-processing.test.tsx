import React from "react";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { Providers } from "../app/providers";
import { VideoPostProcessingDialog } from "../components/video-post-processing";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it("edits, copies, saves and generates a thumbnail from the scrubbed video frame", async () => {
  Object.defineProperty(HTMLDialogElement.prototype, "showModal", {
    configurable: true,
    value(this: HTMLDialogElement) { this.open = true; },
  });
  Object.defineProperty(HTMLDialogElement.prototype, "close", {
    configurable: true,
    value(this: HTMLDialogElement) { this.open = false; },
  });
  const copy = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText: copy } });
  const defaults = { title: "Default", description: "Description", tags: "#tag", thumbnail_prompt: "", thumbnail_title: null, thumbnail_template: "custom" as const, thumbnail_color: "preserve" as const, thumbnail_orientation: "auto" as const, selected_thumbnail_id: null };
  let stored = {
    ...defaults, saved: false, thumbnail_url: null as string | null,
    thumbnail_status: null as string | null, thumbnail_error: null,
    thumbnails: [] as Array<{ id: string; url: string; filename?: string }>,
    selected_thumbnail_id: null as string | null,
  };
  const requests: Array<{ method: string; body: Record<string, unknown> }> = [];
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    if (String(input).endsWith("/generate-text")) {
      return new Response(JSON.stringify({ title: "Generated title", description: "Generated description", hashtags: ["#generated"] }));
    }
    if (String(input).endsWith("/thumbnail/upload")) {
      const uploaded = { id: "uploaded", url: "/api/v1/assets/video-1/thumbnail?v=uploaded", filename: "cover.png" };
      stored.thumbnails = [...stored.thumbnails, uploaded];
      return new Response(JSON.stringify({ ...stored, selected_thumbnail_id: uploaded.id }));
    }
    if (init?.method === "DELETE") {
      const thumbnailId = new URL(String(input), "http://localhost").searchParams.get("v");
      stored.thumbnails = thumbnailId ? stored.thumbnails.filter(({ id }) => id !== thumbnailId) : [];
      return new Response(JSON.stringify(stored));
    }
    if (init?.body) {
      const body = JSON.parse(String(init.body));
      requests.push({ method: init.method ?? "", body });
      stored = { ...stored, ...body, saved: true };
      if (init.method === "POST") {
        const id = `frame-${stored.thumbnails.length + 1}`;
        const url = `/api/v1/assets/video-1/thumbnail?v=${id}`;
        stored.thumbnail_url = url;
        stored.thumbnails = [...stored.thumbnails, { id, url }];
        stored.thumbnail_status = "completed";
      }
    }
    return new Response(JSON.stringify(stored));
  });
  function renderEditor() { return render(<Providers><VideoPostProcessingDialog
    asset={{
      id: "video-1", job_id: "job", kind: "video", filename: "video.mp4",
      content_type: "video/mp4", size_bytes: 1, generation_metadata: null,
      download_url: "/api/v1/assets/video-1/download", created_at: "",
    }}
    defaults={defaults} onClose={() => {}}
  /></Providers>); }
  const editor = renderEditor();

  const dialog = screen.getByRole("dialog", { name: "Post-processing" });
  vi.spyOn(dialog, "getBoundingClientRect").mockReturnValue(DOMRect.fromRect({ width: 600, height: 500 }));
  const resize = screen.getByRole("button", { name: "Resize post-processing view" });
  fireEvent.keyDown(resize, { key: "ArrowRight" });
  expect(dialog).toHaveStyle({ width: "624px", height: "500px" });
  const capture = vi.fn();
  Object.defineProperty(resize, "setPointerCapture", { value: capture });
  const start = new MouseEvent("pointerdown", { bubbles: true, clientX: 600, clientY: 500, button: 0 });
  Object.defineProperty(start, "pointerId", { value: 1 });
  fireEvent(resize, start);
  fireEvent(resize, new MouseEvent("pointermove", { bubbles: true, clientX: 630, clientY: 520 }));
  expect(capture).toHaveBeenCalledWith(1);
  expect(dialog).toHaveStyle({ width: "660px", height: "540px" });
  fireEvent.change(await screen.findByLabelText("Video title"), { target: { value: "New title" } });
  fireEvent.click(screen.getByRole("button", { name: "Copy title" }));
  fireEvent.click(screen.getByRole("button", { name: "Copy description" }));
  expect(copy.mock.calls).toEqual([["New title"], ["Description\n\n#tag"]]);
  await screen.findByText("Description copied.");
  copy.mockRejectedValueOnce(new Error("Clipboard API unavailable"));
  const fallbackCopy = vi.fn(() => {
    const field = screen.getByLabelText<HTMLTextAreaElement>("Description");
    expect(document.activeElement).toBe(field);
    expect(field.value.slice(field.selectionStart, field.selectionEnd)).toBe("Description\n\n#tag");
    return true;
  });
  Object.defineProperty(document, "execCommand", { configurable: true, value: fallbackCopy });
  fireEvent.click(screen.getByRole("button", { name: "Copy description" }));
  await waitFor(() => expect(fallbackCopy).toHaveBeenCalledWith("copy"));
  Reflect.deleteProperty(document, "execCommand");
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(requests[0]).toMatchObject({ method: "PUT", body: { title: "New title" } }));
  await screen.findByText("Saved.");

  const video = screen.getByLabelText<HTMLVideoElement>("Video frame for thumbnail");
  video.currentTime = 1.25;
  fireEvent.loadedData(video);
  fireEvent.click(screen.getByRole("button", { name: "Use current frame" }));
  await waitFor(() => expect(requests[1]).toMatchObject({ method: "POST", body: { timestamp: 1.25, use_frame: true } }));
  expect(await screen.findByRole("link", { name: "Download thumbnail 1" })).toHaveAttribute("download", "video-thumbnail-1.png");

  expect(screen.getByLabelText("Thumbnail title")).toHaveValue("New title");
  fireEvent.click(screen.getByRole("button", { name: "Generate posting text" }));
  await waitFor(() => expect(screen.getByLabelText("Video title")).toHaveValue("Generated title"));
  expect(screen.getByLabelText("Description")).toHaveValue("Generated description\n\n#generated");
  expect(screen.queryByLabelText("Tags")).not.toBeInTheDocument();
  expect(screen.getByLabelText("Thumbnail title")).toHaveValue("Generated title");
  fireEvent.change(screen.getByLabelText("Thumbnail title"), { target: { value: "Custom cover title" } });
  expect(screen.getByLabelText("Video title")).toHaveValue("Generated title");
  const cinematic = screen.getByRole("button", { name: "Preview Cinematic template" });
  expect(screen.getByRole("button", { name: "Select Cinematic template" }).querySelector("img")).toHaveAttribute("src", "/thumbnail-templates/cinematic.webp");
  fireEvent.click(cinematic);
  expect(screen.getByRole("dialog", { name: "Cinematic template" })).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Use template" }));
  expect(screen.queryByRole("dialog", { name: "Cinematic template" })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Select Cinematic template" })).toHaveAttribute("aria-pressed", "true");
  fireEvent.click(screen.getByRole("button", { name: "Select Bold headline template" }));
  expect(screen.queryByRole("dialog", { name: "Bold headline template" })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Select Bold headline template" })).toHaveAttribute("aria-pressed", "true");
  for (const name of ["Minimal", "Split Screen", "Lifestyle", "Pop-out Banner", "Amanda · Angled Banner", "Amanda · Framed Panel"]) {
    expect(screen.getByRole("button", { name: `Preview ${name} template` })).toBeInTheDocument();
  }
  fireEvent.click(screen.getByRole("button", { name: "Preview Amanda · Angled Banner template" }));
  expect(screen.getByRole("dialog", { name: "Amanda · Angled Banner template" })).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Use template" }));
  const reference = screen.getByRole("button", { name: "Use thumbnail 1 as reference" });
  fireEvent.click(reference);
  expect(reference).toHaveAttribute("aria-pressed", "true");
  expect(screen.getByLabelText("Screen ratio")).toHaveValue("auto");
  for (const ratio of ["16:9", "9:16", "3:4", "1:1"]) {
    expect(screen.getByRole("option", { name: new RegExp(ratio) })).toBeInTheDocument();
  }
  fireEvent.change(screen.getByLabelText("Screen ratio"), { target: { value: "3:4" } });
  expect(screen.getByLabelText("Color preset")).toHaveValue("preserve");
  fireEvent.change(screen.getByLabelText("Color preset"), { target: { value: "studio" } });
  fireEvent.change(screen.getByLabelText("Thumbnail prompt"), { target: { value: "Brighten the background" } });
  fireEvent.click(screen.getByRole("button", { name: "Generate thumbnail" }));
  await waitFor(() => expect(requests[2]).toMatchObject({ method: "POST", body: { thumbnail_prompt: "Brighten the background", thumbnail_title: "Custom cover title", thumbnail_template: "amanda_banner", thumbnail_color: "studio", thumbnail_orientation: "3:4", selected_thumbnail_id: "frame-1", use_frame: false } }));
  const first = await screen.findByRole("link", { name: "Download thumbnail 1" });
  const second = await screen.findByRole("link", { name: "Download thumbnail 2" });
  expect(first).toHaveAttribute("href", "/api/v1/assets/video-1/thumbnail?v=frame-1&download=true");
  expect(second).toHaveAttribute("href", "/api/v1/assets/video-1/thumbnail?v=frame-2&download=true");
  expect(first.compareDocumentPosition(second) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Preview thumbnail 1" }));
  expect(screen.getByRole("dialog", { name: "Thumbnail preview" })).toBeVisible();
  const preview = screen.getByRole("dialog", { name: "Thumbnail preview" });
  vi.spyOn(preview, "getBoundingClientRect").mockReturnValue(DOMRect.fromRect({ x: 100, y: 100, width: 400, height: 400 }));
  fireEvent.click(preview, { clientX: 110, clientY: 110 });
  expect(preview).toBeVisible();
  fireEvent.click(preview, { clientX: 70, clientY: 110 });
  expect(screen.queryByRole("dialog", { name: "Thumbnail preview" })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Delete thumbnail 1" }));
  await waitFor(() => expect(screen.queryByRole("link", { name: "Download thumbnail 2" })).not.toBeInTheDocument());
  expect(screen.getByRole("link", { name: "Download thumbnail 1" })).toHaveAttribute("href", "/api/v1/assets/video-1/thumbnail?v=frame-2&download=true");
  fireEvent.click(screen.getByRole("button", { name: "Delete all thumbnails" }));
  fireEvent.click(screen.getByRole("button", { name: /^Delete all$/ }));
  await waitFor(() => expect(screen.queryByRole("region", { name: "Thumbnail carousel" })).not.toBeInTheDocument());
  fireEvent.change(screen.getByLabelText("Upload thumbnail image"), { target: { files: [new File(["image"], "cover.png", { type: "image/png" })] } });
  expect(await screen.findByRole("button", { name: "Use thumbnail 1 as reference" })).toHaveAttribute("aria-pressed", "true");
  expect(screen.getByText("cover.png")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Generate thumbnail" }));
  expect(await screen.findByRole("button", { name: "Preview thumbnail 2" })).toBeVisible();
  expect(screen.getByText("cover.png")).toBeVisible();
  editor.unmount();
  stored.saved = false;
  stored.selected_thumbnail_id = "uploaded";
  renderEditor();
  expect(await screen.findByText("cover.png")).toBeVisible();
  expect(screen.getByLabelText("Video title")).toHaveValue("Default");
});
