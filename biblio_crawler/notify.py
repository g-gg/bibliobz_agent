"""Push notifications via ntfy (https://ntfy.sh or a self-hosted instance).

Uses ntfy's JSON publish endpoint (POST to the server root with a JSON body)
rather than the header-based form, since notification titles/messages here
are German text with umlauts that don't survive HTTP header encoding
cleanly.
"""
from __future__ import annotations

import logging
from typing import Optional

import requests

log = logging.getLogger(__name__)


def send_ntfy(
    server: str,
    topic: str,
    title: str,
    message: str,
    *,
    priority: Optional[int] = None,
    tags: Optional[list[str]] = None,
    markdown: bool = True,
    attach: Optional[str] = None,
    click: Optional[str] = None,
    token: Optional[str] = None,
    timeout: int = 15,
) -> None:
    payload = {
        "topic": topic,
        "title": title,
        "message": message,
        "markdown": markdown,
    }
    if priority is not None:
        payload["priority"] = priority
    if tags:
        payload["tags"] = tags
    if attach:
        payload["attach"] = attach
    if click:
        payload["click"] = click

    headers = {"Authorization": f"Bearer {token}"} if token else None

    resp = requests.post(server.rstrip("/") + "/", json=payload, headers=headers, timeout=timeout)
    resp.raise_for_status()
    log.info("ntfy: sent %r to topic %r", title, topic)
