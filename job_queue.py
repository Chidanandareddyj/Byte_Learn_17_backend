"""File-backed job queue. Completed/failed records are kept for 24 hours."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

QUEUE_DIR = Path(os.getenv("JOB_QUEUE_DIR", "job_queue"))
QUEUE_DIR.mkdir(parents=True, exist_ok=True)

_LOCK = threading.Lock()
COMPLETED_TTL_SECONDS = 24 * 3600
JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def _job_path(job_id: str) -> Path | None:
    if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id):
        return None
    return QUEUE_DIR / f"{job_id}.json"


def _iter_job_files():
    for job_file in QUEUE_DIR.glob("*.json"):
        if JOB_ID_RE.fullmatch(job_file.stem):
            yield job_file


def _read_job_unlocked(job_id: str) -> dict[str, Any] | None:
    path = _job_path(job_id)
    if path is None or not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as error:
        print(f"[QUEUE] Failed to read {path}: {error}")
        return None


def _write_job_unlocked(data: dict[str, Any]) -> None:
    path = _job_path(data["job_id"])
    if path is None:
        raise ValueError("invalid job_id")
    tmp_path = path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(data), encoding="utf-8")
    tmp_path.replace(path)


def save_job(job_id: str, payload: dict[str, Any]) -> None:
    if _job_path(job_id) is None:
        raise ValueError("invalid job_id")
    now = time.time()
    scenes = [
        {"scene_name": scene.get("scene_name", ""), "used_fallback": False}
        for scene in payload.get("scenes", [])
    ]
    with _LOCK:
        _write_job_unlocked(
            {
                "job_id": job_id,
                "status": "queued",
                "payload": payload,
                "video_url": None,
                "error": None,
                "scenes": scenes,
                "created_at": now,
                "updated_at": now,
                "finished_at": None,
            }
        )


def update_job(job_id: str, **kwargs: Any) -> None:
    if _job_path(job_id) is None:
        return
    with _LOCK:
        data = _read_job_unlocked(job_id)
        if data is None:
            return
        data.update(kwargs)
        data["updated_at"] = time.time()
        if kwargs.get("status") in {"completed", "failed"}:
            data["finished_at"] = data["updated_at"]
        _write_job_unlocked(data)


def get_job(job_id: str) -> dict[str, Any] | None:
    if _job_path(job_id) is None:
        return None
    with _LOCK:
        return _read_job_unlocked(job_id)


def get_pending_jobs() -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    with _LOCK:
        for job_file in _iter_job_files():
            try:
                data = json.loads(job_file.read_text(encoding="utf-8"))
            except Exception as error:
                print(f"[QUEUE] Error reading job file {job_file}: {error}")
                continue
            if data.get("status") in {"queued", "processing"}:
                jobs.append(data)
    jobs.sort(key=lambda item: item.get("created_at") or 0)
    return jobs


def count_status(status: str) -> int:
    count = 0
    with _LOCK:
        for job_file in _iter_job_files():
            try:
                data = json.loads(job_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            if data.get("status") == status:
                count += 1
    return count


def get_processing_id() -> str | None:
    with _LOCK:
        for job_file in _iter_job_files():
            try:
                data = json.loads(job_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            if data.get("status") == "processing":
                job_id = data.get("job_id")
                if isinstance(job_id, str) and JOB_ID_RE.fullmatch(job_id):
                    return job_id
    return None


def cleanup_old_jobs(max_age_seconds: int = COMPLETED_TTL_SECONDS) -> int:
    now = time.time()
    deleted = 0
    with _LOCK:
        for job_file in _iter_job_files():
            try:
                data = json.loads(job_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            if data.get("status") not in {"completed", "failed"}:
                continue
            finished = data.get("finished_at") or data.get("updated_at") or job_file.stat().st_mtime
            if now - float(finished) > max_age_seconds:
                job_file.unlink(missing_ok=True)
                deleted += 1
    if deleted:
        print(f"[QUEUE] Removed {deleted} completed/failed job file(s) older than 24h")
    return deleted
