"""Approval grants store bound to tool and target.

Adapted in part from nanoMuse (GNU GPL-3.0-or-later); see NOTICE for attribution.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

logger = logging.getLogger(__name__)

GrantScope = Literal["once", "conversation", "session", "24h", "always"]
SCOPES: tuple[str, ...] = ("once", "conversation", "session", "24h", "always")
LEGACY_SCOPES: dict[str, str] = {"task": "conversation"}
PERSISTED_SCOPES = ("24h", "always")
DAY = 24 * 3600.0


def normalize_scope(scope: str | None) -> str:
    if not scope:
        return "once"
    scope = LEGACY_SCOPES.get(scope, scope)
    return scope if scope in SCOPES else "once"


@dataclass
class Grant:
    key: str
    tool: str
    target: str | None
    scope: str
    granted_at: float
    expires_at: float | None = None
    conversation_id: str | None = None

    def active(self, now: float, conversation_id: str | None) -> bool:
        if self.scope == "conversation":
            return self.conversation_id is not None and self.conversation_id == conversation_id
        if self.expires_at is not None and now >= self.expires_at:
            return False
        return True

    def to_dict(self) -> dict:
        d = asdict(self)
        d["granted_at"] = _iso(self.granted_at)
        d["expires_at"] = _iso(self.expires_at) if self.expires_at else None
        return d


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


def grant_key(tool: str, target: str | None) -> str:
    return f"{tool}:{target}" if target else tool


class GrantStore:
    def __init__(self, path: Path | None = None):
        self.path = path
        self._grants: list[Grant] = []
        self._load()

    def _load(self) -> None:
        if not self.path or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text("utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        now = time.time()
        if isinstance(data, list):
            self._grants = [
                Grant(key=t, tool=t, target=None, scope="always", granted_at=now) for t in data
            ]
            return
        for item in data.get("grants", []):
            try:
                g = Grant(
                    key=str(item["key"]),
                    tool=str(item.get("tool") or str(item["key"]).split(":", 1)[0]),
                    target=item.get("target"),
                    scope=str(item.get("scope", "always")),
                    granted_at=float(item.get("granted_at") or now),
                    expires_at=(float(item["expires_at"]) if item.get("expires_at") else None),
                )
            except (KeyError, TypeError, ValueError):
                continue
            if g.scope in PERSISTED_SCOPES and g.active(now, None):
                self._grants.append(g)

    def _save(self) -> None:
        if not self.path:
            return
        keep = [
            {
                "key": g.key,
                "tool": g.tool,
                "target": g.target,
                "scope": g.scope,
                "granted_at": g.granted_at,
                "expires_at": g.expires_at,
            }
            for g in self._grants
            if g.scope in PERSISTED_SCOPES
        ]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"version": 2, "grants": keep}, indent=1), "utf-8")

    def _exact(self, key: str, now: float, conversation_id: str | None) -> Grant | None:
        for g in self._grants:
            if g.key == key and g.active(now, conversation_id):
                return g
        return None

    def match(self, key: str, conversation_id: str | None = None) -> Grant | None:
        now = time.time()
        found = self._exact(key, now, conversation_id)
        if found is not None:
            return found
        tool, _, target = key.partition(":")
        if target:
            toolwide = self._exact(tool, now, conversation_id)
            if toolwide is not None:
                return toolwide
            parts = [p for p in target.split(",") if p]
            if len(parts) > 1:
                grants = [self._exact(grant_key(tool, p), now, conversation_id) for p in parts]
                if all(grants):
                    return grants[0]
        return None

    def active(self, conversation_id: str | None = None) -> list[Grant]:
        now = time.time()
        return [
            g for g in self._grants if g.active(now, conversation_id) or g.scope == "conversation"
        ]

    def add(
        self, tool: str, target: str | None, scope: str, conversation_id: str | None = None
    ) -> Grant | None:
        scope = normalize_scope(scope)
        if scope == "once":
            return None
        if scope == "conversation" and not conversation_id:
            logger.debug("conversation-scoped grant requested outside one; treating as once")
            return None
        now = time.time()
        targets: list[str | None] = [p for p in target.split(",") if p] if target else [None]
        first: Grant | None = None
        for t in targets:
            grant = Grant(
                key=grant_key(tool, t),
                tool=tool,
                target=t,
                scope=scope,
                granted_at=now,
                expires_at=now + DAY if scope == "24h" else None,
                conversation_id=conversation_id if scope == "conversation" else None,
            )
            self._grants = [g for g in self._grants if g.key != grant.key]
            self._grants.append(grant)
            first = first or grant
        if scope in PERSISTED_SCOPES:
            self._save()
        return first

    def revoke(self, key: str) -> bool:
        before = len(self._grants)
        self._grants = [g for g in self._grants if g.key != key]
        if len(self._grants) != before:
            self._save()
            return True
        return False

    def end_conversation(self, conversation_id: str) -> None:
        self._grants = [
            g
            for g in self._grants
            if not (g.scope == "conversation" and g.conversation_id == conversation_id)
        ]

    def clear(self) -> None:
        self._grants.clear()
        self._save()

    def purge_expired(self) -> None:
        now = time.time()
        self._grants = [
            g
            for g in self._grants
            if g.scope == "conversation" or g.expires_at is None or now < g.expires_at
        ]


__all__ = [
    "DAY",
    "LEGACY_SCOPES",
    "PERSISTED_SCOPES",
    "SCOPES",
    "Grant",
    "GrantScope",
    "GrantStore",
    "grant_key",
    "normalize_scope",
]
