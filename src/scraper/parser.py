from __future__ import annotations
from datetime import datetime
import re
from typing import Any, Dict, Optional
from .utils.logger import get_logger
logger = get_logger(__name__)
class ThreadsParser:
    """
    Parse a raw Threads item into a normalized dict.
    Expected output fields:
      - id
      - username
      - text
      - like_count
      - reply_count
      - repost_count
      - created_at (ISO 8601)
      - url
    """
    def parse_item(self, raw: Dict[str, Any], default_username: Optional[str] = None) -> Optional[Dict[str, Any]]:
        try:
            # Two shapes: our offline shape and a best-effort online raw shape
            if "id" in raw and "text" in raw:
                # Offline sample shape
                created_at = raw.get("created_at")
                created_iso = self._coerce_datetime(created_at)
                return {
                    "id": str(raw.get("id")),
                    "username": raw.get("username") or default_username or "",
                    "text": raw.get("text", "").strip(),
                    "like_count": self._coerce_int(raw.get("like_count", 0)),
                    "reply_count": self._coerce_int(raw.get("reply_count", 0)),
                    "repost_count": self._coerce_int(raw.get("repost_count", 0)),
                    "created_at": created_iso,
                    "url": raw.get("url", ""),
                }
            # Online best-effort shape
            # Commonly, we might see nested shapes like: {"post":{"id":...,"caption":{"text":...}}}
            post = raw.get("post") or raw.get("thread") or raw
            pid = post.get("id") or post.get("pk") or post.get("code") or ""

            # Drop obviously non-post objects that slip through response capture.
            if isinstance(pid, str) and "mediainfo" in pid.lower():
                return None

            caption = (
                (post.get("caption") or {}).get("text")
                if isinstance(post.get("caption"), dict)
                else post.get("caption") or ""
            )

            # Some payloads (especially replies) only include text fragments in text_post_app_info.
            if not caption:
                caption = self._extract_text_fragments(post)

            # Some payloads include a top-level 'text' alongside/without caption.
            if not caption and isinstance(post.get("text"), str):
                caption = post.get("text")
            user_obj = post.get("user") or {}
            username = user_obj.get("username") or default_username or ""
            like_count = (
                post.get("like_count")
                or post.get("like_count_string")
                or post.get("likes")
                or self._get_nested(post, ["text_post_app_info", "like_count"])
                or self._get_nested(post, ["metrics", "like_count"])
                or self._get_nested(post, ["counts", "like"])
                or 0
            )
            reply_count = (
                post.get("direct_reply_count")
                or post.get("reply_count")
                or post.get("replies_count")
                or post.get("comments_count")
                or post.get("comment_count")
                or post.get("replies")
                or self._get_nested(post, ["text_post_app_info", "direct_reply_count"])
                or self._get_nested(post, ["text_post_app_info", "reply_count"])
                or self._get_nested(post, ["text_post_app_info", "replies_count"])
                or self._get_nested(post, ["metrics", "reply_count"])
                or self._get_nested(post, ["metrics", "comment_count"])
                or self._get_nested(post, ["counts", "reply"])
                or 0
            )
            repost_count = (
                post.get("repost_count")
                or post.get("reposts")
                or self._get_nested(post, ["text_post_app_info", "repost_count"])
                or self._get_nested(post, ["metrics", "repost_count"])
                or self._get_nested(post, ["counts", "repost"])
                or 0
            )
            ts = post.get("taken_at") or post.get("timestamp") or post.get("created_at")

            # If we don't have any timestamp and also don't have text, it's almost certainly junk.
            if (caption or "").strip() == "" and not ts:
                return None

            created_iso = self._coerce_datetime(ts)
            url = post.get("url") or ""
            return {
                "id": str(pid),
                "username": username,
                "text": (caption or "").strip(),
                "like_count": self._coerce_int(like_count or 0),
                "reply_count": self._coerce_int(reply_count or 0),
                "repost_count": self._coerce_int(repost_count or 0),
                "created_at": created_iso,
                "url": url,
            }
        except Exception as e:
            logger.exception(f"Failed to parse item: {e}")
            return None

    def _extract_text_fragments(self, post: Dict[str, Any]) -> str:
        info = post.get("text_post_app_info") or {}
        fragments = (info.get("text_fragments") or {}).get("fragments")
        if not isinstance(fragments, list):
            return ""
        parts: list[str] = []
        for frag in fragments:
            if not isinstance(frag, dict):
                continue
            text = frag.get("plaintext")
            if not text:
                text = frag.get("linkified_web_url") or ""
            if not text:
                continue
            parts.append(str(text))
        return "".join(parts).strip()
    def _coerce_datetime(self, value) -> str:
        """
        Accepts ISO strings or unix seconds and returns ISO8601 UTC string. Fallback to now().
        """
        if value is None or value == "":
            return datetime.utcnow().isoformat() + "Z"
        try:
            if isinstance(value, (int, float)):
                return datetime.utcfromtimestamp(float(value)).isoformat() + "Z"
            # try parse common ISO forms
            return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone().isoformat()
        except Exception:
            return datetime.utcnow().isoformat() + "Z"

    def _get_nested(self, obj: Dict[str, Any], path: list[str]) -> Any:
        cur: Any = obj
        for key in path:
            if not isinstance(cur, dict):
                return None
            if key not in cur:
                return None
            cur = cur.get(key)
        return cur

    def _coerce_int(self, value: Any) -> int:
        if value is None:
            return 0
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, (int, float)):
            return int(value)
        if isinstance(value, str):
            raw = value.strip().lower().replace(",", "")
            if raw == "":
                return 0
            # handle 1.2k / 3.4m
            m = re.match(r"^(\d+(?:\.\d+)?)([km])$", raw)
            if m:
                num = float(m.group(1))
                mult = 1000 if m.group(2) == "k" else 1_000_000
                return int(num * mult)
            # fallback: extract digits
            digits = re.sub(r"[^0-9]", "", raw)
            return int(digits) if digits else 0
        return 0
