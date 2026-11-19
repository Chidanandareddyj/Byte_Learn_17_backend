import { createClient, type SupabaseClient } from "@supabase/supabase-js";

import type { Storyboard, StoryboardScene } from "./prompts";
import { createWavFile, envNumber, firstEnv, mapWithConcurrency } from "./utils";

const DEFAULT_DEEPGRAM_VOICE = "aura-2-thalia-en";
const DEFAULT_TEST_AUDIO_URL =
  "https://geruuvhlyduaoelpwqbj.supabase.co/storage/v1/object/public/audio/1761579733647-c21w24i.mp3";

let supabaseClient: SupabaseClient | null = null;

function getSupabaseClient(): SupabaseClient {
  if (!supabaseClient) {
    const url = firstEnv("SUPABASE_URL", "NEXT_PUBLIC_SUPABASE_URL");
    const serviceKey = firstEnv("SUPABASE_KEY", "SUPABASE_SERVICE_ROLE_KEY");
    if (!url || !serviceKey) {
      throw new Error("Supabase environment variables are not configured.");
    }
    supabaseClient = createClient(url, serviceKey);
  }
  return supabaseClient;
}

function splitTextForDeepgram(text: string, maxCharacters = 1_900): string[] {
  const normalized = text.trim().replace(/\s+/g, " ");
  if (!normalized) {
    return [];
  }

  const sentences = normalized.match(/[^.!?]+(?:[.!?]+["')\]]*|$)/g) ?? [normalized];
  const chunks: string[] = [];
  let current = "";

  const appendPiece = (piece: string) => {
    const candidate = current ? `${current} ${piece}` : piece;
    if (candidate.length <= maxCharacters) {
      current = candidate;
      return;
    }

    if (current) {
      chunks.push(current);
      current = "";
    }

    if (piece.length <= maxCharacters) {
      current = piece;
      return;
    }

    const words = piece.split(/\s+/);
    for (const word of words) {
      if (word.length > maxCharacters) {
        if (current) {
          chunks.push(current);
          current = "";
        }
        for (let index = 0; index < word.length; index += maxCharacters) {
          chunks.push(word.slice(index, index + maxCharacters));
        }
        continue;
      }

      const wordCandidate = current ? `${current} ${word}` : word;
      if (wordCandidate.length > maxCharacters) {
        chunks.push(current);
        current = word;
      } else {
        current = wordCandidate;
      }
    }
  };

  for (const sentence of sentences) {
    appendPiece(sentence.trim());
  }
  if (current) {
    chunks.push(current);
  }
  return chunks;
}

export async function generateSpeech(text: string): Promise<{ data: Buffer; mimeType: string }> {
  const apiKey = process.env.DEEPGRAM_API_KEY?.trim();
  if (!apiKey) {
    throw new Error("DEEPGRAM_API_KEY environment variable is not configured.");
  }

  const voice = process.env.DEEPGRAM_TTS_MODEL?.trim() || DEFAULT_DEEPGRAM_VOICE;
  const query = new URLSearchParams({
    model: voice,
    encoding: "linear16",
    container: "none",
    sample_rate: "24000",
  });
  const chunks = splitTextForDeepgram(text);
  if (chunks.length === 0) {
    throw new Error("Cannot generate speech from empty text.");
  }

  console.log(`[TTS] Splitting ${text.length} characters into ${chunks.length} Deepgram request(s)`);

  const pcmBuffers: Buffer[] = [];
  for (const [index, chunk] of chunks.entries()) {
    const response = await fetch(`https://api.deepgram.com/v1/speak?${query.toString()}`, {
      method: "POST",
      headers: {
        Authorization: `Token ${apiKey}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ text: chunk }),
    });

    if (!response.ok) {
      const detail = await response.text();
      throw new Error(
        `Deepgram TTS request ${index + 1}/${chunks.length} failed (${response.status}): ${
          detail || response.statusText
        }`
      );
    }

    const pcmData = Buffer.from(await response.arrayBuffer());
    if (pcmData.length === 0) {
      throw new Error(
        `Deepgram TTS returned empty audio for chunk ${index + 1}/${chunks.length}.`
      );
    }
    pcmBuffers.push(pcmData);
  }

  return {
    data: createWavFile(Buffer.concat(pcmBuffers), 24_000, 1, 16),
    mimeType: "audio/wav",
  };
}

async function uploadAudio(
  fileName: string,
  buffer: Buffer,
  contentType = "audio/wav"
): Promise<string> {
  const supabase = getSupabaseClient();
  const { error } = await supabase.storage.from("audio").upload(fileName, buffer, {
    contentType,
    upsert: true,
  });
  if (error) {
    throw new Error(`Failed to upload ${fileName}: ${error.message}`);
  }
  return supabase.storage.from("audio").getPublicUrl(fileName).data.publicUrl;
}

export type TimedSceneAudio = {
  scene: StoryboardScene;
  audioUrl: string;
  audioDuration: number;
  pcm: Buffer | null;
};

export function assertSupportedNarrationLanguage(language: string): void {
  if (language !== "english") {
    throw new Error(
      `Deepgram Aura TTS does not currently support the selected "${language}" narration language.`
    );
  }
}

export async function generateTimedSceneAudio(
  storyboard: Storyboard,
  scriptId: string,
  language: string
): Promise<{ scenes: TimedSceneAudio[]; aggregateUrl: string; usedTestAudio: boolean }> {
  assertSupportedNarrationLanguage(language);

  if (process.env.ENABLE_TTS !== "true") {
    const testAudioUrl = process.env.TEST_AUDIO_URL ?? DEFAULT_TEST_AUDIO_URL;
    return {
      scenes: storyboard.scenes.map((scene) => ({
        scene,
        audioUrl: testAudioUrl,
        audioDuration: Math.max(8, scene.narration.split(/\s+/).length / 2.5),
        pcm: null,
      })),
      aggregateUrl: testAudioUrl,
      usedTestAudio: true,
    };
  }

  const scenes = await mapWithConcurrency(
    storyboard.scenes,
    envNumber("TTS_CONCURRENCY", 2),
    async (scene) => {
      const { data } = await generateSpeech(scene.narration);
      const pcm = data.subarray(44);
      const audioDuration = pcm.length / (24_000 * 2);
      const audioUrl = await uploadAudio(`${scriptId}/scene-${scene.sceneNumber}.wav`, data);
      return { scene, audioUrl, audioDuration, pcm };
    }
  );

  const aggregateWav = createWavFile(
    Buffer.concat(scenes.map((item) => item.pcm as Buffer)),
    24_000,
    1,
    16
  );
  const aggregateUrl = await uploadAudio(`${scriptId}/complete.wav`, aggregateWav);
  return { scenes, aggregateUrl, usedTestAudio: false };
}
