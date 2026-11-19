import "./env";

import {
  claimOldestQueuedJob,
  failJob,
  listProcessingJobs,
  prisma,
  requeueJob,
} from "./db";
import { processClaimedJob, resumeRenderingJob } from "./pipeline";
import { envNumber, envString, sleep } from "./utils";

const POLL_INTERVAL_MS = envNumber("POLL_INTERVAL_MS", 5_000);
const WORKER_CONCURRENCY = Math.max(1, Math.floor(envNumber("WORKER_CONCURRENCY", 1)));
const INTERRUPT_MESSAGE = "Generation was interrupted twice. Please try again.";

let stopping = false;
let wakeIdle: (() => void) | null = null;
let inFlight = 0;

function requestStop(signal: string): void {
  if (stopping) {
    return;
  }
  stopping = true;
  console.log(`[worker] ${signal}: stop claiming new jobs (${inFlight} in flight)`);
  wakeIdle?.();
}

process.on("SIGTERM", () => requestStop("SIGTERM"));
process.on("SIGINT", () => requestStop("SIGINT"));

function idleWait(ms: number): Promise<void> {
  return new Promise((resolve) => {
    const timer = setTimeout(resolve, ms);
    wakeIdle = () => {
      clearTimeout(timer);
      resolve();
    };
  });
}

async function recoverStuckJobs(): Promise<void> {
  const stuck = await listProcessingJobs();
  if (stuck.length === 0) {
    console.log("[worker] recovery: no PROCESSING jobs");
    return;
  }

  for (const mux of stuck) {
    try {
      if (mux.stage === "rendering" && mux.jobId) {
        console.log(`[worker] recovery: resume render ${mux.jobId} for mux ${mux.id}`);
        inFlight += 1;
        try {
          await resumeRenderingJob(mux.id, mux.promptId, mux.jobId);
        } finally {
          inFlight -= 1;
        }
        continue;
      }

      if (mux.attempts < 2) {
        console.log(`[worker] recovery: requeue mux ${mux.id} (attempts=${mux.attempts})`);
        await requeueJob(mux.id, mux.promptId);
        continue;
      }

      console.log(`[worker] recovery: fail mux ${mux.id} after ${mux.attempts} attempts`);
      await failJob(mux.id, mux.promptId, INTERRUPT_MESSAGE);
    } catch (error) {
      console.error(`[worker] recovery failed for mux ${mux.id}; leaving PROCESSING for next restart`, error);
    }
  }
}

async function runLoop(slot: number): Promise<void> {
  while (!stopping) {
    try {
      const job = await claimOldestQueuedJob();
      if (!job) {
        await idleWait(POLL_INTERVAL_MS);
        continue;
      }
      inFlight += 1;
      console.log(`[${job.prompt.promptId}] claimed (slot ${slot}, attempt ${job.mux.attempts})`);
      try {
        await processClaimedJob(job);
      } finally {
        inFlight -= 1;
      }
    } catch (error) {
      console.error(`[worker] slot ${slot} error; continuing to poll`, error);
      await idleWait(POLL_INTERVAL_MS);
    }
  }
}

async function main(): Promise<void> {
  console.log(
    `[worker] starting poll=${POLL_INTERVAL_MS}ms concurrency=${WORKER_CONCURRENCY} renderer=${envString(
      "RENDERER_URL",
      "http://renderer:8000"
    )} tts=${process.env.ENABLE_TTS === "true"}`
  );

  await recoverStuckJobs();

  await Promise.all(Array.from({ length: WORKER_CONCURRENCY }, (_, slot) => runLoop(slot)));

  while (inFlight > 0) {
    await sleep(250);
  }
  await prisma.$disconnect();
  console.log("[worker] stopped");
}

main().catch(async (error) => {
  console.error("[worker] fatal", error);
  await prisma.$disconnect().catch(() => undefined);
  process.exit(1);
});
