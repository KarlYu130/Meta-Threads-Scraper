from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse
from typing import Any, Dict, List, Optional

import requests

from .utils.error_handler import retry
from .utils.logger import get_logger
from .utils.proxy_manager import ProxyManager

logger = get_logger(__name__)


class ThreadsScraper:
    """Fetch raw Threads items for a username.

    This repo defaults to an offline mode (see config/settings.yaml) so runs are
    deterministic and don't require browser automation.

    Returned items are "raw" dicts that `ThreadsParser` can normalize.
    """

    def __init__(self, settings: Dict[str, Any], config_dir: Path, data_dir: Path):
        self.settings = settings or {}
        self.config_dir = Path(config_dir)
        self.data_dir = Path(data_dir)

        self.base_url = str(self.settings.get("base_url") or "https://www.threads.net").rstrip("/")
        self.timeout = int(self.settings.get("timeout") or 15)
        self.use_offline = bool(self.settings.get("use_offline", False))
        self.use_proxies = bool(self.settings.get("use_proxies", False))
        self.limit_default = int(self.settings.get("limit") or 50)

        self.scrape_replies = bool(self.settings.get("scrape_replies", False))
        self.replies_limit_default = int(self.settings.get("replies_limit") or 200)
        self.dump_replies_raw = bool(self.settings.get("dump_replies_raw", False))
        self.replies_http_first = bool(self.settings.get("replies_http_first", True))
        self.replies_http_only = bool(self.settings.get("replies_http_only", False))
        self.replies_http_user_agent = (self.settings.get("replies_http_user_agent") or "").strip()
        self.profile_http_user_agent = (
            self.settings.get("profile_http_user_agent") or self.replies_http_user_agent or ""
        ).strip()
        self.profile_http_only = bool(self.settings.get("profile_http_only", False))
        self.profile_http_max_pages = int(self.settings.get("profile_http_max_pages") or 5)
        self.dump_profile_raw = bool(self.settings.get("dump_profile_raw", False))

        self.playwright_headless = bool(self.settings.get("playwright_headless", True))
        self.playwright_user_data_dir = (self.settings.get("playwright_user_data_dir") or "").strip() or os.getenv(
            "PLAYWRIGHT_USER_DATA_DIR", ""
        ).strip()

        cookie = (self.settings.get("cookie") or "").strip() or os.getenv("THREADS_COOKIE", "").strip()

        self.raw_dir = self.data_dir / "raw"
        self.raw_dir.mkdir(parents=True, exist_ok=True)

        self._session = requests.Session()
        self._session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
                "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
            }
        )
        if cookie:
            self._session.headers["Cookie"] = cookie

        self._proxy_manager: Optional[ProxyManager] = None
        if self.use_proxies:
            self._proxy_manager = ProxyManager(self.raw_dir / "proxies.json")

        # Debug helpers (populated by Playwright collector)
        self._last_payloads: List[Any] = []
        self._last_html: Optional[str] = None

    def fetch_user_threads(self, username: str, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        username = (username or "").lstrip("@").strip()
        if not username:
            return []

        effective_limit = self.limit_default if limit is None else int(limit)
        effective_limit = max(1, effective_limit)

        if self.use_offline:
            return self._get_offline_threads(username=username, limit=effective_limit)

        return self._get_online_threads(username=username, limit=effective_limit)

    def fetch_post_by_url(self, post_url: str) -> Optional[Dict[str, Any]]:
        """Fetch a single post by its permalink URL."""
        url = (post_url or "").strip()
        if not url:
            return None

        url = self._normalize_url_string(url)
        if not re.match(r"^https?://", url, flags=re.IGNORECASE):
            if url.startswith("threads.net") or url.startswith("www.threads.net"):
                url = f"https://{url}"
            else:
                url = f"{self.base_url.rstrip('/')}/{url.lstrip('/')}"

        if "/post/" not in url:
            return None

        if self.use_offline:
            return None

        user_agent = self.profile_http_user_agent or None
        items = self._fetch_posts_by_urls(post_urls=[url], fallback_url=url, limit=1, user_agent=user_agent)
        if items:
            return items[0]
        return None

    def fetch_thread_replies(
        self,
        thread: Dict[str, Any],
        default_username: str,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch replies for a single thread/post by visiting its permalink page."""
        if not thread:
            return []

        thread_id = str(thread.get("id") or "").strip()
        if not thread_id:
            return []

        username = (thread.get("username") or default_username or "").lstrip("@").strip()
        url = self._resolve_thread_url(thread, username=username)
        if not url:
            return []

        effective_limit = self.replies_limit_default if limit is None else int(limit)
        effective_limit = max(1, effective_limit)

        # If we have a known reply_count, don't over-scroll beyond it.
        reply_count = thread.get("reply_count")
        if isinstance(reply_count, int) and reply_count > 0:
            effective_limit = min(effective_limit, reply_count)

        if self.use_offline:
            return self._get_offline_replies(
                thread_id=thread_id,
                thread_username=username,
                limit=effective_limit,
                thread_url=url,
            )

        # HTTP-first path: fetch the post page HTML and parse embedded JSON.
        if self.replies_http_first:
            try:
                html = self._get(url).text
                replies = self._extract_replies_from_html(html, thread_id=thread_id, fallback_url=url)
                if replies:
                    return replies[:effective_limit]
                # Fallback: try a crawler-like UA to get SSR data.
                if self.replies_http_user_agent:
                    html = self._get(url, headers={"User-Agent": self.replies_http_user_agent}).text
                    replies = self._extract_replies_from_html(html, thread_id=thread_id, fallback_url=url)
                    if replies:
                        return replies[:effective_limit]
            except Exception as e:
                logger.info(f"HTTP replies parse failed for {thread_id}: {e}. Falling back to Playwright.")

        if self.replies_http_only:
            return []

        return self._collect_thread_replies_with_playwright(
            url=url,
            thread_id=thread_id,
            target_count=effective_limit,
        )

    def _extract_replies_from_html(self, html: str, thread_id: str, fallback_url: str) -> List[Dict[str, Any]]:
        items = self._extract_items_from_threads_html(html, fallback_url=fallback_url)
        if not items:
            return []
        return self._filter_reply_items(items=items, thread_id=thread_id)

    def _filter_reply_items(self, items: List[Dict[str, Any]], thread_id: str) -> List[Dict[str, Any]]:
        replies: List[Dict[str, Any]] = []
        for obj in items:
            pid = obj.get("id") or obj.get("pk") or obj.get("code")
            if pid is None:
                continue
            if str(pid) == str(thread_id):
                continue
            info = obj.get("text_post_app_info") or {}
            is_reply = bool(info.get("is_reply") or obj.get("is_reply"))
            has_reply_context = bool(
                info.get("reply_to_author")
                or info.get("root_post_author")
                or obj.get("reply_to_author")
                or obj.get("root_post_author")
            )
            if not (is_reply or has_reply_context):
                continue
            replies.append(obj)
        return replies

    def open_login(self, start_url: Optional[str] = None) -> None:
        """Open a headed persistent browser so the user can login interactively.

        This stores the session in `playwright_user_data_dir` so later runs can scrape
        with the same logged-in context.
        """
        if not self.playwright_user_data_dir:
            raise RuntimeError(
                "Persistent login requires `playwright_user_data_dir` (set it in config/settings.yaml or pass --profile-dir)."
            )
        # Force headed for login.
        self.playwright_headless = False

        try:
            from playwright.sync_api import sync_playwright
        except Exception as e:
            raise RuntimeError(
                "Playwright is required for online mode. Install it with: pip install playwright; then run: playwright install chromium"
            ) from e

        proxy = self._proxy_manager.get_proxy() if self._proxy_manager else None
        pw_proxy = self._to_playwright_proxy(proxy)

        user_data_dir = str(Path(self.playwright_user_data_dir).expanduser().resolve())
        Path(user_data_dir).mkdir(parents=True, exist_ok=True)

        url = start_url or self.base_url

        logger.info("Opening browser for login...")
        logger.info(f"Profile dir: {user_data_dir}")
        logger.info(f"Navigate/login at: {url}")

        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(
                user_data_dir=user_data_dir,
                headless=False,
                proxy=pw_proxy,
                viewport={"width": 1280, "height": 900},
                user_agent=self._session.headers.get("User-Agent"),
            )
            try:
                page = context.new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=self.timeout * 1000)
                page.wait_for_timeout(1000)
            except Exception:
                # If the user closes the window immediately, just fall through.
                pass

            logger.info("Log in in the opened browser window.")
            logger.info("When you are done, come back here and press Enter to close the browser.")
            try:
                input()
            except KeyboardInterrupt:
                pass
            try:
                context.close()
            except Exception:
                # Already closed by the user.
                pass

    def _offline_path(self, username: str) -> Path:
        safe = "".join(ch for ch in username if ch.isalnum() or ch in ("_", "-"))
        return self.raw_dir / f"offline_{safe}.json"

    def _get_offline_threads(self, username: str, limit: int) -> List[Dict[str, Any]]:
        path = self._offline_path(username)
        if path.exists():
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list):
                    return data[:limit]
            except Exception as e:
                logger.warning(f"Failed to read offline cache {path}: {e}. Regenerating.")

        items = self._generate_offline_items(username=username, limit=limit)
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(items, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning(f"Failed to write offline cache {path}: {e}")

        return items

    def _generate_offline_items(self, username: str, limit: int) -> List[Dict[str, Any]]:
        now = datetime.utcnow()
        items: List[Dict[str, Any]] = []
        # stable-ish IDs per username and index
        base = abs(hash(username)) % 10_000_000
        for i in range(limit):
            created = (now - timedelta(minutes=7 * i)).isoformat() + "Z"
            item_id = f"{base + i}"  # stringable
            items.append(
                {
                    "id": item_id,
                    "username": username,
                    "text": f"[offline] Sample Threads post #{i + 1} for @{username}",
                    "like_count": int((base + i) % 200),
                    "reply_count": int((base + i * 3) % 50),
                    "repost_count": int((base + i * 5) % 25),
                    "created_at": created,
                    "url": f"{self.base_url}/@{username}",
                }
            )
        return items

    def _get_offline_replies(self, thread_id: str, thread_username: str, limit: int, thread_url: str) -> List[Dict[str, Any]]:
        now = datetime.utcnow()
        items: List[Dict[str, Any]] = []
        base = abs(hash(f"{thread_username}:{thread_id}")) % 10_000_000
        for i in range(limit):
            created = (now - timedelta(minutes=3 * i)).isoformat() + "Z"
            item_id = f"{base + i}"
            items.append(
                {
                    "id": item_id,
                    "username": f"{thread_username}_reply{i + 1}",
                    "text": f"[offline] Sample reply #{i + 1} to thread {thread_id}",
                    "like_count": int((base + i) % 50),
                    "reply_count": 0,
                    "repost_count": 0,
                    "created_at": created,
                    "url": thread_url,
                }
            )
        return items

    def _get_online_threads(self, username: str, limit: int) -> List[Dict[str, Any]]:
        profile_url = f"{self.base_url}/@{username}"
        alt_base = self._get_alternate_base_url()
        alt_profile_url = f"{alt_base}/@{username}" if alt_base else None

        # Tuning knobs (optional in settings.yaml)
        max_scrolls = int(self.settings.get("max_scrolls", 20) or 20)
        scroll_pause_ms = int(self.settings.get("scroll_pause_ms", 1200) or 1200)
        settle_ms = int(self.settings.get("page_settle_ms", 2500) or 2500)
        stagnant_limit = int(self.settings.get("stagnant_scrolls", 3) or 3)

        # 1) Fast path: plain HTTP fetch and parse embedded JSON (works when not blocked).
        try:
            html = self._get(profile_url).text
            items, payloads = self._extract_items_and_payloads_from_threads_html(html, fallback_url=profile_url)
            if self.dump_profile_raw:
                self._dump_profile_debug(username=username, html=html, payloads=payloads, suffix="http")
            post_urls = self._extract_post_urls_from_html(html, username=username)
            if post_urls:
                fetched = self._fetch_posts_by_urls(
                    post_urls=post_urls,
                    fallback_url=profile_url,
                    limit=limit,
                )
                if fetched:
                    items = self._merge_unique_by_id(items + fetched, fallback_url=profile_url) if items else fetched
            if items and payloads and len(items) < limit:
                next_urls = self._extract_next_page_urls(payloads)
                if next_urls:
                    extra = self._fetch_items_from_next_urls(
                        next_urls=next_urls,
                        fallback_url=profile_url,
                        limit=limit,
                    )
                    if extra:
                        items = self._merge_unique_by_id(items + extra, fallback_url=profile_url)
            if items and alt_profile_url and len(items) < limit:
                alt_items = self._fetch_profile_alt_host(
                    profile_url=alt_profile_url,
                    username=username,
                    limit=limit,
                )
                if alt_items:
                    items = self._merge_unique_by_id(items + alt_items, fallback_url=profile_url)
            if self.profile_http_user_agent:
                ua_html = self._get(profile_url, headers={"User-Agent": self.profile_http_user_agent}).text
                ua_items, ua_payloads = self._extract_items_and_payloads_from_threads_html(
                    ua_html, fallback_url=profile_url
                )
                if self.dump_profile_raw:
                    self._dump_profile_debug(username=username, html=ua_html, payloads=ua_payloads, suffix="http_ua")
                ua_post_urls = self._extract_post_urls_from_html(ua_html, username=username)
                if ua_post_urls:
                    ua_fetched = self._fetch_posts_by_urls(
                        post_urls=ua_post_urls,
                        fallback_url=profile_url,
                        limit=limit,
                        user_agent=self.profile_http_user_agent,
                    )
                    if ua_fetched:
                        ua_items = self._merge_unique_by_id(ua_items + ua_fetched, fallback_url=profile_url) if ua_items else ua_fetched
                if ua_items and ua_payloads and len(ua_items) < limit:
                    ua_next_urls = self._extract_next_page_urls(ua_payloads)
                    if ua_next_urls:
                        ua_extra = self._fetch_items_from_next_urls(
                            next_urls=ua_next_urls,
                            fallback_url=profile_url,
                            limit=limit,
                            user_agent=self.profile_http_user_agent,
                        )
                        if ua_extra:
                            ua_items = self._merge_unique_by_id(ua_items + ua_extra, fallback_url=profile_url)
                if ua_items:
                    items = self._merge_unique_by_id(items + ua_items, fallback_url=profile_url) if items else ua_items
            if items:
                items = self._sort_items_by_time(items)
                if len(items) >= limit:
                    return items[:limit]
                if self.profile_http_only:
                    return items[:limit]
                # Try to top up via Playwright scrolling.
                pw_items = self._collect_posts_with_playwright(
                    url=profile_url,
                    target_count=limit,
                    max_scrolls=max_scrolls,
                    settle_ms=settle_ms,
                    scroll_pause_ms=scroll_pause_ms,
                    stagnant_limit=stagnant_limit,
                )
                if pw_items:
                    merged = self._merge_unique_by_id(items + pw_items, fallback_url=profile_url)
                    merged = self._sort_items_by_time(merged)
                    return merged[:limit]
                return items[:limit]
            if not items and self.profile_http_user_agent:
                html = self._get(profile_url, headers={"User-Agent": self.profile_http_user_agent}).text
                items, payloads = self._extract_items_and_payloads_from_threads_html(html, fallback_url=profile_url)
                if self.dump_profile_raw:
                    self._dump_profile_debug(username=username, html=html, payloads=payloads, suffix="http_ua")
                post_urls = self._extract_post_urls_from_html(html, username=username)
                if post_urls:
                    fetched = self._fetch_posts_by_urls(
                        post_urls=post_urls,
                        fallback_url=profile_url,
                        limit=limit,
                        user_agent=self.profile_http_user_agent,
                    )
                    if fetched:
                        items = self._merge_unique_by_id(items + fetched, fallback_url=profile_url) if items else fetched
                if items and payloads and len(items) < limit:
                    next_urls = self._extract_next_page_urls(payloads)
                    if next_urls:
                        extra = self._fetch_items_from_next_urls(
                            next_urls=next_urls,
                            fallback_url=profile_url,
                            limit=limit,
                            user_agent=self.profile_http_user_agent,
                        )
                        if extra:
                            items = self._merge_unique_by_id(items + extra, fallback_url=profile_url)
                if items and alt_profile_url and len(items) < limit:
                    alt_items = self._fetch_profile_alt_host(
                        profile_url=alt_profile_url,
                        username=username,
                        limit=limit,
                        user_agent=self.profile_http_user_agent,
                    )
                    if alt_items:
                        items = self._merge_unique_by_id(items + alt_items, fallback_url=profile_url)
                if items:
                    items = self._sort_items_by_time(items)
                    if len(items) >= limit:
                        return items[:limit]
                    if self.profile_http_only:
                        return items[:limit]
        except Exception as e:
            logger.info(f"HTTP parse failed for @{username}: {e}. Falling back to Playwright.")

        if self.profile_http_only:
            return []

        # 2) Fallback: Playwright scroll collection.
        items = self._collect_posts_with_playwright(
            url=profile_url,
            target_count=limit,
            max_scrolls=max_scrolls,
            settle_ms=settle_ms,
            scroll_pause_ms=scroll_pause_ms,
            stagnant_limit=stagnant_limit,
        )
        if self.dump_profile_raw:
            try:
                self._dump_profile_debug(username=username, html=self._last_html or "", payloads=self._last_payloads, suffix="pw")
            except Exception:
                pass
        if items:
            items = self._sort_items_by_time(items)
            return items[:limit]

        raise RuntimeError(
            "Could not extract posts from Threads page. "
            "Threads may be blocking automated access; try setting a valid THREADS_COOKIE in .env, "
            "enable proxies, or switch back to offline mode."
        )

    def _sort_items_by_time(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        def _ts(item: Dict[str, Any]) -> float:
            raw = item.get("taken_at") or item.get("timestamp") or item.get("created_at")
            if raw is None:
                return 0.0
            try:
                if isinstance(raw, (int, float)):
                    val = float(raw)
                    if val > 1e11:
                        val = val / 1000.0
                    return val
                # attempt ISO parse
                text = str(raw).strip()
                if text.isdigit():
                    val = float(text)
                    if val > 1e11:
                        val = val / 1000.0
                    return val
                return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
            except Exception:
                return 0.0

        return sorted(items, key=_ts, reverse=True)

    def _extract_items_from_json_payloads(self, payloads: List[Any], fallback_url: str) -> List[Dict[str, Any]]:
        all_items: List[Dict[str, Any]] = []
        for p in payloads:
            try:
                all_items.extend(self._find_post_like_objects(p))
            except Exception:
                continue
        if not all_items:
            return []

        best_by_id: Dict[str, Dict[str, Any]] = {}
        seen_fallback: set[str] = set()
        for obj in all_items:
            pid = obj.get("id") or obj.get("pk") or obj.get("code")
            if pid is None:
                key = json.dumps(obj, sort_keys=True, default=str)[:200]
                if key in seen_fallback:
                    continue
                seen_fallback.add(key)
                best_by_id[key] = self._ensure_item_url(obj, fallback_url=fallback_url)
                continue
            key = str(pid)
            candidate = self._ensure_item_url(obj, fallback_url=fallback_url)
            existing = best_by_id.get(key)
            if existing is None:
                best_by_id[key] = candidate
                continue
            if self._item_has_text(candidate) and not self._item_has_text(existing):
                best_by_id[key] = candidate
        return list(best_by_id.values())

    def _merge_unique_by_id(self, items: List[Dict[str, Any]], fallback_url: str) -> List[Dict[str, Any]]:
        seen: Dict[str, Dict[str, Any]] = {}
        for obj in items:
            pid = obj.get("id") or obj.get("pk") or obj.get("code")
            if pid is None:
                continue
            key = str(pid)
            candidate = self._ensure_item_url(obj, fallback_url=fallback_url)
            existing = seen.get(key)
            if existing is None:
                seen[key] = candidate
                continue
            if self._item_has_text(candidate) and not self._item_has_text(existing):
                seen[key] = candidate
        return list(seen.values())

    def _item_has_text(self, obj: Dict[str, Any]) -> bool:
        text_val = obj.get("text")
        if isinstance(text_val, str) and text_val.strip():
            return True
        caption = obj.get("caption")
        if isinstance(caption, dict):
            cap_text = caption.get("text")
            if isinstance(cap_text, str) and cap_text.strip():
                return True
        elif isinstance(caption, str) and caption.strip():
            return True
        info = obj.get("text_post_app_info") or {}
        fragments = (info.get("text_fragments") or {}).get("fragments")
        if isinstance(fragments, list):
            for frag in fragments:
                if not isinstance(frag, dict):
                    continue
                text = frag.get("plaintext") or frag.get("linkified_web_url")
                if isinstance(text, str) and text.strip():
                    return True
        return False

    def _extract_items_from_threads_html(self, html: str, fallback_url: str) -> List[Dict[str, Any]]:
        """Best-effort extractor.

        Threads is a Next.js site and often embeds JSON in a script tag. We attempt:
        - <script id="__NEXT_DATA__" type="application/json">{...}</script>
        If found, recursively walk the JSON and pull likely post-shaped objects.
        """
        items, _ = self._extract_items_and_payloads_from_threads_html(html, fallback_url=fallback_url)
        return items

    def _extract_items_and_payloads_from_threads_html(
        self, html: str, fallback_url: str
    ) -> tuple[List[Dict[str, Any]], List[Any]]:
        payloads: List[Any] = []

        next_data = self._extract_next_data_json(html)
        if next_data:
            payloads.append(next_data)

        payloads.extend(self._extract_sjs_json_payloads(html))

        if not payloads:
            return [], []

        return self._extract_items_from_json_payloads(payloads, fallback_url=fallback_url), payloads

    def _get_alternate_base_url(self) -> Optional[str]:
        if "threads.net" in self.base_url:
            return "https://www.threads.com"
        if "threads.com" in self.base_url:
            return "https://www.threads.net"
        return None

    def _fetch_profile_alt_host(
        self,
        profile_url: str,
        username: str,
        limit: int,
        user_agent: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        try:
            headers = {"User-Agent": user_agent} if user_agent else None
            html = self._get(profile_url, headers=headers).text
            items, payloads = self._extract_items_and_payloads_from_threads_html(html, fallback_url=profile_url)
            post_urls = self._extract_post_urls_from_html(html, username=username)
            if post_urls:
                fetched = self._fetch_posts_by_urls(
                    post_urls=post_urls,
                    fallback_url=profile_url,
                    limit=limit,
                    user_agent=user_agent,
                )
                if fetched:
                    items = self._merge_unique_by_id(items + fetched, fallback_url=profile_url) if items else fetched
            if items and payloads and len(items) < limit:
                next_urls = self._extract_next_page_urls(payloads)
                if next_urls:
                    extra = self._fetch_items_from_next_urls(
                        next_urls=next_urls,
                        fallback_url=profile_url,
                        limit=limit,
                        user_agent=user_agent,
                    )
                    if extra:
                        items = self._merge_unique_by_id(items + extra, fallback_url=profile_url)
            return items
        except Exception:
            return []

    def _dump_profile_debug(self, username: str, html: str, payloads: List[Any], suffix: str) -> None:
        try:
            safe = "".join(ch for ch in (username or "") if ch.isalnum() or ch in ("_", "-")) or "profile"
            html_path = self.raw_dir / f"raw_profile_{safe}_{suffix}.html"
            with open(html_path, "w", encoding="utf-8") as f:
                f.write(html or "")
            json_path = self.raw_dir / f"raw_profile_{safe}_{suffix}.json"
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump(payloads or [], f, ensure_ascii=False, indent=2)
            logger.info(f"Wrote profile raw dump -> {html_path}")
            logger.info(f"Wrote profile payload dump -> {json_path}")
        except Exception as e:
            logger.warning(f"Failed to write profile raw dump: {e}")

    def _normalize_url_string(self, url: str) -> str:
        if not url:
            return url
        normalized = url.replace("\\u0026", "&").replace("\\u002F", "/").replace("\\/", "/")
        if normalized.startswith("/"):
            return f"{self.base_url}{normalized}"
        return normalized

    def _extract_next_page_urls(self, payloads: List[Any]) -> List[str]:
        next_urls: List[str] = []
        seen: set[str] = set()

        def walk(x: Any):
            if isinstance(x, dict):
                for v in x.values():
                    walk(v)
            elif isinstance(x, list):
                for v in x:
                    walk(v)
            elif isinstance(x, str):
                if "/api/" not in x and "threads.net/api" not in x:
                    return
                if not any(key in x for key in ("max_id=", "cursor=", "after=", "page=", "paging=")):
                    return
                url = self._normalize_url_string(x)
                if url in seen:
                    return
                seen.add(url)
                next_urls.append(url)

        for p in payloads:
            walk(p)

        return next_urls

    def _fetch_items_from_next_urls(
        self,
        next_urls: List[str],
        fallback_url: str,
        limit: int,
        user_agent: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        if not next_urls:
            return []
        items: List[Dict[str, Any]] = []
        max_pages = max(1, self.profile_http_max_pages)
        for url in next_urls[:max_pages]:
            try:
                headers = {"User-Agent": user_agent} if user_agent else None
                resp = self._get(url, headers=headers)
                payload = None
                try:
                    payload = resp.json()
                except Exception:
                    try:
                        payload = json.loads(resp.text)
                    except Exception:
                        payload = None
                if payload is None:
                    continue
                extracted = self._extract_items_from_json_payloads([payload], fallback_url=fallback_url)
                if extracted:
                    items.extend(extracted)
                if len(items) >= limit:
                    break
            except Exception:
                continue
        return items

    def _extract_post_urls_from_html(self, html: str, username: str) -> List[str]:
        safe_user = re.escape((username or "").strip())
        if not safe_user:
            return []
        urls: List[str] = []
        seen: set[str] = set()
        patterns = [
            re.compile(rf"https?://[^\s\"']+/@{safe_user}/post/[A-Za-z0-9_-]+", re.IGNORECASE),
            re.compile(rf"/@{safe_user}/post/[A-Za-z0-9_-]+", re.IGNORECASE),
        ]
        for pattern in patterns:
            for m in pattern.finditer(html):
                url = m.group(0)
                if url.startswith("/"):
                    url = f"{self.base_url}{url}"
                if url in seen:
                    continue
                seen.add(url)
                urls.append(url)
        return urls

    def _extract_post_code_from_url(self, url: str) -> Optional[str]:
        m = re.search(r"/post/([A-Za-z0-9_-]+)", url)
        return m.group(1) if m else None

    def _fetch_posts_by_urls(
        self,
        post_urls: List[str],
        fallback_url: str,
        limit: int,
        user_agent: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        if not post_urls:
            return []
        max_urls = int(self.settings.get("profile_post_page_fetch_max") or max(limit * 2, 20))
        max_urls = max(1, max_urls)
        items: List[Dict[str, Any]] = []
        for url in post_urls[:max_urls]:
            try:
                headers = {"User-Agent": user_agent} if user_agent else None
                html = self._get(url, headers=headers).text
                candidates = self._extract_items_from_threads_html(html, fallback_url=url)
                if not candidates:
                    continue
                code = self._extract_post_code_from_url(url)
                chosen = None
                if code:
                    for obj in candidates:
                        pid = obj.get("code") or obj.get("shortcode") or obj.get("short_code") or obj.get("id") or obj.get("pk")
                        if pid is not None and str(pid) == str(code):
                            chosen = obj
                            break
                        obj_url = (obj.get("url") or obj.get("permalink") or obj.get("permalink_url") or "").strip()
                        if obj_url and code in obj_url:
                            chosen = obj
                            break
                if not chosen and len(candidates) == 1:
                    chosen = candidates[0]
                if chosen:
                    items.append(self._ensure_item_url(chosen, fallback_url=fallback_url))
            except Exception:
                continue
        return items

    def _extract_next_data_json(self, html: str) -> Optional[Dict[str, Any]]:
        # Non-greedy capture between script tags.
        m = re.search(
            r"<script[^>]*id=\"__NEXT_DATA__\"[^>]*>(?P<json>\{.*?\})</script>",
            html,
            flags=re.DOTALL,
        )
        if not m:
            return None
        try:
            return json.loads(m.group("json"))
        except Exception:
            return None

    def _extract_sjs_json_payloads(self, html: str) -> List[Any]:
        """Extract JSON payloads embedded in script tags (e.g., data-sjs)."""
        payloads: List[Any] = []
        pattern = re.compile(r"<script[^>]*type=['\"]application/json['\"][^>]*>", re.IGNORECASE)
        for m in pattern.finditer(html):
            start = m.end()
            end = html.find("</script>", start)
            if end == -1:
                continue
            raw = html[start:end].strip()
            if not raw:
                continue
            try:
                payloads.append(json.loads(raw))
            except Exception:
                continue
        return payloads

    def _find_post_like_objects(self, node: Any) -> List[Dict[str, Any]]:
        """Walk arbitrary JSON and return dicts that look like Threads posts."""
        found: List[Dict[str, Any]] = []

        def is_post_dict(d: Dict[str, Any]) -> bool:
            # Heuristics:
            # - must have an id-ish key
            # - must also have *some* content signal (caption/text) or metadata (timestamp/metrics)
            if not any(k in d for k in ("id", "pk", "code")):
                return False

            text_val = d.get("text")
            if isinstance(text_val, str) and text_val.strip():
                return True

            caption = d.get("caption")
            if isinstance(caption, dict):
                cap_text = caption.get("text")
                if isinstance(cap_text, str) and cap_text.strip():
                    return True
            elif isinstance(caption, str) and caption.strip():
                return True

            has_ts = any(k in d and d.get(k) not in (None, "") for k in ("taken_at", "timestamp", "created_at"))
            has_metrics = any(k in d for k in ("like_count", "likes", "comment_count", "replies", "repost_count", "reposts"))
            return bool(has_ts or has_metrics)

        def walk(x: Any):
            if isinstance(x, dict):
                # common nesting: avoid wrapping the post, return the post dict itself to prevent duplicates
                if "post" in x and isinstance(x.get("post"), dict) and is_post_dict(x["post"]):
                    found.append(x["post"])
                if is_post_dict(x):
                    found.append(x)
                for k, v in x.items():
                    # Don't recursively walk the same post again after adding it.
                    if k == "post" and isinstance(v, dict) and is_post_dict(v):
                        continue
                    walk(v)
            elif isinstance(x, list):
                for v in x:
                    walk(v)

        walk(node)
        return found

    def _ensure_item_url(self, obj: Dict[str, Any], fallback_url: str) -> Dict[str, Any]:
        """Ensure the item has a permalink-like URL when possible."""
        url = (obj.get("url") or obj.get("permalink") or obj.get("permalink_url") or "").strip()
        if url and ("/post/" in url or "/t/" in url):
            return {**obj, "url": url}

        username = obj.get("username")
        if not username:
            user_obj = obj.get("user") or {}
            username = user_obj.get("username") or user_obj.get("user_name")

        code = obj.get("code") or obj.get("shortcode") or obj.get("short_code") or obj.get("post_code")
        if code and username:
            return {**obj, "url": f"{self.base_url}/@{username}/post/{code}"}

        pid = obj.get("id") or obj.get("pk")
        if pid and username:
            return {**obj, "url": f"{self.base_url}/@{username}/post/{pid}"}

        if url:
            return {**obj, "url": url}

        return {**obj, "url": fallback_url}

    def _resolve_thread_url(self, thread: Dict[str, Any], username: str) -> Optional[str]:
        url = (thread.get("url") or thread.get("permalink") or thread.get("permalink_url") or "").strip()
        if url and ("/post/" in url or "/t/" in url or re.search(r"/@[A-Za-z0-9_.-]+/post/", url)):
            return url

        code = thread.get("code") or thread.get("shortcode") or thread.get("short_code")
        if code and username:
            return f"{self.base_url}/@{username}/post/{code}"

        pid = thread.get("id") or thread.get("pk")
        if pid and username:
            return f"{self.base_url}/@{username}/post/{pid}"

        return None

    @dataclass(frozen=True)
    class _PlaywrightProxy:
        server: str
        username: Optional[str] = None
        password: Optional[str] = None

        def to_dict(self) -> Dict[str, str]:
            d: Dict[str, str] = {"server": self.server}
            if self.username:
                d["username"] = self.username
            if self.password:
                d["password"] = self.password
            return d

    def _to_playwright_proxy(self, proxy: Optional[Dict[str, str]]) -> Optional[Dict[str, str]]:
        if not proxy:
            return None
        raw = proxy.get("https") or proxy.get("http")
        if not raw:
            return None
        parsed = urlparse(raw)
        if not parsed.scheme or not parsed.hostname:
            return None
        server = f"{parsed.scheme}://{parsed.hostname}:{parsed.port}" if parsed.port else f"{parsed.scheme}://{parsed.hostname}"
        return self._PlaywrightProxy(server=server, username=parsed.username, password=parsed.password).to_dict()

    def _cookie_header_to_cookie_list(self, cookie_header: str) -> List[Dict[str, Any]]:
        cookie_header = (cookie_header or "").strip()
        if not cookie_header:
            return []
        cookies: List[Dict[str, Any]] = []
        # Very basic parse: key=value; key2=value2
        parts = [p.strip() for p in cookie_header.split(";") if p.strip()]
        for part in parts:
            if "=" not in part:
                continue
            name, value = part.split("=", 1)
            name = name.strip()
            value = value.strip()
            if not name:
                continue
            cookies.append(
                {
                    "name": name,
                    "value": value,
                    "domain": ".threads.net",
                    "path": "/",
                }
            )
        return cookies

    def _render_profile_with_playwright(self, url: str) -> tuple[str, List[Any]]:
        try:
            from playwright.sync_api import sync_playwright
        except Exception as e:
            raise RuntimeError(
                "Playwright is required for online mode fallback. Install it with: pip install playwright; "
                "then run: playwright install chromium"
            ) from e

        proxy = self._proxy_manager.get_proxy() if self._proxy_manager else None
        pw_proxy = self._to_playwright_proxy(proxy)

        cookie_header = self._session.headers.get("Cookie", "")
        cookies = self._cookie_header_to_cookie_list(cookie_header)

        json_payloads: List[Any] = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, proxy=pw_proxy)
            context = browser.new_context(
                user_agent=self._session.headers.get("User-Agent"),
                viewport={"width": 1280, "height": 900},
            )
            if cookies:
                context.add_cookies(cookies)

            page = context.new_page()

            def on_response(resp):
                try:
                    if len(json_payloads) >= 30:
                        return
                    rurl = resp.url or ""
                    if "graphql" not in rurl and "/api/" not in rurl:
                        return
                    if resp.status != 200:
                        return
                    payload = None
                    try:
                        payload = resp.json()
                    except Exception:
                        try:
                            payload = json.loads(resp.text())
                        except Exception:
                            return
                    json_payloads.append(payload)
                except Exception:
                    return

            page.on("response", on_response)

            # networkidle can hang; prefer domcontentloaded with short settling wait
            page.goto(url, wait_until="domcontentloaded", timeout=self.timeout * 1000)
            page.wait_for_timeout(2500)

            # small scroll to trigger timeline loading (best-effort)
            try:
                page.mouse.wheel(0, 1200)
                page.wait_for_timeout(1500)
            except Exception:
                pass

            html = page.content()
            context.close()
            browser.close()
            return html, json_payloads

    def _collect_posts_with_playwright(
        self,
        url: str,
        target_count: int,
        max_scrolls: int,
        settle_ms: int,
        scroll_pause_ms: int,
        stagnant_limit: int,
        use_persistent_context: Optional[bool] = None,
    ) -> List[Dict[str, Any]]:
        """Collect post-like objects by rendering and scrolling.

        Threads typically loads timeline batches via JSON (often GraphQL). We capture those
        responses and keep scrolling until we have enough unique post ids or the page stops
        producing new items.
        """
        try:
            from playwright.sync_api import sync_playwright
        except Exception as e:
            raise RuntimeError(
                "Playwright is required for online mode. Install it with: pip install playwright; "
                "then run: playwright install chromium"
            ) from e

        proxy = self._proxy_manager.get_proxy() if self._proxy_manager else None
        pw_proxy = self._to_playwright_proxy(proxy)

        cookie_header = self._session.headers.get("Cookie", "")
        cookies = self._cookie_header_to_cookie_list(cookie_header)

        posts_by_id: Dict[str, Dict[str, Any]] = {}
        json_payloads: List[Any] = []

        def ingest_payload(payload: Any):
            try:
                for obj in self._find_post_like_objects(payload):
                    pid = obj.get("id") or obj.get("pk") or obj.get("code")
                    if pid is None:
                        continue
                    key = str(pid)
                    if key not in posts_by_id:
                        posts_by_id[key] = self._ensure_item_url(obj, fallback_url=url)
            except Exception:
                return

        with sync_playwright() as p:
            browser = None
            context = None
            page = None

            # If a user data dir is configured, we use a persistent context.
            # This lets you log in once (with headless=false) and then reuse the session.
            use_persistent = self.playwright_user_data_dir if use_persistent_context is None else use_persistent_context
            if use_persistent:
                user_data_dir = str(Path(self.playwright_user_data_dir).expanduser().resolve())
                Path(user_data_dir).mkdir(parents=True, exist_ok=True)
                context = p.chromium.launch_persistent_context(
                    user_data_dir=user_data_dir,
                    headless=self.playwright_headless,
                    proxy=pw_proxy,
                    viewport={"width": 1280, "height": 900},
                    user_agent=self._session.headers.get("User-Agent"),
                )
                if cookies:
                    context.add_cookies(cookies)
                page = context.new_page()
            else:
                browser = p.chromium.launch(headless=self.playwright_headless, proxy=pw_proxy)
                context = browser.new_context(
                    user_agent=self._session.headers.get("User-Agent"),
                    viewport={"width": 1280, "height": 900},
                )
                if cookies:
                    context.add_cookies(cookies)
                page = context.new_page()

            def on_response(resp):
                try:
                    rurl = resp.url or ""
                    if "graphql" not in rurl and "/api/" not in rurl:
                        return
                    if resp.status != 200:
                        return
                    payload = None
                    try:
                        payload = resp.json()
                    except Exception:
                        try:
                            payload = json.loads(resp.text())
                        except Exception:
                            return
                    # keep a few payloads around for debugging/secondary parsing
                    if len(json_payloads) < 120:
                        json_payloads.append(payload)
                    ingest_payload(payload)
                except Exception:
                    return

            page.on("response", on_response)

            page.goto(url, wait_until="domcontentloaded", timeout=self.timeout * 1000)
            page.wait_for_timeout(settle_ms)

            last_count = len(posts_by_id)
            stagnant_loops = 0
            try:
                last_height = page.evaluate("document.body.scrollHeight")
            except Exception:
                last_height = None
            stagnant_height = 0

            for _ in range(max_scrolls):
                if len(posts_by_id) >= target_count:
                    break

                try:
                    page.evaluate("window.scrollBy(0, document.body.scrollHeight)")
                    page.wait_for_timeout(50)
                    page.mouse.wheel(0, 1600)
                except Exception:
                    pass
                page.wait_for_timeout(scroll_pause_ms)
                try:
                    page.wait_for_load_state("networkidle", timeout=1500)
                except Exception:
                    pass

                # If the page isn't yielding anything new, stop after a few tries.
                current = len(posts_by_id)
                if current <= last_count:
                    stagnant_loops += 1
                else:
                    stagnant_loops = 0
                    last_count = current
                try:
                    current_height = page.evaluate("document.body.scrollHeight")
                except Exception:
                    current_height = None
                if current_height is not None and last_height is not None:
                    if current_height <= last_height:
                        stagnant_height += 1
                    else:
                        stagnant_height = 0
                        last_height = current_height
                if stagnant_loops >= stagnant_limit and stagnant_height >= stagnant_limit:
                    break

            html = page.content()
            context.close()
            if browser is not None:
                browser.close()

        # stash for debugging
        self._last_payloads = json_payloads
        self._last_html = html

        # Always merge HTML-extracted items to avoid missing initial posts.
        items: List[Dict[str, Any]] = []
        if posts_by_id:
            items.extend(list(posts_by_id.values()))

        html_items = self._extract_items_from_threads_html(html, fallback_url=url)
        if html_items:
            items.extend(html_items)

        if json_payloads:
            payload_items = self._extract_items_from_json_payloads(json_payloads, fallback_url=url)
            if payload_items:
                items.extend(payload_items)

        if items:
            merged = self._merge_unique_by_id(items, fallback_url=url)
            return merged[:target_count]

        return []

    def _collect_thread_replies_with_playwright(self, url: str, thread_id: str, target_count: int) -> List[Dict[str, Any]]:
        # Tuning knobs (optional in settings.yaml)
        max_scrolls = int(self.settings.get("replies_max_scrolls", self.settings.get("max_scrolls", 20)) or 20)
        scroll_pause_ms = int(self.settings.get("replies_scroll_pause_ms", self.settings.get("scroll_pause_ms", 1200)) or 1200)
        settle_ms = int(self.settings.get("replies_page_settle_ms", self.settings.get("page_settle_ms", 2500)) or 2500)
        stagnant_limit = int(self.settings.get("replies_stagnant_scrolls", self.settings.get("stagnant_scrolls", 3)) or 3)

        use_persistent = bool(self.settings.get("replies_use_persistent_profile", False))
        items = self._collect_posts_with_playwright(
            url=url,
            target_count=target_count + 1,
            max_scrolls=max_scrolls,
            settle_ms=settle_ms,
            scroll_pause_ms=scroll_pause_ms,
            stagnant_limit=stagnant_limit,
            use_persistent_context=use_persistent,
        )

        if self.dump_replies_raw:
            try:
                dump_path = self.raw_dir / f"raw_replies_{thread_id}.json"
                with open(dump_path, "w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "url": url,
                            "thread_id": thread_id,
                            "payloads": self._last_payloads,
                        },
                        f,
                        ensure_ascii=False,
                        indent=2,
                    )
                html_path = self.raw_dir / f"raw_replies_{thread_id}.html"
                if self._last_html:
                    with open(html_path, "w", encoding="utf-8") as f:
                        f.write(self._last_html)
                logger.info(f"Wrote reply raw dump -> {dump_path}")
            except Exception as e:
                logger.warning(f"Failed to write reply raw dump for {thread_id}: {e}")

        if not items:
            return []

        if self._last_html and '"is_logged_out":true' in self._last_html:
            logger.warning(
                "Replies page appears to be logged-out. Threads does not return replies when logged out; "
                "login with a persistent profile or set THREADS_COOKIE to fetch replies."
            )

        # Filter out the root thread post itself and keep only reply-shaped items.
        replies = self._filter_reply_items(items=items, thread_id=thread_id)
        return replies[:target_count]

    @retry((requests.RequestException,), tries=3, delay=1.0, backoff=2.0)
    def _get(self, url: str, headers: Optional[Dict[str, str]] = None) -> requests.Response:
        proxies = self._proxy_manager.get_proxy() if self._proxy_manager else None
        if headers:
            merged = {**self._session.headers, **headers}
            resp = self._session.get(url, timeout=self.timeout, proxies=proxies, headers=merged)
        else:
            resp = self._session.get(url, timeout=self.timeout, proxies=proxies)
        resp.raise_for_status()
        # light pacing to avoid tight loops
        time.sleep(0.1)
        return resp
