"""Opt-in control API for one fixed workload. No command or file path inputs."""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from mac_system.api.dependencies import require_control_api_token
from mac_system.config import get_settings
from mac_system.core import manifest_jobs


router = APIRouter(
    prefix="/projects/{project_id}/manifest-jobs",
    dependencies=[Depends(require_control_api_token)],
)


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")


def pilot_db(project_id: str) -> Path:
    settings = get_settings()
    if not project_id or settings.manifest_pilot_project != project_id:
        raise HTTPException(404, "MANIFEST_PILOT_NOT_ENABLED")
    return manifest_jobs.database(settings.database_url)


@router.post("")
def start(project_id: str, request: Submission, path: Path = Depends(pilot_db)) -> dict:
    try:
        return manifest_jobs.submit(path, project_id, request.request_id)
    except LookupError as exc:
        raise HTTPException(404, "PROJECT_NOT_FOUND") from exc
    except manifest_jobs.Busy as exc:
        raise HTTPException(409, "PROJECT_INACTIVE_OR_BUSY") from exc


def _job(path: Path, project_id: str, job_id: str, *, cancel: bool = False) -> dict:
    try:
        return manifest_jobs.lookup(path, project_id, job_id, cancel=cancel)
    except LookupError as exc:
        raise HTTPException(404, "MANIFEST_JOB_NOT_FOUND") from exc


@router.get("/{job_id}")
def status(project_id: str, job_id: str, path: Path = Depends(pilot_db)) -> dict:
    return _job(path, project_id, job_id)


@router.delete("/{job_id}")
def stop(project_id: str, job_id: str, path: Path = Depends(pilot_db)) -> dict:
    return _job(path, project_id, job_id, cancel=True)
