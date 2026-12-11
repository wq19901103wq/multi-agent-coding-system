"""Read-only mobile entry for the project collaboration dashboard."""

from __future__ import annotations

import base64
import hashlib
import re
from html import escape
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from mac_system.api.dependencies import get_project_service
from mac_system.api.workflow_view import workflow_headers, workflow_response
from mac_system.core.project_service import ProjectService
from mac_system.core.workflow_links import (
    MOBILE_WORKFLOW_PATH,
    mobile_workflow_path,
    verify_mobile_workflow_ticket,
)


router = APIRouter(include_in_schema=False)

# The fragment is not sent in the URL to the origin, proxy, or access log.
# Subsequent navigation submits the ticket in a form without setting a cookie.
_OPEN_SCRIPT = r"""
const ticket = new URLSearchParams(location.hash.slice(1)).get("ticket");
if (ticket && /^[0-9]{10,12}\.[a-f0-9]{64}$/.test(ticket)) {
    const form = document.getElementById("open-workflow");
    form.elements.ticket.value = ticket;
    history.replaceState(null, "", location.pathname);
    form.submit();
}
""".strip()
_OPEN_SCRIPT_HASH = base64.b64encode(hashlib.sha256(_OPEN_SCRIPT.encode()).digest()).decode()
_OPEN_IN_FEISHU = "回到飞书私聊，发送 /info，点击「打开协作看板」。"


def _entry_page(message: str, *, status: int = 200, form: str = "", script_hash: str | None = None) -> HTMLResponse:
    return HTMLResponse(
        f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>MAC 协作看板</title>
<style>body{{margin:32px auto;padding:0 20px;max-width:35rem;font:16px/1.55 system-ui;color:#142239}}</style>
</head><body><main><h1>MAC 协作看板</h1><p>{message}</p>{form}</main></body></html>""",
        status_code=status,
        headers=workflow_headers(mobile=True, script_hash=script_hash),
    )


@router.get(MOBILE_WORKFLOW_PATH)
def open_mobile_workflow(project_id: str) -> HTMLResponse:
    action = escape(mobile_workflow_path(project_id))
    form = (
        f'<form hidden id="open-workflow" method="post" action="{action}">'
        '<input type="hidden" name="ticket"></form>'
        f'<script>{_OPEN_SCRIPT}</script>'
    )
    return _entry_page(_OPEN_IN_FEISHU, form=form, script_hash=_OPEN_SCRIPT_HASH)


async def _read_access_form(request: Request) -> dict[str, list[str]]:
    if request.headers.get("content-type") != "application/x-www-form-urlencoded":
        return {}
    form = bytearray()
    async for chunk in request.stream():
        if len(form) + len(chunk) > 256:
            return {}
        form.extend(chunk)
    try:
        return parse_qs(form.decode("ascii"), max_num_fields=2)
    except ValueError:
        return {}


@router.post(MOBILE_WORKFLOW_PATH)
def mobile_workflow(
    project_id: str,
    form: dict[str, list[str]] = Depends(_read_access_form),
    service: ProjectService = Depends(get_project_service),
) -> HTMLResponse:
    tickets = form.get("ticket", [])
    if len(tickets) != 1 or not verify_mobile_workflow_ticket(project_id, tickets[0], service.settings):
        return _entry_page(f"链接无效或已过期。{_OPEN_IN_FEISHU}", status=403)
    rounds = form.get("round", [])
    round_number = None
    if rounds:
        if len(rounds) != 1 or not re.fullmatch(r"[0-9]{1,19}", rounds[0]) or not 1 <= int(rounds[0]) < 2**63:
            return _entry_page("请输入有效的轮次编号，或返回上一页。", status=422)
        round_number = int(rounds[0])
    try:
        return workflow_response(service, project_id, round_number, tickets[0], mobile=True)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        return _entry_page("找不到该项目或轮次。", status=404)
