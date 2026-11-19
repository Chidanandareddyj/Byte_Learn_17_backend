import { mkdirSync } from "node:fs";

import { Agent, CursorAgentError, type AgentOptions } from "@cursor/sdk";

import { envNumber, envString, sleep } from "./utils";

const DEFAULT_MODEL = "composer-2.5";
const DEFAULT_FALLBACK_MODEL = "auto";
const DEFAULT_CWD = "/tmp/bytelearn-cursor";

function resolveCursorWorkspace(): string {
  const workspace = envString("CURSOR_SDK_CWD", DEFAULT_CWD);
  mkdirSync(workspace, { recursive: true });
  return workspace;
}

function cursorOptions(name: string, modelId?: string): AgentOptions {
  const apiKey = process.env.CURSOR_API_KEY?.trim();
  if (!apiKey) {
    throw new Error("CURSOR_API_KEY is not configured.");
  }

  return {
    apiKey,
    model: {
      id: modelId || envString("CURSOR_SDK_MODEL", DEFAULT_MODEL),
    },
    name,
    local: {
      cwd: resolveCursorWorkspace(),
      settingSources: [],
      // Transport/stall reconnect only; does not re-run the model. Outer loop owns billed retries.
      enableAgentRetries: true,
    },
  };
}

function collectErrorText(error: unknown): string {
  const parts: string[] = [];
  let current: unknown = error;
  let depth = 0;
  while (current && depth < 5) {
    if (current instanceof Error) {
      parts.push(current.message);
      parts.push(current.name);
      const code = (current as Error & { code?: string }).code;
      if (code) {
        parts.push(code);
      }
      current = (current as Error & { cause?: unknown }).cause;
    } else {
      parts.push(String(current));
      break;
    }
    depth += 1;
  }
  return parts.join(" ");
}

function shouldRetryCursorRun(error: unknown): boolean {
  if (error instanceof CursorAgentError) {
    return (
      error.isRetryable ||
      /ENOENT|EACCES|EROFS|UND_ERR_SOCKET|terminated|other side closed/i.test(
        collectErrorText(error)
      )
    );
  }
  return /looping detected|repeating response|rate.?limit|temporar|timed? ?out|transport|ENOENT|EACCES|EROFS|UND_ERR_SOCKET|terminated|other side closed|socket|ECONNRESET|ETIMEDOUT|fetch failed/i.test(
    collectErrorText(error)
  );
}

function retryModels(): string[] {
  const primary = envString("CURSOR_SDK_MODEL", DEFAULT_MODEL);
  const fallback = envString("CURSOR_SDK_FALLBACK_MODEL", DEFAULT_FALLBACK_MODEL);
  const maxAttempts = Math.max(1, Math.min(3, envNumber("CURSOR_SDK_MAX_ATTEMPTS", 2)));
  return Array.from({ length: maxAttempts }, (_, index) =>
    index === 1 ? fallback : primary
  );
}

function runFailureMessage(result: {
  status: string;
  error?: { message?: string };
}): string {
  return result.error?.message || `Cursor run ended with status "${result.status}".`;
}

function normalizeCursorError(error: unknown): Error {
  if (error instanceof CursorAgentError) {
    const retryable = error.isRetryable ? " (retryable)" : "";
    return new Error(`Cursor SDK could not start the run${retryable}: ${error.message}`);
  }
  if (error instanceof Error) {
    const causeText = collectErrorText(error);
    if (causeText !== error.message) {
      return new Error(`${error.message} (${causeText})`);
    }
    return error;
  }
  return new Error(String(error));
}

export function resolveCursorSceneConcurrency(): number {
  return Math.max(1, Math.floor(envNumber("CURSOR_SCENE_CONCURRENCY", 3)));
}

export async function promptCursor(prompt: string, name: string): Promise<string> {
  let lastError: unknown;
  const models = retryModels();
  for (const [index, model] of models.entries()) {
    try {
      const result = await Agent.prompt(
        index === 0
          ? prompt
          : `${prompt}\n\nRETRY NOTE: Return the requested artifact once without repeating sections.`,
        cursorOptions(`${name} attempt ${index + 1}`, model)
      );
      if (result.status !== "finished" || !result.result?.trim()) {
        throw new Error(runFailureMessage(result));
      }
      return result.result.trim();
    } catch (error) {
      lastError = error;
      if (!shouldRetryCursorRun(error) || index === models.length - 1) {
        throw normalizeCursorError(error);
      }
      console.warn(`[CURSOR] ${name} failed on ${model}; retrying in a fresh agent`);
      await sleep(750 * (index + 1));
    }
  }
  throw normalizeCursorError(lastError);
}
