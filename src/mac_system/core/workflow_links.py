"""Short-lived access to a single project's mobile collaboration view."""

from __future__ import annotations

import hmac
import re
from time import time
from urllib.parse import quote, urlsplit

from mac_system.config import Settings
from mac_system.core.project_files import project_link_secret


# Keep the viewer outside the scope of service workers served as project files.
MOBILE_WORKFLOW_PATH = "/files/.mac/workflow/{project_id}"
_TICKET_LIFETIME_SECONDS = 60 * 60
_TICKET_PATTERN = re.compile(r"([0-9]{10,12})\.([a-f0-9]{64})")


def mobile_workflow_path(project_id: str) -> str:
    return MOBILE_WORKFLOW_PATH.format(project_id=quote(project_id, safe=""))


def _signature(project_id: str, expires: int, secret: str) -> str:
    payload = f"mac:workflow:v1\0{project_id}\0{expires}".encode("utf-8")
    return hmac.digest(secret.encode("utf-8"), payload, "sha256").hex()


def build_mobile_workflow_url(project_id: str, settings: Settings) -> str | None:
    secret = project_link_secret(settings)
    base = (settings.mac_public_base_url or "").strip().rstrip("/")
    try:
        origin = urlsplit(base)
        if (
            origin.scheme != "https" or not origin.hostname or origin.username is not None
            or origin.path or origin.query or origin.fragment
        ):
            return None
    except ValueError:
        return None
    if not secret:
        return None
    expires = int(time()) + _TICKET_LIFETIME_SECONDS
    ticket = f"{expires}.{_signature(project_id, expires, secret)}"
    return f"{base}{mobile_workflow_path(project_id)}#ticket={ticket}"


def verify_mobile_workflow_ticket(project_id: str, ticket: str, settings: Settings) -> bool:
    match = _TICKET_PATTERN.fullmatch(ticket)
    secret = project_link_secret(settings)
    if match is None or not secret:
        return False
    expires = int(match[1])
    return time() < expires and hmac.compare_digest(
        match[2], _signature(project_id, expires, secret)
    )
