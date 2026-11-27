"""hermes-time-context — per-request time context for Hermes.

Why
---
Hermes stamps ``Today's date`` into the system prompt, but that line is only
refreshed when the prompt is rebuilt (compaction / model switch). On a long
lived session it can be days stale, and the model then reasons about the wrong
date.

What
----
Register an ``llm_request`` middleware that appends one short, source-tagged
line to the request messages:

    [time-context] 2026-11-27T16:30:12+08:00[Asia/Shanghai] 周五 · 距上一条消息 12m 3s

The line goes at the END of the message list, so the reusable prefix (and its
KV cache) is untouched. Elapsed time is measured against the newest
model-visible message of the session, read from ``state.db`` — the same idea as
DeepSeekRuntime's time-context reading its durable session event log.

Config (``plugins.entries.hermes-time-context.settings``)
--------------------------------------------------------
timezone                 IANA zone; empty = host zone
refresh_interval_seconds minutes of throttling inside one turn; 0 = every request
position                 "message" (append) | "prefix" (prepend to last user msg)
max_chars                cap for the line
enabled_platforms        allow-list; empty = all
debug                    verbose logging
"""

from __future__ import annotations

import copy
import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

TAG = "[time-context]"
_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_MAX_SESSIONS = 200


# ── formatting ────────────────────────────────────────────────────────────────

def _now(tz_name: str) -> datetime:
    """Current time in the configured zone (falls back to the host zone)."""
    if tz_name:
        try:
            from zoneinfo import ZoneInfo

            return datetime.now(ZoneInfo(tz_name))
        except Exception:  # unknown IANA id — keep working with host time
            logger.warning("hermes-time-context: unknown timezone %r, using host zone", tz_name)
    return datetime.now().astimezone()


def _format_stamp(dt: datetime, tz_name: str) -> str:
    offset = dt.strftime("%z")
    offset = f"{offset[:3]}:{offset[3:]}" if len(offset) == 5 else offset
    zone = tz_name or getattr(dt.tzinfo, "key", "") or dt.tzname() or "local"
    return f"{dt:%Y-%m-%dT%H:%M:%S}{offset}[{zone}]"


def _format_duration(seconds: Optional[float]) -> str:
    """Compact whole-second duration, e.g. '3h 12m 5s'."""
    if seconds is None:
        return "unavailable"
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts: List[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    parts.append(f"{secs}s")
    return " ".join(parts)


def _build_line(now: datetime, tz_name: str, elapsed: Optional[float], max_chars: int) -> str:
    stamp = _format_stamp(now, tz_name)
    weekday = _WEEKDAYS[now.weekday()]
    line = f"{TAG} {stamp} {weekday} · 距上一条消息 {_format_duration(elapsed)}"
    return line[:max_chars]


# ── baseline: newest model-visible message of this session ────────────────────

def _state_db_path() -> Path:
    home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
    return Path(home) / "state.db"


def _last_message_ts(session_id: str) -> Optional[float]:
    """Timestamp of the last *real exchange* before this prompt.

    Naively taking the newest message gives ~0s (the user's prompt is already
    stored when middleware runs) and taking the previous row gives the last
    tool call (also seconds). Neither is useful.

    So we walk back past the current prompt and past tool traffic, and stop at
    the newest message that is either a plain assistant reply or a user
    message. That number means "how long since we last actually spoke".

    Best effort: a locked or missing DB must never break a model request.
    """
    if not session_id:
        return None
    path = _state_db_path()
    if not path.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1.0)
        try:
            rows = con.execute(
                "SELECT role, tool_calls, timestamp FROM messages "
                "WHERE session_id = ? AND active = 1 AND ("
                "  role = 'user' OR (role = 'assistant' AND "
                "  COALESCE(tool_calls, '') IN ('', '[]', 'null'))"
                ") ORDER BY timestamp DESC LIMIT 4",
                (session_id,),
            ).fetchall()
        finally:
            con.close()
    except Exception as exc:  # noqa: BLE001
        logger.debug("hermes-time-context: baseline lookup failed: %s", exc)
        return None

    skipped_prompt = False
    for role, _tool_calls, ts in rows:
        if ts is None:
            continue
        if not skipped_prompt:
            skipped_prompt = True          # 最新一条就是当前提示词，跳过
            continue
        if role in ("user", "assistant"):
            return float(ts)
    return None


# ── message helpers ───────────────────────────────────────────────────────────

def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            str(part.get("text", "")) for part in content if isinstance(part, dict)
        )
    return ""


def _append_message(messages: List[Dict[str, Any]], line: str) -> bool:
    messages.append({"role": "user", "content": line})
    return True


def _prefix_last_user(messages: List[Dict[str, Any]], line: str) -> bool:
    for msg in reversed(messages):
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            msg["content"] = f"{line}\n\n{content}"
            return True
        if isinstance(content, list):
            content.insert(0, {"type": "text", "text": line + "\n"})
            return True
        return False
    return False


def _already_tagged(messages: List[Dict[str, Any]], window_s: int) -> bool:
    """True when the newest injected line is still fresh enough to reuse."""
    for msg in reversed(messages[-4:]):
        text = _content_text(msg.get("content"))
        if not text.startswith(TAG):
            continue
        if window_s <= 0:
            return True
        # A tag without a parsable stamp is treated as stale.
        try:
            stamp = text.split()[1].split("[")[0]
            injected = datetime.fromisoformat(stamp)
            age = (datetime.now(injected.tzinfo) - injected).total_seconds()
            return age < window_s
        except Exception:
            return False
    return False


# ── middleware factory ────────────────────────────────────────────────────────

def make_middleware(settings: Dict[str, Any], store: Dict[str, float]):
    tz_name = str(settings.get("timezone") or "")
    interval = max(0, int(settings.get("refresh_interval_seconds") or 0))
    position = str(settings.get("position") or "prefix").lower()
    max_chars = max(40, int(settings.get("max_chars") or 160))
    platforms = [str(p).lower() for p in (settings.get("enabled_platforms") or [])]
    debug = bool(settings.get("debug"))

    def on_llm_request(request: Dict[str, Any], **ctx: Any) -> Optional[Dict[str, Any]]:
        try:
            platform = str(ctx.get("platform") or "").lower()
            if platforms and platform and platform not in platforms:
                return None

            source_messages = request.get("messages")
            if not isinstance(source_messages, list) or not source_messages:
                return None
            # Never mutate the host's list: the request may share it with the
            # agent's stored history (a shallow copy would leak our line into
            # the session and the UI).
            messages = copy.deepcopy(source_messages)

            session_id = str(ctx.get("session_id") or "")
            call_no = int(ctx.get("api_call_count") or 1)
            now_ts = time.time()
            first_of_turn = call_no <= 1

            if not first_of_turn and interval > 0:
                last = store.get(session_id, 0.0)
                if last and now_ts - last < interval:
                    if debug:
                        logger.info("time-context: skip (%.0fs < %ss)", now_ts - last, interval)
                    return None
            if _already_tagged(messages, interval if not first_of_turn else 0):
                return None

            baseline = _last_message_ts(session_id)
            elapsed = None if baseline is None else now_ts - baseline
            line = _build_line(_now(tz_name), tz_name, elapsed, max_chars)

            changed = (
                _prefix_last_user(messages, line)
                if position == "prefix"
                else _append_message(messages, line)
            )
            if not changed:
                return None

            if len(store) > _MAX_SESSIONS:
                store.clear()
            store[session_id] = now_ts
            if debug:
                logger.info("time-context: injected %r", line)
            patched = dict(request)
            patched["messages"] = messages
            return {"request": patched, "source": "hermes-time-context"}
        except Exception as exc:  # noqa: BLE001 — middleware must fail open
            logger.warning("hermes-time-context: injection failed: %s", exc)
            return None

    return on_llm_request


def register(ctx) -> None:
    settings = {
        "timezone": ctx.get_config("timezone", ""),
        "refresh_interval_seconds": ctx.get_config("refresh_interval_seconds", 60),
        "position": ctx.get_config("position", "prefix"),
        "max_chars": ctx.get_config("max_chars", 160),
        "enabled_platforms": ctx.get_config("enabled_platforms", []),
        "debug": ctx.get_config("debug", False),
    }
    store: Dict[str, float] = {}
    ctx.register_middleware("llm_request", make_middleware(settings, store))
    logger.info(
        "hermes-time-context registered (tz=%r, interval=%ss, position=%s)",
        settings["timezone"], settings["refresh_interval_seconds"], settings["position"],
    )
