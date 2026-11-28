import type { Job, RenderedWorkflowControl, WorkflowTemplate } from "@/lib/api";
import { minimaxImageSize, optionalImageReferences } from "@/lib/workflow-controls";

type Scalar = string | number | boolean;
type Field = RenderedWorkflowControl & { classType: string; title: string };

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function storedMediaName(workflow: WorkflowTemplate, key: "source_image" | "audio"): string | undefined {
  const media = workflow.metadata_json.default_workflow_media;
  if (!isRecord(media) || typeof media[key] !== "string") return undefined;
  return (media[key] as string).split("/").at(-1);
}

function assetDisplayName(asset: Job["audio_asset"] | undefined): string | undefined {
  return asset?.generation_metadata?.original_filename ?? asset?.filename;
}

function numericOverride(job: Job, key: string): number | undefined {
  const value = job.render_overrides?.[key];
  return typeof value === "number" && Number.isFinite(value) ? value : undefined;
}

function stringOverride(job: Job, key: string): string | undefined {
  const value = job.render_overrides?.[key];
  return typeof value === "string" && value.trim() ? value : undefined;
}

function expand(value: Scalar, values: Record<string, string | number | undefined>): Scalar {
  if (typeof value !== "string") return value;
  return value.replace(/\{\{([A-Z0-9_]+)\}\}/g, (token, key: string) => {
    const replacement = values[key];
    return replacement === undefined ? token : String(replacement);
  });
}

function fields(workflow: WorkflowTemplate, job?: Job): Field[] {
  const values = job ? {
    SCRIPT: job.speech_script ?? job.topic,
    TOPIC: job.topic,
    HOOK: job.hook ?? "",
    VIDEO_PROMPT: stringOverride(job, "video_prompt") ?? job.speech_script ?? job.topic,
    DURATION: numericOverride(job, "duration") ?? job.target_duration_seconds,
    AUDIO: assetDisplayName(job.audio_asset) ?? storedMediaName(workflow, "audio"),
    SOURCE_IMAGE: assetDisplayName(job.source_image_asset) ?? storedMediaName(workflow, "source_image"),
  } : {};
  return Object.entries(workflow.workflow_json).flatMap(([nodeId, rawNode]) => {
    if (!isRecord(rawNode) || typeof rawNode.class_type !== "string" || !isRecord(rawNode.inputs)) return [];
    const title = isRecord(rawNode._meta) && typeof rawNode._meta.title === "string" ? rawNode._meta.title : "";
    return Object.entries(rawNode.inputs).flatMap(([inputName, rawValue]) => {
      if (typeof rawValue !== "string" && typeof rawValue !== "number" && typeof rawValue !== "boolean") return [];
      return [{
        label: "",
        node_id: nodeId,
        input_name: inputName,
        value: expand(rawValue, values),
        classType: rawNode.class_type as string,
        title,
      }];
    });
  });
}

function videoDimensionFields(workflow: WorkflowTemplate, items: Field[]) {
  const candidates = items.filter((field) => typeof field.value === "number" && Number.isInteger(field.value) && field.value > 0);
  const latents = Object.entries(workflow.workflow_json).flatMap(([id, node]) => (
    isRecord(node) && node.class_type === "EmptyLTXVLatentVideo" && isRecord(node.inputs)
      ? [{ id, inputs: node.inputs }]
      : []
  ));

  function outputNode(value: unknown, output: number) {
    if (!Array.isArray(value) || value.length !== 2 || value[1] !== output || typeof value[0] !== "string") return undefined;
    const node = workflow.workflow_json[value[0]];
    return isRecord(node) ? { id: value[0], node } : undefined;
  }

  function inferredDimension(name: "width" | "height") {
    if (latents.length !== 1) return undefined;
    const [{ id, inputs }] = latents;
    const value = inputs[name];
    if (!Array.isArray(value)) {
      const field = candidates.find((field) => field.node_id === id && field.input_name === name);
      return field && { field, multiple: 32 };
    }

    const mathNode = outputNode(value, 1)?.node;
    const mathInputs = mathNode?.class_type === "ComfyMathExpression" && isRecord(mathNode.inputs) ? mathNode.inputs : undefined;
    if (mathInputs && mathInputs.expression !== "a/2") return undefined;
    const source = outputNode(mathInputs ? mathInputs["values.a"] : value, 0);
    if (source?.node.class_type !== "PrimitiveInt") return undefined;
    const field = candidates.find((field) => field.node_id === source.id && field.input_name === "value");
    return field && { field, multiple: mathInputs ? 64 : 32 };
  }

  function dimension(name: "width" | "height") {
    const inferred = inferredDimension(name);
    const binding = workflow.bindings.find((item) => item.semantic_key === name);
    if (!binding) return inferred;
    const field = candidates.find((field) => field.node_id === binding.node_id && field.input_name === binding.input_name);
    return field && { field, multiple: inferred && inferred.field === field ? inferred.multiple : 32 };
  }

  const width = dimension("width");
  const height = dimension("height");
  return width && height && width.field !== height.field ? { width, height } : null;
}

export function workflowVideoSize(workflow: WorkflowTemplate) {
  const dimensions = videoDimensionFields(workflow, fields(workflow));
  const width = dimensions?.width.field.value;
  const height = dimensions?.height.field.value;
  return dimensions && typeof width === "number" && typeof height === "number"
    ? { width, height, multiple: Math.max(dimensions.width.multiple, dimensions.height.multiple) }
    : null;
}

function first(items: Field[], predicate: (field: Field) => boolean): Field | undefined {
  return items.find(predicate);
}

function linkedNodeId(value: unknown): string | undefined {
  return Array.isArray(value) && typeof value[0] === "string" ? value[0] : undefined;
}

function primarySeedField(workflow: WorkflowTemplate, items: Field[]): Field | undefined {
  const seeds = items.filter((field) => (
    typeof field.value === "number"
    && Number.isInteger(field.value)
    && /randomnoise/i.test(field.classType)
    && /(?:seed|noise[._-]?seed|.+\.seed)/i.test(field.input_name)
  ));

  const basePassSeed = seeds.find((seed) => {
    const sampler = Object.values(workflow.workflow_json).find((rawNode) => (
      isRecord(rawNode)
      && /samplercustomadvanced/i.test(String(rawNode.class_type ?? ""))
      && isRecord(rawNode.inputs)
      && linkedNodeId(rawNode.inputs.noise) === seed.node_id
    ));
    const sigmasNodeId = isRecord(sampler) && isRecord(sampler.inputs) ? linkedNodeId(sampler.inputs.sigmas) : undefined;
    const sigmasNode = sigmasNodeId ? workflow.workflow_json[sigmasNodeId] : undefined;
    const sigmas = isRecord(sigmasNode) && isRecord(sigmasNode.inputs) ? sigmasNode.inputs.sigmas : undefined;
    return typeof sigmas === "string" && /^\s*1(?:\.0+)?(?:\s*,|\s*$)/.test(sigmas);
  });

  return basePassSeed ?? seeds.at(-1) ?? first(items, (field) => (
    typeof field.value === "number"
    && Number.isInteger(field.value)
    && /(?:seed|noise[._-]?seed|.+\.seed)/i.test(field.input_name)
  ));
}

export function previewLtxRenderControls(workflow: WorkflowTemplate, job: Job): RenderedWorkflowControl[] {
  const items = fields(workflow, job);
  const dimensions = videoDimensionFields(workflow, items);
  const numeric = (field: Field) => typeof field.value === "number";
  const prompt = stringOverride(job, "video_prompt");
  const fps = numericOverride(job, "fps");
  const duration = numericOverride(job, "duration");
  const seed = numericOverride(job, "seed");
  const sourceImage = assetDisplayName(job.source_image_asset) ?? storedMediaName(workflow, "source_image");
  const audio = assetDisplayName(job.audio_asset) ?? storedMediaName(workflow, "audio");
  const controls: Array<[string, Field | undefined]> = [
    ["Image source", first(items, (field) => /loadimage/i.test(field.classType) && field.input_name === "image")],
    ["Audio source", first(items, (field) => /loadaudio/i.test(field.classType) && field.input_name === "audio")],
    ["Prompt", first(items, (field) => field.title.trim().toLowerCase() === "prompt")
      ?? first(items, (field) => /primitivestringmultiline/i.test(field.classType))],
    ["FPS", first(items, (field) => numeric(field) && (/^frame rate$/i.test(field.title.trim()) || /^fps$/i.test(field.input_name)))],
    ["Duration", first(items, (field) => numeric(field) && (/duration/i.test(field.title) || /^duration$/i.test(field.input_name)))],
    ["Seed", primarySeedField(workflow, items)],
    ["Width", dimensions?.width.field],
    ["Height", dimensions?.height.field],
  ];
  const rendered = controls.flatMap(([label, field]) => {
    if (!field) return [];
    let value = field.value;
    if (label === "Image source" && sourceImage) value = sourceImage;
    if (label === "Audio source" && audio) value = audio;
    if (label === "Prompt" && prompt) value = expand(prompt, {
      SCRIPT: job.speech_script ?? job.topic,
      TOPIC: job.topic,
      HOOK: job.hook ?? "",
      VIDEO_PROMPT: prompt,
      DURATION: duration ?? job.target_duration_seconds,
      AUDIO: audio,
      SOURCE_IMAGE: sourceImage,
    });
    if (label === "FPS" && fps !== undefined) value = fps;
    if (label === "Duration" && duration !== undefined) value = duration;
    if (label === "Seed" && seed !== undefined) value = seed;
    if (label === "Width") value = numericOverride(job, "width") ?? value;
    if (label === "Height") value = numericOverride(job, "height") ?? value;
    return [{ label, node_id: field.node_id, input_name: field.input_name, value }];
  });
  const overrides = isRecord(job.render_overrides?.workflow_controls) ? job.render_overrides.workflow_controls : {};
  for (const reference of optionalImageReferences(workflow)) {
    const enabled = typeof overrides[reference.key] === "boolean" ? overrides[reference.key] : reference.enabled;
    const asset = overrides[reference.key + "_asset"] ?? reference.asset_key;
    rendered.push({ label: reference.label, node_id: "", input_name: reference.key, value: enabled ? String(asset ?? "No image selected").split("/").at(-1) ?? "" : "Disabled" });
  }
  const size = minimaxImageSize(workflow);
  if (size) {
    for (const [label, key, input, fallback] of [
      ["Aspect ratio", "image_aspect_ratio", "aspect_ratio", size.aspectRatio],
      ["Image megapixels", "image_megapixels", "megapixels", size.megapixels],
      ["Size multiple", "image_multiple", "multiple", size.multiple],
    ] as const) rendered.push({ label, node_id: size.nodeId, input_name: input, value: overrides[key] ?? fallback });
  }
  return rendered;
}
