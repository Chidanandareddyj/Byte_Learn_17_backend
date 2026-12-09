# ByteLearn backend

**Live app:** [bytelearn17.vercel.app](https://bytelearn17.vercel.app) · **Frontend repo:** [Chidanandareddyj/Byte_Learn_17](https://github.com/Chidanandareddyj/Byte_Learn_17)

EC2 side of ByteLearn. Next.js on Vercel only writes Postgres rows. This compose stack does the rest.

```
Vercel  --writes-->  Postgres
                       ^
                       | poll / claim / status
                     worker (Node 22)
                       |
                       | HTTP on the Docker network
                     renderer (Python FastAPI + Manim)
                       |
                       v
                   Supabase storage
```

- **worker** claims the oldest `Mux` row with `status=QUEUED` and `stage=queued`, runs planning / TTS / scene coding / validate+repair, then asks the renderer to stitch the video.
- **renderer** is not published to the host. It only `expose`s port 8000 for the worker. Vercel never calls EC2 and EC2 never calls Vercel.

Prisma migrations live in the frontend repo, [`Byte_Learn_17/prisma`](https://github.com/Chidanandareddyj/Byte_Learn_17/tree/main/prisma). The worker copies that schema (plus `Mux.stage` and `Mux.attempts`) and runs `prisma generate` only.

## Stack

Node.js 22 worker (TypeScript, Prisma), Python FastAPI renderer with Manim and FFmpeg, Docker Compose, Cursor SDK for script generation, Deepgram for narration, Supabase storage for audio and video, Postgres for the job queue.

## Services

| Service | Image | Role |
| --- | --- | --- |
| `renderer` | `Dockerfile` in this directory | Validate Manim scenes and render/concat/upload |
| `worker` | `worker/Dockerfile` | LLM, Deepgram TTS, job queue, renderer client |

## Environment

Copy `.env.example` to `.env` on the EC2 host. One file is loaded by both services.

Canonical storage names are `SUPABASE_URL` and `SUPABASE_KEY` (service role). Compose does not remap them. The worker copies `NEXT_PUBLIC_SUPABASE_URL` / `SUPABASE_SERVICE_ROLE_KEY` onto those canonical names in `worker/src/env.ts` if the canonical vars are empty.

Required for a real generation:

- `DATABASE_URL`
- `CURSOR_API_KEY`
- `DEEPGRAM_API_KEY` (if `ENABLE_TTS=true`)
- `SUPABASE_URL` / `SUPABASE_KEY`
- `RENDERER_SECRET` (sent as `X-Internal-Secret` when set)

TTS: `ENABLE_TTS=true` calls Deepgram per scene. If `ENABLE_TTS` is not `true`, Deepgram is skipped and every scene uses `TEST_AUDIO_URL` (or a built-in public test clip) with duration estimated from narration word count. Non-English prompts still throw before that branch, same as before.

## Supabase setup

Create these storage buckets before the first generation, and make both **public**. Playback uses public URLs, not signed ones.

- `audio` — worker uploads per-scene and aggregate narration here
- the `MUX_BUCKET_NAME` bucket (default `muxvideos`) — renderer uploads the final video here

## Run on EC2

The deployed site only queues lessons. If this stack is stopped, new lessons stay queued until it is started again.

```bash
cp .env.example .env
# fill in secrets
docker compose up -d --build
```

Logs:

```bash
docker compose logs -f worker
docker compose logs -f renderer
```

Stop:

```bash
docker compose down
```

The renderer `job_queue` named volume must persist so in-flight render jobs survive container restarts. Do not run `docker compose down -v` while jobs may be running.

`stop_grace_period` is 2 hours so an in-flight Cursor or render call can finish. If the process is killed anyway, recovery below applies. The worker waits until the renderer is `service_healthy` before it starts.

Do not run a generation against the production database from a laptop: it spends Cursor and Deepgram credits.

## Worker pipeline

1. Poll every `POLL_INTERVAL_MS` (default 5000). Claim the oldest `Mux` with `status=QUEUED` and `stage=queued` via `updateMany` so only one worker wins. Legacy `QUEUED` rows with a null stage are skipped.
2. Mirror status onto the latest `Video` row for that prompt.
3. Stages: `planning` → `narrating` → `coding` → `checking` → `rendering` → `done`.
4. On success, `Mux.finalvideoUrl` and `Video.videoUrl` get the public URL. On failure both rows become `FAILED` with `errorMessage`.

Scenes import `from bytelearn_kit import *` and subclass `TimedScene`. The worker validates with `POST /validate`, repairs with one Cursor call per failing scene (validation error and on-screen-text violations together), then always sends `fallback_code` to `POST /render`.

## Recovery

On startup the worker looks at `Mux` rows left in `PROCESSING`:

- `stage=rendering` and `jobId` set: resume polling `GET /jobs/{job_id}`.
- otherwise `attempts < 2`: set back to `QUEUED` with `stage=queued`.
- otherwise: `FAILED` with `Generation was interrupted twice. Please try again.`

SIGTERM stops claiming new jobs. The current Cursor or renderer call is allowed to finish; if it cannot, the next start recovers.

## Worker layout

```
worker/
  Dockerfile
  prisma/schema.prisma    # generate only
  src/index.ts            # poll loop, recovery, SIGTERM
  src/pipeline.ts
  src/cursor.ts
  src/prompts.ts
  src/tts.ts
  src/renderer.ts
  src/db.ts
  src/dry-run.ts          # no-network checks
```

Local typecheck (no Docker):

```bash
cd worker
npm install
npx prisma validate
npx tsc --noEmit
npm run test:dry
```
