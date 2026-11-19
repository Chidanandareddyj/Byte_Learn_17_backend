import { readFileSync } from "node:fs";
import path from "node:path";

import {
  buildFallbackScene,
  buildPlannerPrompt,
  buildSceneCoderPrompt,
  buildSceneRepairPrompt,
  findNarrationTextViolations,
  findSceneContractError,
  formatScriptExplanation,
  KIT_API_REMINDER,
  parseStoryboard,
  type Storyboard,
} from "./prompts";
import { assertSupportedNarrationLanguage } from "./tts";
import { createWavFile, stripMarkdownFence, truncateWords } from "./utils";

function assert(condition: unknown, message: string): asserts condition {
  if (!condition) {
    throw new Error(message);
  }
}

const sampleStoryboardJson = `{
  "title": "Why slopes become derivatives",
  "explanation": "A short visual lesson about slope.",
  "styleContract": {
    "background": "#0E1116",
    "primary": "#58C4DD",
    "secondary": "#83C167",
    "accent": "#FFFF00",
    "visualMotif": "A moving tangent on a curve"
  },
  "scenes": [
    {
      "sceneNumber": 1,
      "purpose": "Pose the slope puzzle",
      "visualSpec": "Show a curve and a secant that shortens.",
      "narration": "Watch the chord shrink toward a single point."
    },
    {
      "sceneNumber": 2,
      "purpose": "Reveal the tangent",
      "visualSpec": "Morph the secant into a tangent line.",
      "narration": "That limiting line is the tangent."
    },
    {
      "sceneNumber": 3,
      "purpose": "Connect to the formula",
      "visualSpec": "Place the difference quotient beside the picture.",
      "narration": "The same idea is the difference quotient."
    },
    {
      "sceneNumber": 4,
      "purpose": "Test on a new curve",
      "visualSpec": "Repeat the construction on a sine graph.",
      "narration": "Try the same move on a different curve."
    },
    {
      "sceneNumber": 5,
      "purpose": "Name the derivative",
      "visualSpec": "Label the tangent slope as f prime of x.",
      "narration": "That slope function is the derivative."
    },
    {
      "sceneNumber": 6,
      "purpose": "Apply it once more",
      "visualSpec": "Evaluate the derivative at a marked x value.",
      "narration": "Read the slope at one concrete point."
    }
  ]
}`;

function run(): void {
  const fenced = parseStoryboard("```json\n" + sampleStoryboardJson + "\n```");
  assert(fenced.scenes.length === 6, "expected 6 scenes");
  assert(fenced.title.includes("slopes"), "title parsed");

  let threw = false;
  try {
    parseStoryboard("{not json");
  } catch {
    threw = true;
  }
  assert(threw, "invalid JSON should throw");

  threw = false;
  try {
    parseStoryboard(JSON.stringify({ title: "x", scenes: [{ purpose: "a" }] }));
  } catch {
    threw = true;
  }
  assert(threw, "too few scenes should throw");

  const fiveScenes = {
    title: "too short",
    scenes: Array.from({ length: 5 }, (_, index) => ({
      purpose: `beat ${index + 1}`,
      visualSpec: `visual ${index + 1}`,
      narration: `narration ${index + 1}`,
    })),
  };
  threw = false;
  try {
    parseStoryboard(JSON.stringify(fiveScenes));
  } catch (error) {
    threw = true;
    assert(
      error instanceof Error && /fewer than six/i.test(error.message),
      "5-scene storyboard should be rejected for count"
    );
  }
  assert(threw, "storyboard with 5 scenes should be rejected");

  const planner = buildPlannerPrompt("Explain derivatives visually");
  assert(planner.includes("560-720 words"), "planner keeps duration contract");
  assert(planner.includes("7-10 scenes"), "planner keeps scene count");

  const storyboard: Storyboard = fenced;
  const coder = buildSceneCoderPrompt({
    storyboard,
    scene: storyboard.scenes[0],
    sceneName: "Scene1",
    audioDuration: 32.5,
  });
  assert(coder.includes("from bytelearn_kit import *"), "coder teaches kit import");
  assert(coder.includes("class Scene1"), "coder requires Scene1");
  assert(coder.includes("TimedScene"), "coder requires TimedScene");
  assert(coder.includes("AUDIO_DURATION = 32.500"), "coder pins audio duration");
  assert(coder.includes("def build(self)"), "coder uses build()");
  assert(coder.includes("self.beat"), "coder uses beat");
  assert(coder.includes("self.sustain"), "coder uses sustain");
  assert(coder.includes("heading("), "coder uses heading helper");
  assert(!coder.includes("elapsed = 0.0"), "coder no longer teaches manual elapsed math");

  const prose = `from bytelearn_kit import *
class Scene1(TimedScene):
    AUDIO_DURATION = 10
    def build(self):
        self.beat(Write(Text("This long sentence should be rejected as on-screen narration prose")))
        Paragraph("also banned")
`;
  const violations = findNarrationTextViolations(prose);
  assert(violations.some((item) => item.call === "Text"), "flags long Text()");
  assert(violations.some((item) => item.call === "Paragraph"), "flags Paragraph()");

  const clean = `from bytelearn_kit import *
class Scene1(TimedScene):
    AUDIO_DURATION = 10
    def build(self):
        title = heading("Slope as limit")
        self.beat(FadeIn(title), run_time=1.0)
`;
  assert(findNarrationTextViolations(clean).length === 0, "short heading is allowed");

  const missingClass = `from bytelearn_kit import *

def build(self):
    title = heading("No class here")
`;
  const missingClassError = findSceneContractError("Scene1", missingClass);
  assert(missingClassError, "coder output missing class is a failed scene");
  assert(
    missingClassError.includes("class Scene1(TimedScene)") && missingClassError.includes("build(self)"),
    "missing-class error names the TimedScene contract"
  );

  const missingBuild = `from bytelearn_kit import *

class Scene1(TimedScene):
    AUDIO_DURATION = 10
`;
  assert(findSceneContractError("Scene1", missingBuild), "coder output missing def build is a failed scene");
  assert(findSceneContractError("Scene1", clean) === null, "valid class and build pass the contract");

  const repair = buildSceneRepairPrompt({
    sceneName: "Scene1",
    code: prose,
    audioDuration: 32.5,
    error: "NameError: name 'foo' is not defined",
    violations,
  });
  assert(repair.includes("NameError"), "repair includes validate error");
  assert(repair.includes("ON-SCREEN TEXT VIOLATIONS"), "repair merges text violations");
  assert(repair.includes("from bytelearn_kit import *"), "repair reminds kit API");
  assert(repair.includes("build(self)"), "repair reminds build()");

  const fallback = buildFallbackScene({
    sceneName: "Scene2",
    scene: storyboard.scenes[1],
    audioDuration: 28.125,
  });
  assert(fallback.includes("from bytelearn_kit import *"), "fallback uses kit");
  assert(fallback.includes("class Scene2(TimedScene)"), "fallback TimedScene subclass");
  assert(fallback.includes("AUDIO_DURATION = 28.125"), "fallback pins duration");
  assert(fallback.includes("def build(self):"), "fallback implements build");
  assert(fallback.includes("heading("), "fallback uses heading");
  assert(!fallback.includes("MathTex"), "fallback avoids LaTeX");
  const headingWords = truncateWords(storyboard.scenes[1].purpose, 6);
  assert(fallback.includes(JSON.stringify(headingWords)), "fallback heading is 6-word purpose");

  const wav = createWavFile(Buffer.alloc(48), 24_000, 1, 16);
  assert(wav.length === 92, "WAV header plus payload");
  assert(wav.subarray(0, 4).toString() === "RIFF", "WAV starts with RIFF");

  assert(stripMarkdownFence("```python\nprint(1)\n```") === "print(1)", "strips python fence");

  const dbSource = readFileSync(path.join(__dirname, "db.ts"), "utf8");
  assert(dbSource.includes('stage: "queued"'), "db.ts mentions stage queued");
  assert(
    /QUEUED_CLAIM_WHERE\s*=\s*\{[\s\S]*?status:\s*"QUEUED"[\s\S]*?stage:\s*"queued"/.test(dbSource),
    "claim filter constant includes status QUEUED and stage queued"
  );
  assert(
    /findFirst\(\{[\s\S]*?where:\s*QUEUED_CLAIM_WHERE/.test(dbSource),
    "claimOldestQueuedJob findFirst uses QUEUED_CLAIM_WHERE"
  );
  assert(
    /updateMany\(\{[\s\S]*?where:\s*\{ id: oldest\.id, \.\.\.QUEUED_CLAIM_WHERE \}/.test(dbSource),
    "claimOldestQueuedJob updateMany includes QUEUED_CLAIM_WHERE"
  );
  assert(
    /requeueJob[\s\S]*?status:\s*"QUEUED",\s*stage:\s*"queued"/.test(dbSource),
    "requeueJob sets stage queued"
  );

  const pipelineSource = readFileSync(path.join(__dirname, "pipeline.ts"), "utf8");
  const languageGuardPos = pipelineSource.indexOf(
    "assertSupportedNarrationLanguage(prompt.language"
  );
  const planPos = pipelineSource.indexOf("await planStoryboard(prompt)");
  assert(languageGuardPos !== -1, "pipeline calls language guard");
  assert(planPos !== -1, "pipeline calls planStoryboard");
  assert(languageGuardPos < planPos, "non-English job fails before planning");

  assertSupportedNarrationLanguage("english");
  threw = false;
  try {
    assertSupportedNarrationLanguage("hindi");
  } catch (error) {
    threw = true;
    assert(
      error instanceof Error &&
        error.message ===
          'Deepgram Aura TTS does not currently support the selected "hindi" narration language.',
      "unsupported language uses the TTS error message"
    );
  }
  assert(threw, "non-English language should throw");

  const allowedImports = [
    "manim",
    "bytelearn_kit",
    "numpy",
    "math",
    "random",
    "itertools",
    "functools",
    "colorsys",
    "typing",
  ];
  for (const name of allowedImports) {
    assert(KIT_API_REMINDER.includes(name), `KIT_API_REMINDER allows ${name}`);
  }
  for (const call of [
    "eval",
    "exec",
    "compile",
    "open",
    "__import__",
    "input",
    "breakpoint",
    "globals",
    "locals",
    "vars",
    "getattr",
    "setattr",
    "delattr",
  ]) {
    assert(KIT_API_REMINDER.includes(call), `KIT_API_REMINDER forbids ${call}`);
  }
  assert(KIT_API_REMINDER.includes("relative imports"), "KIT_API_REMINDER forbids relative imports");
  assert(KIT_API_REMINDER.includes("__init__"), "KIT_API_REMINDER allows __init__");
  assert(coder.includes("RENDERER AST RULES"), "coder prompt includes renderer AST rules");
  assert(repair.includes("RENDERER AST RULES"), "repair prompt includes renderer AST rules");

  const explanation = formatScriptExplanation(storyboard);
  assert(
    explanation ===
      [
        storyboard.explanation,
        "",
        ...storyboard.scenes.map((scene, index) => `[Scene ${index + 1}] ${scene.purpose}`),
      ].join("\n"),
    "script explanation is summary plus [Scene N] purpose lines"
  );
  assert(explanation.includes("[Scene 1] Pose the slope puzzle"), "scene 1 marker");
  assert(explanation.includes("[Scene 6] Apply it once more"), "scene 6 marker");

  console.log("dry-run: all checks passed");
}

run();
