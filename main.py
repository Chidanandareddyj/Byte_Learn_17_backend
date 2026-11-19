import ast
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from uuid import uuid4

import requests
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from imageio_ffmpeg import get_ffmpeg_exe
from pydantic import BaseModel, Field, field_validator, model_validator

import job_queue

load_dotenv()

BACKEND_ROOT = Path(__file__).resolve().parent
QUALITY_FLAGS = {"low": "-ql", "medium": "-qm", "high": "-qh"}
QUALITY_FOLDERS = {"low": "480p15", "medium": "720p30", "high": "1080p60"}
SCENE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
OUTPUT_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
ALLOWED_IMPORT_ROOTS = (
    "manim",
    "bytelearn_kit",
    "numpy",
    "math",
    "random",
    "itertools",
    "functools",
    "colorsys",
    "typing",
)
FORBIDDEN_CALLS = {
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
}
AUDIO_MAX_BYTES = 50 * 1024 * 1024
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_BOX_RE = re.compile(r"[\u2500-\u257F\u2580-\u259F]+")

_job_fifo: queue.Queue[str] = queue.Queue()
_supabase = None


def get_supabase():
    global _supabase
    if _supabase is None:
        url = os.getenv("SUPABASE_URL")
        key = os.getenv("SUPABASE_KEY")
        if not url or not key:
            raise RuntimeError("SUPABASE_URL and SUPABASE_KEY are required for render uploads")
        from supabase import create_client

        _supabase = create_client(url, key)
    return _supabase


def resolve_ffmpeg_executable() -> str:
    configured_path = os.getenv("FFMPEG_BINARY")
    if configured_path:
        resolved_path = shutil.which(configured_path)
        if resolved_path:
            return resolved_path
        if Path(configured_path).is_file():
            return configured_path

    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg

    bundled_ffmpeg = get_ffmpeg_exe()
    if bundled_ffmpeg and Path(bundled_ffmpeg).is_file():
        return bundled_ffmpeg

    raise RuntimeError(
        "FFmpeg executable was not found. Install FFmpeg or set FFMPEG_BINARY."
    )


def clip_process_output(*chunks: str | None) -> str:
    text = "\n".join(chunk for chunk in chunks if chunk)
    text = _ANSI_RE.sub("", text)
    text = _BOX_RE.sub("", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text[-6000:]


def _import_root(module_name: str | None) -> str | None:
    if not module_name:
        return None
    return module_name.split(".", 1)[0]


def _call_identifier(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def check_script_safety(script_code: str) -> str | None:
    """Return an actionable error if the scene script is unsafe or invalid."""
    try:
        tree = ast.parse(script_code)
    except SyntaxError as error:
        location = f" (line {error.lineno})" if error.lineno else ""
        return f"Syntax error: {error.msg}{location}"

    allowed = ", ".join(ALLOWED_IMPORT_ROOTS)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = _import_root(alias.name)
                if root not in ALLOWED_IMPORT_ROOTS:
                    return (
                        f"Import of '{root}' is not allowed; only {allowed} may be imported"
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level and not node.module:
                return "Relative imports are not allowed"
            root = _import_root(node.module)
            if root not in ALLOWED_IMPORT_ROOTS:
                name = root or "."
                return (
                    f"Import of '{name}' is not allowed; only {allowed} may be imported"
                )
        elif isinstance(node, ast.Call):
            name = _call_identifier(node.func)
            if name in FORBIDDEN_CALLS:
                return f"Call to '{name}' is not allowed"
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__") and node.attr != "__init__":
                return f"Attribute '{node.attr}' is not allowed"
    return None


def manim_env() -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(BACKEND_ROOT) + (os.pathsep + existing if existing else "")
    return env


def validate_one_scene(scene_name: str, script_code: str) -> dict:
    safety_error = check_script_safety(script_code)
    if safety_error:
        return {
            "scene_name": scene_name,
            "ok": False,
            "error": safety_error,
        }

    try:
        with tempfile.TemporaryDirectory(prefix="bytelearn-validate-") as tmp:
            tmp_path = Path(tmp)
            script_path = tmp_path / f"{scene_name}.py"
            script_path.write_text(script_code, encoding="utf-8")
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "manim",
                    "render",
                    "--dry_run",
                    "--disable_caching",
                    str(script_path),
                    scene_name,
                ],
                cwd=str(tmp_path),
                env=manim_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
            )
            if result.returncode == 0:
                return {"scene_name": scene_name, "ok": True, "error": None}
            return {
                "scene_name": scene_name,
                "ok": False,
                "error": clip_process_output(result.stderr, result.stdout) or "Manim dry-run failed",
            }
    except subprocess.TimeoutExpired:
        return {
            "scene_name": scene_name,
            "ok": False,
            "error": f"{scene_name} exceeded the 180 second validate timeout.",
        }
    except Exception as error:
        return {"scene_name": scene_name, "ok": False, "error": str(error)[-6000:]}


def validate_scenes(scenes: list[dict]) -> list[dict]:
    if not scenes:
        return []
    workers = max(1, int(os.getenv("VALIDATE_WORKERS", "3")))
    ordered: list[dict | None] = [None] * len(scenes)
    with ThreadPoolExecutor(max_workers=min(workers, len(scenes))) as executor:
        future_map = {
            executor.submit(
                validate_one_scene,
                scene["scene_name"],
                scene["script_code"],
            ): index
            for index, scene in enumerate(scenes)
        }
        for future in as_completed(future_map):
            ordered[future_map[future]] = future.result()
    return [item if item is not None else {"scene_name": "", "ok": False, "error": "missing result"} for item in ordered]


def find_scene_video(media_dir: Path, script_path: Path, scene_name: str, quality: str) -> Path:
    output = (
        media_dir
        / "videos"
        / script_path.stem
        / QUALITY_FOLDERS.get(quality, "720p30")
        / f"{scene_name}.mp4"
    )
    if not output.exists():
        raise RuntimeError(f"Manim succeeded but did not produce {output}")
    return output


def render_manim_script(
    script_code: str,
    scene_name: str,
    quality: str,
    scene_dir: Path,
) -> Path:
    media_dir = scene_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    script_path = scene_dir / f"{scene_name}.py"
    script_path.write_text(script_code, encoding="utf-8")
    flag = QUALITY_FLAGS.get(quality, "-qm")
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "manim",
                flag,
                "--disable_caching",
                "--media_dir",
                str(media_dir),
                str(script_path),
                scene_name,
            ],
            cwd=str(scene_dir),
            env=manim_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"{scene_name} exceeded the 300 second render timeout.") from error
    if result.returncode != 0:
        raise RuntimeError(clip_process_output(result.stderr, result.stdout) or "Manim render failed")
    return find_scene_video(media_dir, script_path, scene_name, quality)


def download_audio(audio_url: str, audio_path: Path) -> None:
    with requests.get(audio_url, stream=True, timeout=60) as audio_response:
        audio_response.raise_for_status()
        content_length = audio_response.headers.get("Content-Length")
        if content_length and int(content_length) > AUDIO_MAX_BYTES:
            raise RuntimeError("Audio download exceeded 50 MB limit")
        total = 0
        with audio_path.open("wb") as handle:
            for chunk in audio_response.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > AUDIO_MAX_BYTES:
                    raise RuntimeError("Audio download exceeded 50 MB limit")
                handle.write(chunk)


def mux_video_audio(
    rendered_path: Path,
    audio_url: str,
    audio_duration: float,
    muxed_path: Path,
) -> None:
    suffix = audio_url.split("?")[0].rsplit(".", 1)[-1].lower()
    if suffix not in {"mp3", "wav", "m4a", "aac", "ogg"}:
        suffix = "wav"
    audio_path = muxed_path.parent / f"narration.{suffix}"
    download_audio(audio_url, audio_path)

    duration = max(0.2, float(audio_duration))
    ffmpeg_result = subprocess.run(
        [
            resolve_ffmpeg_executable(),
            "-y",
            "-i",
            str(rendered_path),
            "-i",
            str(audio_path),
            "-filter_complex",
            (
                f"[0:v]tpad=stop_mode=clone:stop_duration={duration:.3f},"
                f"trim=duration={duration:.3f},setpts=PTS-STARTPTS[v];"
                f"[1:a]apad,atrim=duration={duration:.3f},asetpts=PTS-STARTPTS[a]"
            ),
            "-map",
            "[v]",
            "-map",
            "[a]",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            str(muxed_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    if ffmpeg_result.returncode != 0:
        raise RuntimeError(
            json.dumps(
                {
                    "stage": "mux",
                    "stderr": clip_process_output(ffmpeg_result.stderr, ffmpeg_result.stdout),
                }
            )
        )


def render_and_mux_scene(scene: dict, quality: str, workspace: Path) -> dict:
    scene_name = scene["scene_name"]
    scene_dir = workspace / scene_name
    scene_dir.mkdir(parents=True, exist_ok=True)
    used_fallback = False
    primary_error: str | None = None
    rendered_path: Path | None = None

    safety_error = check_script_safety(scene["script_code"])
    if safety_error:
        primary_error = safety_error
    else:
        try:
            rendered_path = render_manim_script(
                scene["script_code"], scene_name, quality, scene_dir
            )
        except Exception as error:
            primary_error = str(error)

    if rendered_path is None:
        fallback_code = scene.get("fallback_code")
        if not fallback_code:
            raise RuntimeError(primary_error or f"{scene_name} failed with no fallback")
        fallback_error = check_script_safety(fallback_code)
        if fallback_error:
            raise RuntimeError(
                f"{scene_name} primary failed ({primary_error}); "
                f"fallback rejected: {fallback_error}"
            )
        used_fallback = True
        print(f"[RENDER] {scene_name} falling back after: {primary_error}")
        rendered_path = render_manim_script(fallback_code, scene_name, quality, scene_dir)

    muxed_path = scene_dir / f"{scene_name}-muxed.mp4"
    mux_video_audio(rendered_path, scene["audio_url"], scene["audio_duration"], muxed_path)
    return {
        "scene_name": scene_name,
        "path": muxed_path,
        "used_fallback": used_fallback,
    }


def public_url_from_supabase(public_url) -> str | None:
    public_data = getattr(public_url, "data", public_url)
    if isinstance(public_data, dict):
        return (
            public_data.get("publicUrl")
            or public_data.get("public_url")
            or public_data.get("signedUrl")
        )
    return str(public_data) if public_data else None


def upload_final_video(final_path: Path, bucket_name: str, file_name: str) -> str:
    client = get_supabase()
    try:
        with final_path.open("rb") as final_file:
            upload_result = client.storage.from_(bucket_name).upload(
                file_name,
                final_file,
                {"content-type": "video/mp4", "upsert": "true"},
            )
    except Exception as error:
        raise RuntimeError(f"Final video upload failed: {error}") from error

    status = getattr(upload_result, "status_code", None)
    if status is not None and not (200 <= int(status) < 300):
        raise RuntimeError(f"Final video upload failed with status {status}")

    final_url = public_url_from_supabase(client.storage.from_(bucket_name).get_public_url(file_name))
    if not final_url:
        raise RuntimeError("Could not obtain final video URL")
    return final_url


def assert_path_in_workspace(path: Path, workspace: Path) -> Path:
    workspace_root = workspace.resolve()
    resolved = path.resolve()
    if not resolved.is_relative_to(workspace_root):
        raise RuntimeError(f"Path escaped workspace: {resolved}")
    return resolved


def remux_faststart(source: Path, destination: Path) -> None:
    result = subprocess.run(
        [
            resolve_ffmpeg_executable(),
            "-y",
            "-i",
            str(source),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(destination),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Final remux failed: {clip_process_output(result.stderr, result.stdout)}"
        )


def concat_scene_videos(results: list[dict], workspace: Path, output_name: str) -> Path:
    final_path = assert_path_in_workspace(workspace / f"{output_name}.mp4", workspace)
    if len(results) == 1:
        remux_faststart(results[0]["path"], final_path)
        return final_path

    concat_list = workspace / "concat.txt"
    concat_list.write_text(
        "".join(f"file '{result['path'].resolve().as_posix()}'\n" for result in results),
        encoding="utf-8",
    )
    concat_result = subprocess.run(
        [
            resolve_ffmpeg_executable(),
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(final_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    if concat_result.returncode != 0:
        raise RuntimeError(f"Final concat failed: {clip_process_output(concat_result.stderr, concat_result.stdout)}")
    return final_path


def process_render_job(job_id: str) -> None:
    job = job_queue.get_job(job_id)
    if not job:
        return
    payload = job.get("payload") or {}
    job_queue.update_job(job_id, status="processing")
    workspace = Path(tempfile.mkdtemp(prefix=f"bytelearn-{job_id}-"))
    try:
        scenes = payload.get("scenes") or []
        if not scenes:
            raise RuntimeError("Render request contained no scenes")
        quality = payload.get("quality") or "medium"
        output_name = payload.get("output_name") or f"final_{job_id}"
        bucket_name = payload.get("bucket_name") or "muxvideos"
        workers = min(len(scenes), max(1, int(os.getenv("MAX_RENDER_WORKERS", "3"))))
        ordered_results: list[dict | None] = [None] * len(scenes)
        scene_errors: list[dict] = []

        with ThreadPoolExecutor(max_workers=workers) as executor:
            future_map = {
                executor.submit(render_and_mux_scene, scene, quality, workspace): index
                for index, scene in enumerate(scenes)
            }
            for future in as_completed(future_map):
                index = future_map[future]
                try:
                    ordered_results[index] = future.result()
                except Exception as error:
                    scene_errors.append(
                        {"scene": scenes[index]["scene_name"], "error": str(error)}
                    )

        if scene_errors:
            raise RuntimeError(json.dumps({"sceneErrors": scene_errors}))

        results = [result for result in ordered_results if result is not None]
        final_path = concat_scene_videos(results, workspace, output_name)
        file_name = f"{output_name}.mp4"
        final_url = upload_final_video(final_path, bucket_name, file_name)
        scene_meta = [
            {"scene_name": result["scene_name"], "used_fallback": result["used_fallback"]}
            for result in results
        ]
        job_queue.update_job(
            job_id,
            status="completed",
            video_url=final_url,
            error=None,
            scenes=scene_meta,
        )
        print(f"[RENDER] Job {job_id} completed: {final_url}")
    except Exception as error:
        job_queue.update_job(job_id, status="failed", error=str(error)[-8000:], video_url=None)
        print(f"[RENDER] Job {job_id} failed: {error}")
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def job_worker_loop() -> None:
    while True:
        job_id = _job_fifo.get()
        try:
            process_render_job(job_id)
        except Exception as error:
            print(f"[RENDER] Worker crashed on {job_id}: {error}")
            try:
                job_queue.update_job(job_id, status="failed", error=str(error)[-8000:])
            except Exception:
                pass
        finally:
            _job_fifo.task_done()


def recover_jobs() -> None:
    pending = job_queue.get_pending_jobs()
    for job in pending:
        job_id = job["job_id"]
        if job.get("status") == "processing":
            job_queue.update_job(job_id, status="queued")
        _job_fifo.put(job_id)
        print(f"[QUEUE] Re-enqueued {job_id}")


def cleanup_loop() -> None:
    while True:
        time.sleep(3600)
        try:
            job_queue.cleanup_old_jobs()
        except Exception as error:
            print(f"[CLEANUP] {error}")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    job_queue.cleanup_old_jobs()
    threading.Thread(target=job_worker_loop, name="render-worker", daemon=True).start()
    threading.Thread(target=cleanup_loop, name="job-cleanup", daemon=True).start()
    recover_jobs()
    yield


app = FastAPI(
    title="ByteLearn Renderer",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.middleware("http")
async def require_internal_secret(request: Request, call_next):
    secret = os.getenv("RENDERER_SECRET")
    if secret and request.url.path != "/health":
        provided = request.headers.get("X-Internal-Secret")
        if provided != secret:
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
    return await call_next(request)


def require_scene_name(value: str) -> str:
    if not SCENE_NAME_RE.fullmatch(value):
        raise ValueError("scene_name must match ^[A-Za-z_][A-Za-z0-9_]{0,63}$")
    return value


def reject_duplicate_scene_names(scenes: list) -> None:
    seen: set[str] = set()
    for scene in scenes:
        name = scene.scene_name
        if name in seen:
            raise ValueError(f"duplicate scene_name: {name}")
        seen.add(name)


class ValidateScene(BaseModel):
    scene_name: str
    script_code: str

    @field_validator("scene_name")
    @classmethod
    def validate_scene_name_field(cls, value: str) -> str:
        return require_scene_name(value)


class ValidateRequest(BaseModel):
    scenes: list[ValidateScene]

    @model_validator(mode="after")
    def unique_scene_names(self):
        reject_duplicate_scene_names(self.scenes)
        return self


class RenderScene(BaseModel):
    scene_name: str
    script_code: str
    fallback_code: str | None = None
    audio_url: str
    audio_duration: float

    @field_validator("scene_name")
    @classmethod
    def validate_scene_name_field(cls, value: str) -> str:
        return require_scene_name(value)


class RenderJobRequest(BaseModel):
    scenes: list[RenderScene] = Field(min_length=1)
    quality: Literal["low", "medium", "high"] = "medium"
    output_name: str
    bucket_name: str = "muxvideos"

    @field_validator("output_name")
    @classmethod
    def validate_output_name_field(cls, value: str) -> str:
        if not OUTPUT_NAME_RE.fullmatch(value):
            raise ValueError("output_name must match ^[A-Za-z0-9_-]{1,100}$")
        return value

    @model_validator(mode="after")
    def unique_scene_names(self):
        reject_duplicate_scene_names(self.scenes)
        return self


def not_found_job(job_id: str) -> dict:
    return {
        "job_id": job_id,
        "status": "not_found",
        "video_url": None,
        "error": None,
        "scenes": [],
    }


@app.get("/health")
def health_check():
    return {
        "status": "ok",
        "queued": job_queue.count_status("queued"),
        "processing": job_queue.get_processing_id(),
    }


@app.post("/validate")
def validate_endpoint(request: ValidateRequest):
    results = validate_scenes([scene.model_dump() for scene in request.scenes])
    return {"results": results}


@app.post("/render")
def render_endpoint(request: RenderJobRequest):
    job_id = uuid4().hex
    job_queue.save_job(job_id, request.model_dump())
    _job_fifo.put(job_id)
    return {"job_id": job_id, "status": "queued"}


@app.get("/jobs/{job_id}")
def get_job_status(job_id: str):
    if not JOB_ID_RE.fullmatch(job_id):
        return not_found_job(job_id)
    job = job_queue.get_job(job_id)
    if job is None:
        return not_found_job(job_id)
    return {
        "job_id": job.get("job_id", job_id),
        "status": job.get("status", "not_found"),
        "video_url": job.get("video_url"),
        "error": job.get("error"),
        "scenes": job.get("scenes") or [],
    }


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
