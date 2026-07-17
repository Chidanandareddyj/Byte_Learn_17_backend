import io
import json
import subprocess
import tempfile
import threading
import unittest
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from main import (
    RichRenderRequest,
    RichSceneRequest,
    render_and_mux_rich_scene,
)


def silent_wav(seconds: float = 4.0) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(24_000)
        wav.writeframes(b"\x00\x00" * int(24_000 * seconds))
    return output.getvalue()


def media_duration(path: Path) -> float:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return float(result.stdout.strip())


REPAIRED_SCENE = """from manim import *
import numpy as np

class RetryScene(Scene):
    def construct(self):
        self.camera.background_color = "#0E1116"
        equation = MathTex(r"a^2+b^2=c^2", color=BLUE)
        box = SurroundingRectangle(equation, color=YELLOW)
        self.play(Write(equation), run_time=1.0)
        self.play(Create(box), run_time=0.8)
        self.play(Circumscribe(equation), run_time=0.8)
        self.wait(1.4)
"""


class FixtureHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = silent_wav()
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path == "/fail":
            self.send_response(500)
            self.end_headers()
            return
        body = json.dumps({"scriptCode": REPAIRED_SCENE}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format, *_args):
        return


class RenderPipelineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def make_request(self, repair_path: str, max_repairs: int = 1) -> RichRenderRequest:
        return RichRenderRequest(
            scenes=[],
            quality="low",
            prompt_id="test",
            prompt_record_id="test",
            script_id="test",
            video_record_id="test",
            mux_record_id="test",
            callback_url="",
            repair_url=f"{self.base_url}{repair_path}",
            max_repair_attempts=max_repairs,
        )

    def test_broken_scene_is_repaired_and_muxed_to_audio_duration(self):
        scene = RichSceneRequest(
            scene_name="RetryScene",
            script_code="from manim import *\nclass RetryScene(Scene):\n this is invalid",
            audio_url=f"{self.base_url}/audio.wav",
            audio_duration=4.0,
            coder_agent_id="test-agent",
            narration="A visual proof of the Pythagorean theorem.",
            purpose="Repair a broken rich scene",
        )
        with tempfile.TemporaryDirectory() as temp:
            result = render_and_mux_rich_scene(
                scene, self.make_request("/repair"), Path(temp)
            )
            self.assertTrue(result["path"].exists())
            self.assertGreaterEqual(result["repairs"], 1)
            self.assertFalse(result["used_fallback"])
            self.assertAlmostEqual(media_duration(result["path"]), 4.0, delta=0.12)

    def test_failed_repair_uses_deterministic_fallback(self):
        scene = RichSceneRequest(
            scene_name="FallbackScene",
            script_code="not valid python",
            audio_url=f"{self.base_url}/audio.wav",
            audio_duration=4.0,
            coder_agent_id="test-agent",
            narration="This narration remains available even when generated code fails.",
            purpose="Fallback teaching card",
        )
        with tempfile.TemporaryDirectory() as temp:
            result = render_and_mux_rich_scene(
                scene, self.make_request("/fail"), Path(temp)
            )
            self.assertTrue(result["path"].exists())
            self.assertTrue(result["used_fallback"])


if __name__ == "__main__":
    unittest.main()
