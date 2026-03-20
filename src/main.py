import argparse
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import List, Dict, Any
import yaml
from dotenv import load_dotenv
# Local imports
from scraper.threads_scraper import ThreadsScraper
from scraper.parser import ThreadsParser
from scraper.exporter import Exporter
from scraper.utils.logger import get_logger
ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
OUTPUT_DIR = ROOT / "output"
CONFIG_DIR = ROOT / "config"
logger = get_logger(__name__)
def load_settings(config_path: Path) -> Dict[str, Any]:
    with open(config_path, "r", encoding="utf-8") as f:
        settings = yaml.safe_load(f)
    return settings
def ensure_dirs():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "raw").mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "processed").mkdir(parents=True, exist_ok=True)
def parse_args(default_usernames: List[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Threads Scraper — scrape Threads posts for given usernames."
    )
    parser.add_argument(
        "-u",
        "--usernames",
        nargs="+",
        help="Threads usernames to scrape (without @). Defaults to settings.yaml",
        default=default_usernames,
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Force offline mode (use local sample dump).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=50,
        help="Max number of threads per user to collect (if supported by endpoint).",
    )
    parser.add_argument(
        "--post-url",
        type=str,
        default=None,
        help="Scrape a single post and its replies by providing the post URL.",
    )

    parser.add_argument(
        "--login",
        action="store_true",
        help="Open a real browser to login and save a persistent session (requires profile dir).",
    )
    parser.add_argument(
        "--profile-dir",
        type=str,
        default=None,
        help="Path to persistent Playwright profile directory (defaults to data/playwright-profile).",
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="Run Playwright with a visible browser window (useful for debugging).",
    )

    parser.add_argument(
        "--keep-empty",
        action="store_true",
        help="Keep items with empty text/caption (media-only posts or non-post objects).",
    )
    return parser.parse_args()
def main():
    load_dotenv()  # load .env if present
    ensure_dirs()
    settings_path = CONFIG_DIR / "settings.yaml"
    settings = load_settings(settings_path)
    args = parse_args(settings.get("usernames", []))
    post_url = (args.post_url or "").strip()
    if not args.usernames and not post_url:
        logger.error("No usernames provided via CLI or settings.yaml")
        sys.exit(1)
    # Merge CLI overrides into settings
    settings["use_offline"] = args.offline or settings.get("use_offline", False)
    settings["limit"] = args.limit

    # Playwright session/profile options
    if args.profile_dir:
        settings["playwright_user_data_dir"] = args.profile_dir
    if args.headed:
        settings["playwright_headless"] = False

    # Dedicated login flow: open browser, let user login, then exit.
    if args.login:
        settings.setdefault("playwright_user_data_dir", str(DATA_DIR / "playwright-profile"))
        settings["playwright_headless"] = False
        scraper = ThreadsScraper(
            settings=settings,
            config_dir=CONFIG_DIR,
            data_dir=DATA_DIR,
        )
        scraper.open_login()
        logger.info("Login flow complete. Re-run without --login to scrape using the saved session.")
        return
    scraper = ThreadsScraper(
        settings=settings,
        config_dir=CONFIG_DIR,
        data_dir=DATA_DIR,
    )
    parser = ThreadsParser()
    exporter = Exporter(output_dir=OUTPUT_DIR, data_dir=DATA_DIR)
    thread_results: List[Dict[str, Any]] = []
    if post_url:
        if settings.get("use_offline", False):
            logger.error("Post URL mode does not support offline data. Disable --offline to proceed.")
            sys.exit(1)
        logger.info(f"Collecting post from URL (offline={settings['use_offline']})")
        raw_post = scraper.fetch_post_by_url(post_url=post_url)
        if not raw_post:
            logger.warning("No post data collected from the provided URL. Exiting.")
            sys.exit(0)
        if settings.get("dump_raw_items", False):
            code_match = re.search(r"/post/([A-Za-z0-9_-]+)", post_url)
            safe_code = code_match.group(1) if code_match else "post"
            dump_path = DATA_DIR / "raw" / f"raw_post_{safe_code}.json"
            try:
                with open(dump_path, "w", encoding="utf-8") as f:
                    json.dump(raw_post, f, ensure_ascii=False, indent=2)
                logger.info(f"Wrote raw dump -> {dump_path}")
            except Exception as e:
                logger.warning(f"Failed to write raw dump for post: {e}")
        user_match = re.search(r"/@([^/]+)/post/", post_url)
        default_username = user_match.group(1) if user_match else ""
        parsed_post = parser.parse_item(raw_post, default_username=default_username)
        if not parsed_post:
            logger.warning("Failed to parse the post from the provided URL. Exiting.")
            sys.exit(0)
        if not args.keep_empty and not (parsed_post.get("text") or "").strip():
            logger.warning("Post text is empty and --keep-empty was not set. Exiting.")
            sys.exit(0)
        thread_results.append(parsed_post)
    else:
        for username in args.usernames:
            try:
                logger.info(f"Collecting threads for @{username} (offline={settings['use_offline']})")
                raw_items = scraper.fetch_user_threads(username=username, limit=settings["limit"])
                if settings.get("dump_raw_items", False):
                    dump_path = DATA_DIR / "raw" / f"raw_{username}.json"
                    try:
                        with open(dump_path, "w", encoding="utf-8") as f:
                            json.dump(raw_items, f, ensure_ascii=False, indent=2)
                        logger.info(f"Wrote raw dump -> {dump_path}")
                    except Exception as e:
                        logger.warning(f"Failed to write raw dump for @{username}: {e}")
                parsed_items = [parser.parse_item(item, default_username=username) for item in raw_items]
                parsed_items = [p for p in parsed_items if p]  # drop None
                if not args.keep_empty:
                    parsed_items = [p for p in parsed_items if (p.get("text") or "").strip()]
                thread_results.extend(parsed_items)
            except Exception as e:
                logger.exception(f"Failed to collect for @{username}: {e}")
    if not thread_results:
        logger.warning("No results collected. Exiting.")
        sys.exit(0)

    reply_results: List[Dict[str, Any]] = []
    scrape_replies = bool(settings.get("scrape_replies", False)) or bool(post_url)
    if scrape_replies:
        threads_with_replies = []
        skipped_zero = 0
        skip_zero = bool(settings.get("skip_zero_replies", False))
        for thread in thread_results:
            rc = thread.get("reply_count")
            if isinstance(rc, str) and rc.isdigit():
                rc = int(rc)
            if skip_zero and isinstance(rc, int) and rc == 0:
                skipped_zero += 1
                continue
            threads_with_replies.append(thread)

        if threads_with_replies:
            max_workers = int(settings.get("replies_workers") or 4)
            max_workers = max(1, min(max_workers, 16))
            if settings.get("replies_use_persistent_profile", False) and settings.get("playwright_user_data_dir"):
                if max_workers != 1:
                    logger.warning("Persistent Playwright profile cannot be used in parallel. Forcing replies_workers=1.")
                max_workers = 1
            logger.info(
                f"Scraping replies for {len(threads_with_replies)} threads in parallel (workers={max_workers}, skipped_zero={skipped_zero}, skip_zero={skip_zero})..."
            )

            def _scrape_one(thread_item: Dict[str, Any]) -> List[Dict[str, Any]]:
                local_scraper = ThreadsScraper(
                    settings=settings,
                    config_dir=CONFIG_DIR,
                    data_dir=DATA_DIR,
                )
                raw_replies = local_scraper.fetch_thread_replies(
                    thread=thread_item,
                    default_username=thread_item.get("username") or "",
                    limit=settings.get("replies_limit"),
                )
                parsed_replies = [
                    parser.parse_item(item, default_username=thread_item.get("username") or "") for item in raw_replies
                ]
                parsed_replies = [p for p in parsed_replies if p]
                if not args.keep_empty:
                    parsed_replies = [p for p in parsed_replies if (p.get("text") or "").strip()]
                for reply in parsed_replies:
                    reply["in_reply_to_id"] = thread_item.get("id")
                    reply["in_reply_to_url"] = thread_item.get("url")
                return parsed_replies

            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = {executor.submit(_scrape_one, t): t for t in threads_with_replies}
                for fut in as_completed(futures):
                    thread_item = futures[fut]
                    try:
                        reply_results.extend(fut.result())
                    except Exception as e:
                        logger.exception(f"Failed to collect replies for thread {thread_item.get('id')}: {e}")
        else:
            logger.info("Skipping replies: no eligible threads.")
    # Export to /output
    thread_columns = ["id", "username", "text", "like_count", "reply_count", "repost_count", "created_at", "url"]
    json_path = exporter.to_json(thread_results, filename="threads_results.json")
    csv_path = exporter.to_csv(thread_results, filename="threads_results.csv", columns=thread_columns)
    # Also create a processed/clean_threads.csv for convenience
    processed_path = exporter.to_csv(
        thread_results,
        filename="clean_threads.csv",
        subdir="data/processed",
        columns=thread_columns,
    )
    logger.info(f"Wrote JSON -> {json_path}")
    logger.info(f"Wrote CSV  -> {csv_path}")
    logger.info(f"Wrote processed CSV -> {processed_path}")

    reply_json_path = None
    reply_csv_path = None
    if reply_results:
        reply_columns = [
            "id",
            "username",
            "text",
            "like_count",
            "reply_count",
            "repost_count",
            "created_at",
            "url",
            "in_reply_to_id",
            "in_reply_to_url",
        ]
        reply_json_path = exporter.to_json(reply_results, filename="threads_replies.json")
        reply_csv_path = exporter.to_csv(reply_results, filename="threads_replies.csv", columns=reply_columns)
        logger.info(f"Wrote replies JSON -> {reply_json_path}")
        logger.info(f"Wrote replies CSV  -> {reply_csv_path}")

    # Per-username nested output (threads with replies under each post)
    replies_by_parent: Dict[str, List[Dict[str, Any]]] = {}
    for reply in reply_results:
        parent_id = reply.get("in_reply_to_id")
        if not parent_id:
            continue
        replies_by_parent.setdefault(str(parent_id), []).append(reply)

    threads_by_user: Dict[str, List[Dict[str, Any]]] = {}
    for thread in thread_results:
        uname = thread.get("username") or ""
        if not uname:
            continue
        thread_with_replies = {**thread, "replies": replies_by_parent.get(str(thread.get("id")), [])}
        threads_by_user.setdefault(uname, []).append(thread_with_replies)

    for uname, items in threads_by_user.items():
        nested_payload = {"username": uname, "threads": items}
        filename = f"threads_{uname}.json"
        nested_path = exporter.to_json(nested_payload, filename=filename)
        logger.info(f"Wrote per-user nested JSON -> {nested_path}")
    # Print a short completion message with summary stats
    users = sorted({r["username"] for r in thread_results})
    logger.info(
        json.dumps(
            {
                "users": users,
                "total_threads": len(thread_results),
                "total_replies": len(reply_results),
                "output_json": str(json_path),
                "output_csv": str(csv_path),
                "replies_json": str(reply_json_path) if reply_json_path else None,
                "replies_csv": str(reply_csv_path) if reply_csv_path else None,
            },
            indent=2,
        )
    )
if __name__ == "__main__":
    main()
