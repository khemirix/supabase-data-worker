"""Supabase REST client for RPC calls.

Direct table access is intentionally not used: the service role has no
table grants on the existing schema, and the worker must not change grants
or RLS. All reads/writes go through additive SECURITY DEFINER RPCs.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from .http import HttpClient, HttpConnectionError

TRANSIENT_STATUSES = {408, 425, 429, 500, 502, 503, 504}


class SupabaseError(RuntimeError):
    def __init__(self, status: int, code: Optional[str], message: str, transient: bool = False) -> None:
        super().__init__(f"Supabase RPC error {status}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.transient = transient


@dataclass
class SupabaseClient:
    url: str
    key: str
    http: HttpClient
    logger: logging.Logger = field(default_factory=lambda: logging.getLogger("worker.supabase"))

    def __post_init__(self) -> None:
        self.url = (self.url or "").rstrip("/")

    def rpc(self, name: str, payload: Optional[Dict[str, Any]] = None) -> Any:
        endpoint = f"{self.url}/rest/v1/rpc/{name}"
        headers = {
            "apikey": self.key,
            "Authorization": f"Bearer {self.key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        try:
            response = self.http.request(
                "POST",
                endpoint,
                headers=headers,
                json_body=payload or {},
                context=f"supabase:rpc:{name}",
            )
        except HttpConnectionError as exc:
            raise SupabaseError(0, None, str(exc), transient=True) from exc

        if 200 <= response.status < 300:
            if not response.text:
                return None
            try:
                return response.json()
            except ValueError as exc:
                raise SupabaseError(response.status, None, "invalid json response") from exc

        code: Optional[str] = None
        message = response.text[:500]
        try:
            body = json.loads(response.text)
            if isinstance(body, dict):
                code = body.get("code")
                message = body.get("message") or message
        except ValueError:
            pass

        raise SupabaseError(
            response.status,
            code,
            message,
            transient=response.status in TRANSIENT_STATUSES,
        )
