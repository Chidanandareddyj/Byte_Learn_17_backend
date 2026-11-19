"""Renderer checks that do not need Supabase."""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from pathlib import Path

from bytelearn_kit import (
    CONTENT_TOP,
    FRAME_MARGIN,
    PALETTE,
    build_fallback_scene_code,
)
from main import (
    check_script_safety,
    get_job_status,
    manim_env,
    resolve_ffmpeg_executable,
    validate_scenes,
)
import job_queue

FALLBACK_DURATION = 5.0

SAMPLE_SCENE = r'''
from bytelearn_kit import *

class SampleTimed(TimedScene):
    AUDIO_DURATION = 4.0

    def build(self):
        title = heading("Sample Kit Scene Title Extra Words Dropped")
        dot = Dot(color=PALETTE["primary"])
        tag = label("origin point extra words ignored", dot, direction=DOWN)
        eq = safe_tex(r"e^{i\pi}+1=0", font_size=36)
        eq.next_to(dot, UP, buff=0.4)
        fit_in_frame(VGroup(dot, tag, eq), top=CONTENT_TOP)
        self.beat(FadeIn(title), FadeIn(dot), run_time=0.8)
        self.beat(FadeIn(tag), FadeIn(eq), run_time=0.8)
        self.sustain(dot.animate.shift(RIGHT * 0.5))
'''

BROKEN_SCENE = """
from bytelearn_kit import *

class BrokenScene(TimedScene):
    AUDIO_DURATION = 2.0

    def build(self):
        this_name_does_not_exist()
"""


def probe_duration(path: Path) -> float:
    result = subprocess.run(
        [resolve_ffmpeg_executable(), "-i", str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    match = re.search(r"Duration: (\d+):(\d+):(\d+\.\d+)", result.stderr)
    if not match:
        raise RuntimeError(f"Could not parse duration from ffmpeg:\n{result.stderr[-800:]}")
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def test_kit_imports() -> None:
    assert PALETTE["bg"] == "#0E1116"
    assert PALETTE["primary"] == "#58C4DD"
    assert CONTENT_TOP == 2.9
    assert FRAME_MARGIN == 0.3
    print("ok: kit import and constants")


def test_script_safety_ast() -> None:
    os_error = check_script_safety("import os\nx = 1\n")
    assert os_error and "os" in os_error, os_error

    subprocess_error = check_script_safety("from subprocess import run\n")
    assert subprocess_error and "subprocess" in subprocess_error, subprocess_error

    import_call_error = check_script_safety("__import__('os')\n")
    assert import_call_error and "__import__" in import_call_error, import_call_error

    dunder_error = check_script_safety("().__class__.__bases__\n")
    assert dunder_error and ("__class__" in dunder_error or "__bases__" in dunder_error), dunder_error

    assert check_script_safety(SAMPLE_SCENE) is None

    fallback = build_fallback_scene_code(
        "FallbackDemo",
        FALLBACK_DURATION,
        "Pythagorean Theorem extra words dropped",
        equation=r"a^2+b^2=c^2",
        labels=["a", "b", "c"],
    )
    assert check_script_safety(fallback) is None

    unlabeled = build_fallback_scene_code("FallbackNone", FALLBACK_DURATION, "Title")
    assert check_script_safety(unlabeled) is None
    print("ok: AST safety rejects unsafe scripts and accepts kit samples")


def _assert_422(response, needle: str | None = None) -> None:
    assert response.status_code == 422, (response.status_code, response.text)
    body = response.json()
    assert "detail" in body, body
    if needle:
        assert needle in str(body["detail"]), body


def test_identifier_validators() -> None:
    import os
    from fastapi.testclient import TestClient
    from main import app

    headers = {"X-Internal-Secret": os.getenv("RENDERER_SECRET", "")} if os.getenv("RENDERER_SECRET") else {}
    with TestClient(app, headers=headers) as client:
        _assert_422(
            client.post("/validate", json={"scenes": [{"scene_name": "../x", "script_code": "x=1"}]}),
            "scene_name",
        )
        _assert_422(
            client.post("/validate", json={"scenes": [{"scene_name": "a/b", "script_code": "x=1"}]}),
            "scene_name",
        )
        _assert_422(
            client.post(
                "/validate",
                json={
                    "scenes": [
                        {"scene_name": "DupScene", "script_code": "x=1"},
                        {"scene_name": "DupScene", "script_code": "y=1"},
                    ]
                },
            ),
            "duplicate",
        )

        render_base = {
            "script_code": "x=1",
            "audio_url": "http://example.com/a.mp3",
            "audio_duration": 1.0,
        }
        _assert_422(
            client.post(
                "/render",
                json={"scenes": [{"scene_name": "OkScene", **render_base}], "output_name": "../x"},
            ),
            "output_name",
        )
        _assert_422(
            client.post(
                "/render",
                json={"scenes": [{"scene_name": "OkScene", **render_base}], "output_name": "a/b"},
            ),
            "output_name",
        )
        _assert_422(
            client.post(
                "/render",
                json={
                    "scenes": [
                        {"scene_name": "DupScene", **render_base},
                        {"scene_name": "DupScene", **render_base},
                    ],
                    "output_name": "ok-name",
                },
            ),
            "duplicate",
        )

        for bad_id in ("not-a-valid-job-id", "XYZ", ".._x", "a.b"):
            response = client.get(f"/jobs/{bad_id}")
            assert response.status_code == 200, (bad_id, response.status_code, response.text)
            payload = response.json()
            assert payload["status"] == "not_found", payload
            assert payload["video_url"] is None
            assert payload["error"] is None
            assert payload["scenes"] == []

        malformed = client.post("/validate", content="{not json", headers={"content-type": "application/json"})
        _assert_422(malformed)

    for bad_id in ("../x", "a/b", "not-a-valid-job-id"):
        payload = get_job_status(bad_id)
        assert payload["status"] == "not_found", payload
        assert job_queue.get_job(bad_id) is None

    print("ok: scene_name/output_name/job_id validators")


def test_validate_sample() -> None:
    results = validate_scenes(
        [{"scene_name": "SampleTimed", "script_code": SAMPLE_SCENE}]
    )
    assert results[0]["ok"], results[0]["error"]
    print("ok: sample TimedScene validate")


def test_validate_fallback() -> None:
    code = build_fallback_scene_code(
        "FallbackDemo",
        FALLBACK_DURATION,
        "Pythagorean Theorem extra words dropped",
        equation=r"a^2+b^2=c^2",
        labels=["a", "b", "c"],
    )
    results = validate_scenes(
        [{"scene_name": "FallbackDemo", "script_code": code}]
    )
    assert results[0]["ok"], results[0]["error"]
    print("ok: build_fallback_scene_code validate")


def test_validate_broken() -> None:
    results = validate_scenes(
        [{"scene_name": "BrokenScene", "script_code": BROKEN_SCENE}]
    )
    assert results[0]["ok"] is False
    assert results[0]["error"]
    print("ok: broken scene returns error")


def test_full_render_fallback() -> None:
    code = build_fallback_scene_code(
        "FallbackRender",
        FALLBACK_DURATION,
        "Fallback Render",
        equation=r"a^2+b^2=c^2",
        labels=["a", "b"],
    )
    with tempfile.TemporaryDirectory(prefix="bytelearn-fallback-render-") as tmp:
        tmp_path = Path(tmp)
        script_path = tmp_path / "FallbackRender.py"
        script_path.write_text(code, encoding="utf-8")
        media_dir = tmp_path / "media"
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "manim",
                "-ql",
                "--disable_caching",
                "--media_dir",
                str(media_dir),
                str(script_path),
                "FallbackRender",
            ],
            cwd=str(tmp_path),
            env=manim_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        if result.returncode != 0:
            raise AssertionError(
                f"Fallback full render failed:\n{result.stderr[-4000:]}\n{result.stdout[-2000:]}"
            )
        video = media_dir / "videos" / "FallbackRender" / "480p15" / "FallbackRender.mp4"
        assert video.exists(), f"Missing rendered video at {video}"
        duration = probe_duration(video)
        delta = abs(duration - FALLBACK_DURATION)
        assert delta < 0.75, (
            f"Rendered duration {duration:.3f}s != AUDIO_DURATION {FALLBACK_DURATION:.3f}s"
        )
        print(f"ok: fallback full render duration={duration:.3f}s")


if __name__ == "__main__":
    test_kit_imports()
    test_script_safety_ast()
    test_identifier_validators()
    test_validate_sample()
    test_validate_fallback()
    test_validate_broken()
    test_full_render_fallback()
    print("all renderer tests passed")
