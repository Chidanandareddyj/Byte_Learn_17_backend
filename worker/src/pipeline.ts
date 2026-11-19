import type { Prompt } from "@prisma/client";

import { promptCursor, resolveCursorSceneConcurrency } from "./cursor";
import {
  completeJob,
  failJob,
  prisma,
  setMuxStage,
  storeRenderJobId,
  type ClaimedJob,
} from "./db";
import {
  buildFallbackScene,
  buildPlannerPrompt,
  buildSceneCoderPrompt,
  buildSceneRepairPrompt,
  findNarrationTextViolations,
  findSceneContractError,
  formatScriptExplanation,
  parseStoryboard,
  type GeneratedScene,
  type Storyboard,
  type StoryboardScene,
} from "./prompts";
import { submitRender, validateScenes, waitForRenderJob } from "./renderer";
import { assertSupportedNarrationLanguage, generateTimedSceneAudio } from "./tts";
import { envString, generateUniqueId, mapWithConcurrency, stripMarkdownFence } from "./utils";

const MAX_REPAIR_ROUNDS = 2;

function log(promptId: string, stage: string, extra?: string): void {
  console.log(extra ? `[${promptId}] ${stage} ${extra}` : `[${promptId}] ${stage}`);
}

async function planStoryboard(prompt: Prompt): Promise<Storyboard> {
  const plannerPrompt = buildPlannerPrompt(prompt.prompt);
  const first = await promptCursor(plannerPrompt, `ByteLearn director: ${prompt.prompt.slice(0, 48)}`);
  try {
    return parseStoryboard(first);
  } catch (error) {
    log(prompt.promptId, "planning", "invalid storyboard, retrying once");
    const retry = await promptCursor(
      `${plannerPrompt}\n\nRETRY NOTE: Your previous reply was not a valid storyboard (${
        error instanceof Error ? error.message : String(error)
      }). Return the JSON object only, with no markdown fence.`,
      `ByteLearn director retry: ${prompt.prompt.slice(0, 48)}`
    );
    return parseStoryboard(retry);
  }
}

async function codeScene(args: {
  storyboard: Storyboard;
  scene: StoryboardScene;
  sceneName: string;
  audioUrl: string;
  audioDuration: number;
}): Promise<GeneratedScene> {
  const { storyboard, scene, sceneName, audioUrl, audioDuration } = args;
  const coderPrompt = buildSceneCoderPrompt({
    storyboard,
    scene,
    sceneName,
    audioDuration,
  });
  const manimScript = stripMarkdownFence(
    await promptCursor(coderPrompt, `ByteLearn coder ${sceneName}`)
  );

  return {
    ...scene,
    sceneName,
    manimScript,
    audioUrl,
    audioDuration,
    fallbackCode: buildFallbackScene({ sceneName, scene, audioDuration }),
  };
}

async function repairSceneCode(scene: GeneratedScene, error: string | null): Promise<string> {
  const violations = findNarrationTextViolations(scene.manimScript);
  const repaired = stripMarkdownFence(
    await promptCursor(
      buildSceneRepairPrompt({
        sceneName: scene.sceneName,
        code: scene.manimScript,
        audioDuration: scene.audioDuration,
        error,
        violations,
      }),
      `ByteLearn repair ${scene.sceneName}`
    )
  );
  const contractError = findSceneContractError(scene.sceneName, repaired);
  if (contractError) {
    throw new Error(contractError);
  }
  return repaired;
}

function sceneNeedsRepair(
  scene: GeneratedScene,
  validationError: string | null | undefined
): boolean {
  return (
    Boolean(findSceneContractError(scene.sceneName, scene.manimScript)) ||
    Boolean(validationError) ||
    findNarrationTextViolations(scene.manimScript).length > 0
  );
}

async function checkAndRepairScenes(
  promptId: string,
  scenes: GeneratedScene[]
): Promise<GeneratedScene[]> {
  const working = scenes.map((scene) => ({ ...scene }));
  const errorByName = new Map<string, string | null>();

  const applyValidation = async (targets: GeneratedScene[]) => {
    if (targets.length === 0) {
      return;
    }
    const toValidate: GeneratedScene[] = [];
    for (const scene of targets) {
      const contractError = findSceneContractError(scene.sceneName, scene.manimScript);
      if (contractError) {
        errorByName.set(scene.sceneName, contractError);
        continue;
      }
      toValidate.push(scene);
    }
    if (toValidate.length === 0) {
      return;
    }
    const results = await validateScenes(
      toValidate.map((scene) => ({
        scene_name: scene.sceneName,
        script_code: scene.manimScript,
      }))
    );
    const byName = new Map(results.map((result) => [result.scene_name, result]));
    for (const scene of toValidate) {
      const result = byName.get(scene.sceneName);
      if (!result) {
        errorByName.set(scene.sceneName, "Renderer /validate returned no result for this scene.");
        continue;
      }
      errorByName.set(scene.sceneName, result.ok ? null : result.error);
    }
  };

  await applyValidation(working);

  for (let round = 1; round <= MAX_REPAIR_ROUNDS; round += 1) {
    const failing = working.filter((scene) =>
      sceneNeedsRepair(scene, errorByName.get(scene.sceneName))
    );
    if (failing.length === 0) {
      break;
    }
    log(promptId, "checking", `repair round ${round}: ${failing.map((s) => s.sceneName).join(", ")}`);
    await mapWithConcurrency(failing, resolveCursorSceneConcurrency(), async (scene) => {
      const index = working.findIndex((item) => item.sceneName === scene.sceneName);
      try {
        working[index].manimScript = await repairSceneCode(
          working[index],
          findSceneContractError(working[index].sceneName, working[index].manimScript) ??
            errorByName.get(scene.sceneName) ??
            null
        );
      } catch (error) {
        errorByName.set(
          scene.sceneName,
          error instanceof Error ? error.message : String(error)
        );
      }
    });
    await applyValidation(
      working.filter((scene) => failing.some((item) => item.sceneName === scene.sceneName))
    );
  }

  const stillFailing = working.filter((scene) =>
    sceneNeedsRepair(scene, errorByName.get(scene.sceneName))
  );
  if (stillFailing.length > 0) {
    log(
      promptId,
      "checking",
      `fallback for ${stillFailing.map((scene) => scene.sceneName).join(", ")}`
    );
    const fallbackTargets = stillFailing.map((scene) => {
      scene.manimScript = scene.fallbackCode;
      return scene;
    });
    await applyValidation(fallbackTargets);
  }

  return working;
}

async function persistScriptAndAudio(args: {
  prompt: Prompt;
  scriptId: string;
  storyboard: Storyboard;
  scenes: GeneratedScene[];
  aggregateAudioUrl: string;
}): Promise<void> {
  const fullManimScript = args.scenes.map((scene) => scene.manimScript).join("\n\n");
  const fullNarration = args.scenes.map((scene) => scene.narration).join(" ");
  await prisma.$transaction([
    prisma.script.create({
      data: {
        scriptId: args.scriptId,
        script: fullManimScript,
        explanation: formatScriptExplanation(args.storyboard),
        narration: fullNarration,
        promptId: args.prompt.id,
      },
    }),
    prisma.audio.create({
      data: {
        audioUrl: args.aggregateAudioUrl,
        promptId: args.prompt.id,
      },
    }),
  ]);
}

export async function processClaimedJob(job: ClaimedJob): Promise<void> {
  const { mux, prompt } = job;
  const publicId = prompt.promptId;
  let videoUrl: string;

  try {
    assertSupportedNarrationLanguage(prompt.language || "english");
    log(publicId, "planning");
    await setMuxStage(mux.id, "planning");
    const storyboard = await planStoryboard(prompt);

    const scriptId = generateUniqueId();
    log(publicId, "narrating", `${storyboard.scenes.length} scenes`);
    await setMuxStage(mux.id, "narrating");
    const timedAudio = await generateTimedSceneAudio(
      storyboard,
      scriptId,
      prompt.language || "english"
    );

    log(publicId, "coding");
    await setMuxStage(mux.id, "coding");
    const scenes = await mapWithConcurrency(
      timedAudio.scenes,
      resolveCursorSceneConcurrency(),
      async ({ scene, audioUrl, audioDuration }, index) =>
        codeScene({
          storyboard,
          scene,
          sceneName: `Scene${index + 1}`,
          audioUrl,
          audioDuration,
        })
    );

    log(publicId, "checking");
    await setMuxStage(mux.id, "checking");
    const checked = await checkAndRepairScenes(publicId, scenes);

    await persistScriptAndAudio({
      prompt,
      scriptId,
      storyboard,
      scenes: checked,
      aggregateAudioUrl: timedAudio.aggregateUrl,
    });

    const jobId = await submitRender({
      scenes: checked.map((scene) => ({
        scene_name: scene.sceneName,
        script_code: scene.manimScript,
        fallback_code: scene.fallbackCode,
        audio_url: scene.audioUrl,
        audio_duration: scene.audioDuration,
      })),
      outputName: `final_${scriptId}`,
      bucketName: envString("MUX_BUCKET_NAME", "muxvideos"),
    });
    // Stage becomes "rendering" only together with jobId, so a crash before this
    // point requeues and a crash after can resume GET /jobs/{jobId}.
    await storeRenderJobId(mux.id, prompt.id, jobId);
    log(publicId, "rendering", `job ${jobId}`);

    const rendered = await waitForRenderJob(jobId);
    videoUrl = rendered.video_url as string;
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    log(publicId, "failed", message);
    await failJob(mux.id, prompt.id, message);
    return;
  }
  await completeJob(mux.id, prompt.id, videoUrl);
  log(publicId, "done", videoUrl);
}

export async function resumeRenderingJob(muxId: string, promptId: string, jobId: string): Promise<void> {
  const prompt = await prisma.prompt.findUnique({ where: { id: promptId } });
  const publicId = prompt?.promptId ?? promptId;
  log(publicId, "rendering", `resuming job ${jobId}`);
  let rendered;
  try {
    rendered = await waitForRenderJob(jobId);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    log(publicId, "failed", message);
    await failJob(muxId, promptId, message);
    return;
  }
  await completeJob(muxId, promptId, rendered.video_url as string);
  log(publicId, "done", rendered.video_url ?? "");
}
