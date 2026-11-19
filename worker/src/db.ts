import { PrismaClient, type GenerationStatus, type Mux, type Prompt, type Video } from "@prisma/client";

import { sleep } from "./utils";

export const prisma = new PrismaClient();

const DB_RETRY_BACKOFF_MS = [1_000, 3_000, 9_000] as const;

export type ClaimedJob = {
  mux: Mux;
  prompt: Prompt;
  video: Video | null;
};

async function withDbRetry<T>(label: string, operation: () => Promise<T>): Promise<T> {
  let lastError: unknown;
  for (let attempt = 0; attempt < 3; attempt += 1) {
    try {
      return await operation();
    } catch (error) {
      lastError = error;
      if (attempt === 2) {
        break;
      }
      console.error(
        `[db] ${label} failed (attempt ${attempt + 1}/3), retrying in ${DB_RETRY_BACKOFF_MS[attempt]}ms`,
        error
      );
      await sleep(DB_RETRY_BACKOFF_MS[attempt]);
    }
  }
  console.error(`[db] ${label} failed after 3 attempts`, lastError);
  throw lastError;
}

export async function findLatestVideo(promptId: string): Promise<Video | null> {
  return prisma.video.findFirst({
    where: { promptId },
    orderBy: { createdAt: "desc" },
  });
}

export async function mirrorVideo(
  promptId: string,
  data: {
    status?: GenerationStatus;
    jobId?: string | null;
    videoUrl?: string | null;
    errorMessage?: string | null;
  }
): Promise<Video | null> {
  const video = await findLatestVideo(promptId);
  if (!video) {
    return null;
  }
  return prisma.video.update({
    where: { id: video.id },
    data,
  });
}

export const QUEUED_CLAIM_WHERE = {
  status: "QUEUED",
  stage: "queued",
} as const;

export async function claimOldestQueuedJob(): Promise<ClaimedJob | null> {
  const oldest = await prisma.mux.findFirst({
    where: QUEUED_CLAIM_WHERE,
    orderBy: { createdAt: "asc" },
    include: { prompt: true },
  });
  if (!oldest) {
    return null;
  }

  const claimed = await prisma.mux.updateMany({
    where: { id: oldest.id, ...QUEUED_CLAIM_WHERE },
    data: {
      status: "PROCESSING",
      stage: "planning",
      attempts: { increment: 1 },
      errorMessage: null,
    },
  });
  if (claimed.count !== 1) {
    return null;
  }

  const mux = await prisma.mux.findUniqueOrThrow({ where: { id: oldest.id } });
  await withDbRetry(`mirror PROCESSING ${mux.promptId}`, () =>
    mirrorVideo(mux.promptId, { status: "PROCESSING", errorMessage: null })
  );
  const video = await findLatestVideo(mux.promptId);
  return { mux, prompt: oldest.prompt, video };
}

export async function setMuxStage(muxId: string, stage: string): Promise<void> {
  await withDbRetry(`setMuxStage ${muxId} ${stage}`, () =>
    prisma.mux.update({
      where: { id: muxId },
      data: { stage },
    })
  );
}

export async function storeRenderJobId(
  muxId: string,
  promptId: string,
  jobId: string
): Promise<void> {
  await withDbRetry(`storeRenderJobId ${muxId}`, () =>
    prisma.$transaction(async (tx) => {
      await tx.mux.update({
        where: { id: muxId },
        data: { jobId, stage: "rendering" },
      });
      const video = await tx.video.findFirst({
        where: { promptId },
        orderBy: { createdAt: "desc" },
      });
      if (video) {
        await tx.video.update({
          where: { id: video.id },
          data: { jobId },
        });
      }
    })
  );
}

export async function completeJob(
  muxId: string,
  promptId: string,
  videoUrl: string
): Promise<void> {
  try {
    await withDbRetry(`completeJob ${muxId}`, () =>
      prisma.$transaction([
        prisma.mux.update({
          where: { id: muxId },
          data: {
            status: "COMPLETED",
            stage: "done",
            finalvideoUrl: videoUrl,
            errorMessage: null,
          },
        }),
        prisma.video.updateMany({
          where: { promptId },
          data: {
            status: "COMPLETED",
            videoUrl,
            errorMessage: null,
          },
        }),
      ])
    );
  } catch (error) {
    console.error(
      `[${promptId}] CRITICAL: failed to persist COMPLETED status after retries; row stays PROCESSING for startup recovery`,
      error
    );
    throw error;
  }
}

export async function failJob(
  muxId: string,
  promptId: string,
  message: string
): Promise<void> {
  try {
    await withDbRetry(`failJob ${muxId}`, () =>
      prisma.$transaction([
        prisma.mux.update({
          where: { id: muxId },
          data: { status: "FAILED", errorMessage: message },
        }),
        prisma.video.updateMany({
          where: { promptId },
          data: { status: "FAILED", errorMessage: message },
        }),
      ])
    );
  } catch (error) {
    console.error(
      `[${promptId}] CRITICAL: failed to persist FAILED status after retries; row stays PROCESSING for startup recovery`,
      error
    );
    throw error;
  }
}

export async function requeueJob(muxId: string, promptId: string): Promise<void> {
  await withDbRetry(`requeueJob ${muxId}`, () =>
    prisma.$transaction([
      prisma.mux.update({
        where: { id: muxId },
        data: { status: "QUEUED", stage: "queued", errorMessage: null },
      }),
      prisma.video.updateMany({
        where: { promptId },
        data: { status: "QUEUED", errorMessage: null },
      }),
    ])
  );
}

export async function listProcessingJobs(): Promise<Mux[]> {
  return prisma.mux.findMany({
    where: { status: "PROCESSING" },
    orderBy: { createdAt: "asc" },
  });
}
