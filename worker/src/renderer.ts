import { Agent, fetch as undiciFetch } from "undici";

import { envString, sleep } from "./utils";

const VALIDATE_TIMEOUT_MS = 15 * 60 * 1000;
const RENDER_SUBMIT_TIMEOUT_MS = 60 * 1000;
const POLL_TIMEOUT_MS = 30 * 1000;
const POLL_INTERVAL_MS = 10_000;
const RENDER_WAIT_MS = 2 * 60 * 60 * 1000;

export type ValidateSceneInput = {
  scene_name: string;
  script_code: string;
};

export type ValidateSceneResult = {
  scene_name: string;
  ok: boolean;
  error: string | null;
};

export type RenderSceneInput = {
  scene_name: string;
  script_code: string;
  fallback_code: string | null;
  audio_url: string;
  audio_duration: number;
};

export type RendererJobStatus = "queued" | "processing" | "completed" | "failed" | "not_found";

export type RendererJob = {
  status: RendererJobStatus;
  video_url: string | null;
  error: string | null;
  scenes?: Array<{ scene_name: string; used_fallback: boolean }>;
};

function rendererUrl(): string {
  return envString("RENDERER_URL", "http://renderer:8000").replace(/\/$/, "");
}

function rendererHeaders(): Record<string, string> {
  const headers: Record<string, string> = { "content-type": "application/json" };
  const secret = process.env.RENDERER_SECRET?.trim();
  if (secret) {
    headers["X-Internal-Secret"] = secret;
  }
  return headers;
}

const longDispatcher = new Agent({
  headersTimeout: VALIDATE_TIMEOUT_MS,
  bodyTimeout: VALIDATE_TIMEOUT_MS,
  connectTimeout: 30_000,
});

async function rendererFetch<T>(
  path: string,
  init: {
    method: string;
    body?: string;
    timeoutMs: number;
  }
): Promise<T> {
  const response = await undiciFetch(`${rendererUrl()}${path}`, {
    method: init.method,
    headers: rendererHeaders(),
    body: init.body,
    dispatcher: longDispatcher,
    signal: AbortSignal.timeout(init.timeoutMs),
  });
  const raw = await response.text();
  let parsed: T | null = null;
  try {
    parsed = raw ? (JSON.parse(raw) as T) : null;
  } catch {
    parsed = null;
  }
  if (!response.ok) {
    const detail =
      parsed && typeof parsed === "object" && parsed !== null && "detail" in parsed
        ? String((parsed as { detail: unknown }).detail)
        : raw || response.statusText;
    throw new Error(`Renderer ${init.method} ${path} failed (${response.status}): ${detail}`);
  }
  if (parsed === null) {
    throw new Error(`Renderer ${init.method} ${path} returned invalid JSON`);
  }
  return parsed;
}

export async function validateScenes(
  scenes: ValidateSceneInput[]
): Promise<ValidateSceneResult[]> {
  const payload = await rendererFetch<{ results?: ValidateSceneResult[] }>(
    "/validate",
    {
      method: "POST",
      body: JSON.stringify({ scenes }),
      timeoutMs: VALIDATE_TIMEOUT_MS,
    }
  );
  return payload.results ?? [];
}

export async function submitRender(args: {
  scenes: RenderSceneInput[];
  outputName: string;
  bucketName: string;
  quality?: "low" | "medium" | "high";
}): Promise<string> {
  const payload = await rendererFetch<{ job_id?: string; status?: string }>(
    "/render",
    {
      method: "POST",
      body: JSON.stringify({
        scenes: args.scenes,
        quality: args.quality ?? "medium",
        output_name: args.outputName,
        bucket_name: args.bucketName,
      }),
      timeoutMs: RENDER_SUBMIT_TIMEOUT_MS,
    }
  );
  if (!payload.job_id) {
    throw new Error("Renderer /render did not return a job_id");
  }
  return payload.job_id;
}

export async function getRenderJob(jobId: string): Promise<RendererJob> {
  return rendererFetch<RendererJob>(`/jobs/${encodeURIComponent(jobId)}`, {
    method: "GET",
    timeoutMs: POLL_TIMEOUT_MS,
  });
}

export async function waitForRenderJob(jobId: string): Promise<RendererJob> {
  const deadline = Date.now() + RENDER_WAIT_MS;
  while (Date.now() < deadline) {
    const job = await getRenderJob(jobId);
    if (job.status === "completed") {
      if (!job.video_url) {
        throw new Error("Renderer job completed without a video_url");
      }
      return job;
    }
    if (job.status === "failed" || job.status === "not_found") {
      throw new Error(job.error || `Renderer job ${jobId} ${job.status}`);
    }
    await sleep(POLL_INTERVAL_MS);
  }
  throw new Error(`Renderer job ${jobId} timed out after 2 hours`);
}
