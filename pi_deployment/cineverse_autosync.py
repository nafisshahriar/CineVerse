#!/usr/bin/env python3
"""
CineVerse automated nightly sync for Raspberry Pi:
1. Root/parent-directory health check + incremental crawl (`crawl_h5ai`)
2. Existence verification (HEAD / Range GET) + safe dead-movie pruning with circuit breaker
3. Bounded TMDB metadata enrichment (`update_all --skip-crawl`)
4. Weekly official IMDb ratings & votes refresh (`sync_imdb_datasets --ratings-only`)
"""
import argparse
import fcntl
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone as dt_timezone

PROJECT_DIR = os.getenv("CINEVERSE_DIR", "/home/nafis-pi/CineVerse")
LOCK_FILE = "/tmp/cineverse_autosync.lock"


def check_media_url(url: str, headers: dict, local_state: threading.local) -> tuple[str, int | None, str]:
    """Return ('alive'|'missing'|'error', status_code, detail)."""
    import requests

    sess = getattr(local_state, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.headers.update(headers)
        local_state.session = sess

    try:
        resp = sess.head(url, timeout=6, allow_redirects=True)
        code = resp.status_code
        resp.close()
        if code in (405, 501):
            r_get = sess.get(url, headers={**headers, "Range": "bytes=0-0"}, timeout=6, allow_redirects=True, stream=True)
            code = r_get.status_code
            r_get.close()
    except Exception as exc:
        return "error", None, str(exc)[:120]

    if code in (200, 206):
        return "alive", code, ""
    if code in (404, 410):
        return "missing", code, ""
    return "error", code, f"HTTP {code}"


def main() -> int:
    parser = argparse.ArgumentParser(description="CineVerse root crawl, existence check, and metadata sync")
    parser.add_argument("--skip-crawl", action="store_true", help="Skip root directory crawling")
    parser.add_argument("--skip-verify", action="store_true", help="Skip dead-link existence checks")
    parser.add_argument("--skip-metadata", action="store_true", help="Skip TMDB metadata enrichment")
    parser.add_argument("--skip-imdb-ratings", action="store_true", help="Skip weekly IMDb ratings/votes sync")
    parser.add_argument("--skip-tv-crawl", action="store_true", help="Skip incremental TV series crawl & enrichment")
    parser.add_argument("--force-imdb-ratings", action="store_true", help="Force IMDb ratings/votes sync today")
    parser.add_argument("--verify-limit", type=int, default=400, help="Max movies to check per source")
    parser.add_argument("--metadata-limit", type=int, default=100, help="Max TMDB updates per run")
    parser.add_argument("--dry-run", action="store_true", help="Report deletions without removing DB rows")
    args = parser.parse_args()

    # Non-blocking single-instance lock
    lock_fp = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("[SKIP] Another cineverse_autosync.py instance is already running.", flush=True)
        return 0

    if PROJECT_DIR not in sys.path:
        sys.path.insert(0, PROJECT_DIR)
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "moviedash.settings")

    import django
    django.setup()

    from django.core.management import call_command
    from django.db import close_old_connections
    from django.db.models import F
    from django.utils import timezone
    from movies.cache_utils import invalidate_catalog_cache
    from movies.models import MediaSource, Movie
    from movies.services import reconcile_copy_groups
    from movies.utils import CRAWL_HEADERS, list_h5ai_directory

    print(
        f"=== CineVerse AutoSync started at {timezone.now().isoformat()} "
        f"(dry_run={args.dry_run}, verify_limit={args.verify_limit}, metadata_limit={args.metadata_limit}) ===",
        flush=True,
    )

    close_old_connections()
    sources = list(MediaSource.objects.filter(is_active=True).order_by("id"))
    if not sources:
        print("[WARN] No active MediaSource rows found.", flush=True)
        return 0

    healthy_sources = []
    summary = {}

    # Stage 1: Root/Parent Directory Health Check & Incremental Crawl
    for src in sources:
        s_stats = {"url": src.url, "root_ok": False, "crawled": False, "checked": 0, "alive": 0, "missing": 0, "pruned": 0, "errors": 0}
        summary[src.name] = s_stats
        print(f"\n--- Source: {src.name} ({src.url}) ---", flush=True)
        try:
            items = list_h5ai_directory(src.url, timeout=10)
        except Exception as exc:
            print(f"  [WARN] Root unreachable, skipping crawl & verify: {exc}", flush=True)
            continue

        if not items:
            print("  [WARN] Root returned 0 items, skipping crawl & verify to protect catalog.", flush=True)
            continue

        s_stats["root_ok"] = True
        healthy_sources.append(src)
        print(f"  [OK] Root healthy ({len(items)} top-level items).", flush=True)

        if not args.skip_crawl:
            close_old_connections()
            try:
                call_command("crawl_h5ai", url=src.url, source=src.name, timeout=10)
                s_stats["crawled"] = True
            except Exception as exc:
                print(f"  [ERROR] crawl_h5ai failed for {src.name}: {exc}", flush=True)
        else:
            print("  [SKIP] Crawl skipped (--skip-crawl).", flush=True)

    # Stage 2: Existence Verification & Safe Dead-Movie Pruning
    if not args.skip_verify:
        local_state = threading.local()
        for src in healthy_sources:
            s_stats = summary[src.name]
            close_old_connections()
            batch = list(
                Movie.objects.filter(source=src.name)
                .order_by(F("last_crawled").asc(nulls_first=True), "id")
                .values("id", "title", "clean_title", "file_url", "group_key")[: args.verify_limit]
            )
            if not batch:
                print(f"\n[VERIFY] {src.name}: no movies to verify.", flush=True)
                continue

            print(f"\n[VERIFY] {src.name}: checking {len(batch)} movie URLs...", flush=True)
            alive_ids = []
            missing_rows = []
            errors = 0

            with ThreadPoolExecutor(max_workers=4) as pool:
                future_map = {
                    pool.submit(check_media_url, row["file_url"], CRAWL_HEADERS, local_state): row
                    for row in batch
                }
                for fut in as_completed(future_map):
                    row = future_map[fut]
                    status, code, _detail = fut.result()
                    if status == "alive":
                        alive_ids.append(row["id"])
                    elif status == "missing":
                        missing_rows.append((row, code))
                    else:
                        errors += 1

            s_stats["checked"] = len(batch)
            s_stats["alive"] = len(alive_ids)
            s_stats["missing"] = len(missing_rows)
            s_stats["errors"] = errors

            now = timezone.now()
            close_old_connections()
            if alive_ids:
                Movie.objects.filter(id__in=alive_ids).update(last_crawled=now)

            if missing_rows:
                ratio = len(missing_rows) / max(1, len(batch))
                try:
                    recheck = list_h5ai_directory(src.url, timeout=10)
                    root_still_ok = bool(recheck)
                except Exception as exc:
                    root_still_ok = False
                    print(f"  [ABORT PRUNE] Root re-check failed for {src.name}: {exc}", flush=True)

                if not root_still_ok:
                    print(f"  [ABORT PRUNE] Skipping delete for {len(missing_rows)} missing row(s) on {src.name}.", flush=True)
                elif ratio > 0.15:
                    print(
                        f"  [CIRCUIT BREAKER] {len(missing_rows)}/{len(batch)} ({ratio:.1%}) returned 404/410 on {src.name}. "
                        "Aborting pruning to prevent mass deletion (possible server path change).",
                        flush=True,
                    )
                else:
                    for row, code in missing_rows:
                        label = row["clean_title"] or row["title"]
                        action = "WOULD PRUNE" if args.dry_run else "PRUNING"
                        print(f"  [{action}] ({code}) {label} -> {row['file_url']}", flush=True)
                    if not args.dry_run:
                        del_ids = [row["id"] for row, _ in missing_rows]
                        touched_keys = {row["group_key"] for row, _ in missing_rows if row.get("group_key")}
                        deleted, _ = Movie.objects.filter(id__in=del_ids).delete()
                        s_stats["pruned"] = len(del_ids)
                        if touched_keys:
                            reconcile_copy_groups(group_keys=touched_keys)
                        invalidate_catalog_cache()
                        print(f"  [OK] Deleted {len(del_ids)} dead movie row(s) ({deleted} total objects).", flush=True)

            print(
                f"  [VERIFY DONE] {src.name}: checked={s_stats['checked']} alive={s_stats['alive']} "
                f"missing={s_stats['missing']} pruned={s_stats['pruned']} errors={s_stats['errors']}",
                flush=True,
            )
    else:
        print("\n[SKIP] Existence verification skipped (--skip-verify).", flush=True)

    # Stage 3: Bounded TMDB Metadata Enrichment
    if not args.skip_metadata:
        print(f"\n[METADATA] Running bounded update_all (limit={args.metadata_limit})...", flush=True)
        close_old_connections()
        try:
            call_command("update_all", skip_crawl=True, limit=args.metadata_limit, delay=0.3)
        except Exception as exc:
            print(f"  [ERROR] update_all failed: {exc}", flush=True)
    else:
        print("\n[SKIP] Metadata enrichment skipped (--skip-metadata).", flush=True)

    # Stage 4: Weekly Official IMDb Ratings & Vote Count Refresh (Sundays UTC)
    is_sunday = datetime.now(dt_timezone.utc).weekday() == 6
    if not args.skip_imdb_ratings and (is_sunday or args.force_imdb_ratings):
        print("\n[IMDB SYNC] Running official IMDb title.ratings refresh...", flush=True)
        close_old_connections()
        try:
            sync_args = ["--ratings-only"]
            if args.dry_run:
                sync_args.append("--dry-run")
            call_command("sync_imdb_datasets", *sync_args)
        except Exception as exc:
            print(f"  [ERROR] sync_imdb_datasets failed: {exc}", flush=True)

    # Stage 5: Incremental TV Series discovery, episode indexing & metadata sync
    if not args.skip_tv_crawl and not args.dry_run:
        print("\n[TV SYNC] Running bounded crawl_tv_series (limit=150 episodes, workers=4)...", flush=True)
        close_old_connections()
        try:
            call_command("crawl_tv_series", timeout=10, workers=4, limit=150)
        except Exception as exc:
            print(f"  [ERROR] crawl_tv_series failed: {exc}", flush=True)

        if not args.skip_metadata:
            print("[TV SYNC] Running bounded fetch_tv_metadata (limit=60, workers=2)...", flush=True)
            close_old_connections()
            try:
                call_command("fetch_tv_metadata", limit=60, workers=2, delay=0.25)
            except Exception as exc:
                print(f"  [ERROR] fetch_tv_metadata failed: {exc}", flush=True)

        if not args.skip_imdb_ratings and (is_sunday or args.force_imdb_ratings):
            print("[TV SYNC] Running official IMDb ratings refresh for TV series...", flush=True)
            close_old_connections()
            try:
                call_command("sync_tv_imdb", ratings_only=True)
            except Exception as exc:
                print(f"  [ERROR] sync_tv_imdb failed: {exc}", flush=True)

    print("\n=== AutoSync Summary ===", flush=True)
    for name, st in summary.items():
        print(
            f"  {name}: root_ok={st['root_ok']} crawled={st['crawled']} "
            f"checked={st['checked']} alive={st['alive']} missing={st['missing']} "
            f"pruned={st['pruned']} errors={st['errors']}",
            flush=True,
        )
    print(f"=== CineVerse AutoSync finished at {timezone.now().isoformat()} ===", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
