"""
Sync, audit, and repair CineVerse catalog metadata against IMDb's official
daily datasets (https://datasets.imdbws.com/):
  - title.ratings.tsv.gz (~8 MB): authentic averageRating + numVotes
  - title.basics.tsv.gz  (~200 MB): canonical titleType, primaryTitle,
    originalTitle, startYear, runtimeMinutes, genres
"""

import gzip
import os
import re
import tempfile
import time
from collections import defaultdict
from pathlib import Path

import requests
from django.core.management.base import BaseCommand
from django.db import close_old_connections

from movies.cache_utils import invalidate_catalog_cache
from movies.models import Movie, MovieDetail
from movies.services import reconcile_copy_groups
from movies.utils import (
    extract_file_title_and_year,
    normalize_imdb_id,
    normalize_title_for_match,
    title_similarity,
)

IMDB_DATASETS_BASE = "https://datasets.imdbws.com"
RATINGS_FILE = "title.ratings.tsv.gz"
BASICS_FILE = "title.basics.tsv.gz"

ALLOWED_MOVIE_TYPES = {"movie", "tvMovie", "video"}
CANDIDATE_SCAN_TYPES = {"movie", "tvMovie", "video", "short"}
BAD_NON_MOVIE_TYPES = {"tvEpisode", "tvSeries", "tvMiniSeries", "videoGame"}

GENRE_NORMALIZE = {
    "Sci-Fi": "Science Fiction",
}

SERIES_HINT_RE = re.compile(r"(?:\bS\d{1,2}E\d{1,2}\b|\bSeason\s*\d+\b|\bWeb[\s._-]*Series\b)", re.I)


def _normalize_genres(raw: str) -> str:
    if not raw or raw == r"\N":
        return ""
    parts = []
    for g in raw.split(","):
        g = g.strip()
        if not g:
            continue
        parts.append(GENRE_NORMALIZE.get(g, g))
    return ", ".join(dict.fromkeys(parts))[:255]


class Command(BaseCommand):
    help = "Sync IMDb ratings/votes and audit/repair wrongly matched movies using official IMDb daily datasets."

    def add_arguments(self, parser):
        parser.add_argument(
            "--ratings-only",
            action="store_true",
            help="Fast sync: only refresh imdb_rating and imdb_votes from title.ratings.tsv.gz.",
        )
        parser.add_argument(
            "--audit",
            action="store_true",
            help="Audit existing catalog against title.basics.tsv.gz without modifying database.",
        )
        parser.add_argument(
            "--repair",
            action="store_true",
            help="Audit and repair poisoned/colliding IMDb IDs, titles, years, ratings, votes, genres, and runtimes.",
        )
        parser.add_argument(
            "--reconcile",
            action="store_true",
            help="Run full reconcile_copy_groups() after syncing to collapse verified duplicate cards.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Simulate --repair without writing any changes to the database.",
        )
        parser.add_argument(
            "--force-download",
            action="store_true",
            help="Re-download IMDb dataset archives even if local cache is < 24h old.",
        )
        parser.add_argument(
            "--cache-dir",
            default="",
            help="Directory for caching downloaded IMDb .tsv.gz files (default: system temp dir).",
        )

    def _download_dataset(self, filename: str, cache_dir: Path, force: bool, min_cache_bytes: int = 100_000) -> Path:
        cache_dir.mkdir(parents=True, exist_ok=True)
        dest = cache_dir / filename
        if dest.exists() and not force:
            age_hours = (time.time() - dest.stat().st_mtime) / 3600.0
            if age_hours < 24 and dest.stat().st_size >= min_cache_bytes:
                self.stdout.write(f"  Using cached {filename} ({dest.stat().st_size / 1_048_576:.1f} MB, {age_hours:.1f}h old)")
                return dest

        url = f"{IMDB_DATASETS_BASE}/{filename}"
        self.stdout.write(f"  Downloading {url} ...")
        tmp_path = dest.with_suffix(".tmp")
        with requests.get(url, stream=True, timeout=60, headers={"User-Agent": "CineVerse/1.0"}) as r:
            r.raise_for_status()
            with open(tmp_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)
        os.replace(tmp_path, dest)
        self.stdout.write(self.style.SUCCESS(f"  Downloaded {filename} ({dest.stat().st_size / 1_048_576:.1f} MB)"))
        return dest

    def handle(self, *args, **options):
        ratings_only = options["ratings_only"]
        audit_mode = options["audit"]
        repair_mode = options["repair"]
        do_reconcile = options["reconcile"]
        dry_run = options["dry_run"]
        force_dl = options["force_download"]

        if not (ratings_only or audit_mode or repair_mode):
            ratings_only = True

        custom_cache = bool(options["cache_dir"])
        cache_dir = Path(options["cache_dir"]) if custom_cache else Path(tempfile.gettempdir()) / "cineverse_imdb_cache"
        min_bytes = 1 if custom_cache else 100_000

        # 1. Load catalog into lightweight plain dicts
        close_old_connections()
        self.stdout.write("Loading catalog movies...")
        movies = list(
            Movie.objects.values(
                "id", "title", "clean_title", "year", "year_str", "imdb_id",
                "imdb_rating", "imdb_votes", "genres", "runtime", "poster_url",
                "file_url", "directory_url", "group_key", "metadata_status",
            )
        )
        self.stdout.write(f"  Loaded {len(movies)} movie rows.")

        for m in movies:
            ft, fy = extract_file_title_and_year(m["file_url"] or "", m["directory_url"] or "")
            m["_file_title"] = ft or (m["clean_title"] or m["title"] or "")
            m["_file_year"] = fy
            m["_norm_file_title"] = normalize_title_for_match(m["_file_title"])
            m["_norm_clean_title"] = normalize_title_for_match(m["clean_title"] or "")
            m["_clean_imdb"] = normalize_imdb_id(m["imdb_id"]) or ""
            m["_is_series_file"] = bool(SERIES_HINT_RE.search(m["file_url"] or ""))

        needed_tconsts = {m["_clean_imdb"] for m in movies if m["_clean_imdb"]}

        if ratings_only and not (audit_mode or repair_mode):
            ratings_path = self._download_dataset(RATINGS_FILE, cache_dir, force_dl, min_cache_bytes=min_bytes)
            self._run_ratings_only(movies, needed_tconsts, ratings_path, dry_run, do_reconcile)
            return

        # 2. Stream title.basics.tsv.gz first to keep RAM minimal
        needed_norm_titles = set()
        for m in movies:
            if m["_norm_file_title"]:
                needed_norm_titles.add(m["_norm_file_title"])
            if m["_norm_clean_title"]:
                needed_norm_titles.add(m["_norm_clean_title"])

        basics_path = self._download_dataset(BASICS_FILE, cache_dir, force_dl, min_cache_bytes=min_bytes)
        ratings_path = self._download_dataset(RATINGS_FILE, cache_dir, force_dl, min_cache_bytes=min_bytes)

        basics_by_id = {}
        candidates_by_norm = defaultdict(list)

        self.stdout.write("Streaming title.basics.tsv.gz (low-memory filter)...")
        with gzip.open(basics_path, "rt", encoding="utf-8", errors="replace") as fh:
            header = fh.readline()  # tconst titleType primaryTitle originalTitle isAdult startYear endYear runtimeMinutes genres
            for line in fh:
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 9:
                    continue
                tconst, ttype, primary, original, is_adult, start_yr_s, _end_yr, rt_s, genres_raw = parts[:9]

                is_needed_id = tconst in needed_tconsts
                match_norms = None
                if ttype in CANDIDATE_SCAN_TYPES:
                    np = normalize_title_for_match(primary)
                    no = normalize_title_for_match(original)
                    hit_p = np in needed_norm_titles
                    hit_o = no in needed_norm_titles
                    if hit_p or hit_o:
                        match_norms = set()
                        if hit_p:
                            match_norms.add(np)
                        if hit_o:
                            match_norms.add(no)

                if not is_needed_id and not match_norms:
                    continue

                start_yr = int(start_yr_s) if start_yr_s.isdigit() else None
                runtime = int(rt_s) if rt_s.isdigit() else None
                rec = (tconst, ttype, primary, original, start_yr, runtime, genres_raw)
                basics_by_id[tconst] = rec
                if match_norms and ttype in ALLOWED_MOVIE_TYPES:
                    for norm_k in match_norms:
                        candidates_by_norm[norm_k].append(tconst)

        self.stdout.write(
            f"  Indexed {len(basics_by_id)} relevant IMDb titles "
            f"({len(candidates_by_norm)} normalized title keys)."
        )

        # 3. Stream title.ratings.tsv.gz keeping only indexed tconsts
        ratings_map = {}
        self.stdout.write("Streaming title.ratings.tsv.gz...")
        with gzip.open(ratings_path, "rt", encoding="utf-8", errors="replace") as fh:
            fh.readline()
            for line in fh:
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 3:
                    continue
                tconst = parts[0]
                if tconst in basics_by_id:
                    try:
                        ratings_map[tconst] = (float(parts[1]), int(parts[2]))
                    except (ValueError, TypeError):
                        pass
        self.stdout.write(f"  Matched ratings for {len(ratings_map)} indexed titles.")

        # 4. Audit every movie row
        def is_valid_match(m: dict, rec: tuple) -> tuple[bool, str]:
            _tc, ttype, primary, original, start_yr, _rt, _gr = rec
            if not m["_is_series_file"] and ttype in BAD_NON_MOVIE_TYPES:
                return False, f"wrong_type:{ttype}"
            fy = m["_file_year"]
            if fy and start_yr and abs(start_yr - fy) >= 2:
                return False, f"year_mismatch:file={fy},imdb={start_yr}"
            sim = max(
                title_similarity(m["_file_title"], primary),
                title_similarity(m["_file_title"], original),
                title_similarity(m["_clean_imdb"] and m["clean_title"] or "", primary),
                title_similarity(m["_clean_imdb"] and m["clean_title"] or "", original),
            )
            if sim < 0.55:
                return False, f"title_mismatch:sim={sim:.2f}"
            return True, ""

        # Track imdb_id collisions across different file_title/year pairs
        poisoned = []  # (movie_dict, reason)
        valid_rows = []
        missing_rows = []
        reason_counts = defaultdict(int)

        for m in movies:
            iid = m["_clean_imdb"]
            if not iid:
                missing_rows.append(m)
                continue
            rec = basics_by_id.get(iid)
            if not rec:
                poisoned.append((m, "missing_in_basics"))
                reason_counts["missing_in_basics"] += 1
                continue
            ok, reason = is_valid_match(m, rec)
            if not ok:
                poisoned.append((m, reason))
                reason_counts[reason.split(":")[0]] += 1
            else:
                valid_rows.append((m, rec))

        def find_replacement(m: dict):
            keys = []
            if m["_norm_file_title"]:
                keys.append(m["_norm_file_title"])
            if m["_norm_clean_title"] and m["_norm_clean_title"] not in keys:
                keys.append(m["_norm_clean_title"])
            seen_tc = set()
            fy = m["_file_year"] or m["year"]
            best = None
            best_key = None
            for k in keys:
                for tc in candidates_by_norm.get(k, ()):
                    if tc in seen_tc:
                        continue
                    seen_tc.add(tc)
                    rec = basics_by_id.get(tc)
                    if not rec:
                        continue
                    _tc, ttype, primary, original, start_yr, _rt, _gr = rec
                    if ttype not in ALLOWED_MOVIE_TYPES:
                        continue
                    sim = max(
                        title_similarity(m["_file_title"], primary),
                        title_similarity(m["_file_title"], original),
                    )
                    if sim < 0.78:
                        continue
                    if fy:
                        if not start_yr:
                            continue
                        yd = abs(start_yr - fy)
                        if yd > 1:
                            continue
                        y_score = 1 if yd == 0 else 0
                    else:
                        y_score = 0
                    _r, votes = ratings_map.get(tc, (None, 0))
                    sort_key = (y_score, round(sim, 2), votes)
                    if best_key is None or sort_key > best_key:
                        best_key = sort_key
                        best = rec
            return best

        self.stdout.write("\n=== IMDb Dataset Audit Report ===")
        self.stdout.write(f"  Valid matches         : {len(valid_rows)}")
        self.stdout.write(f"  Missing IMDb ID       : {len(missing_rows)}")
        self.stdout.write(f"  Poisoned / mismatched : {len(poisoned)} ({dict(reason_counts)})")
        for m, reason in poisoned[:15]:
            rec = basics_by_id.get(m["_clean_imdb"])
            imdb_desc = f"{rec[2]} ({rec[4]}, {rec[1]})" if rec else "N/A"
            self.stdout.write(
                f"    [{reason}] file={m['_file_title']!r} ({m['_file_year']}) "
                f"vs {m['_clean_imdb']}={imdb_desc}"
            )

        if audit_mode and not repair_mode:
            return

        # 5. Repair poisoned + backfill missing + refresh valid ratings/votes/genres/runtime
        repaired_rematched = 0
        repaired_cleared = 0
        filled_missing = 0
        ratings_refreshed = 0
        genres_backfilled = 0
        runtime_backfilled = 0

        movies_to_update = []
        details_to_delete_ids = []
        valid_detail_sync = {}  # movie_id -> (rating, imdb_id)

        for m, rec in valid_rows:
            tc = rec[0]
            rating_pair = ratings_map.get(tc)
            new_rating, new_votes = rating_pair if rating_pair else (m["imdb_rating"], m["imdb_votes"])
            norm_genres = _normalize_genres(rec[6])
            rt = rec[5]

            changed = {}
            if rating_pair:
                if m["imdb_rating"] != new_rating:
                    changed["imdb_rating"] = new_rating
                if m["imdb_votes"] != new_votes:
                    changed["imdb_votes"] = new_votes
                if changed:
                    ratings_refreshed += 1
            if not m["genres"] and norm_genres:
                changed["genres"] = norm_genres
                genres_backfilled += 1
            if not m["runtime"] and rt and rt > 0:
                changed["runtime"] = rt
                runtime_backfilled += 1

            if changed:
                changed["id"] = m["id"]
                movies_to_update.append(changed)
            if rating_pair:
                valid_detail_sync[m["id"]] = (new_rating, tc)

        for m, _reason in poisoned:
            rep = find_replacement(m)
            details_to_delete_ids.append(m["id"])
            if rep:
                tc, _ttype, primary, _orig, start_yr, rt, genres_raw = rep
                rating_pair = ratings_map.get(tc)
                new_rating, new_votes = rating_pair if rating_pair else (None, None)
                upd = {
                    "id": m["id"],
                    "imdb_id": tc,
                    "clean_title": primary[:512],
                    "year": start_yr if start_yr else m["_file_year"],
                    "year_str": str(start_yr if start_yr else (m["_file_year"] or ""))[:10],
                    "imdb_rating": new_rating,
                    "imdb_votes": new_votes,
                    "runtime": rt if (rt and rt > 0) else None,
                    "genres": _normalize_genres(genres_raw),
                    "poster_url": "",
                    "metadata_status": "missing",
                    "group_key": f"imdb:::{tc}",
                }
                movies_to_update.append(upd)
                repaired_rematched += 1
            else:
                norm_ft = m["_norm_file_title"].replace(" ", "")
                fy = m["_file_year"]
                upd = {
                    "id": m["id"],
                    "imdb_id": "",
                    "imdb_rating": None,
                    "imdb_votes": None,
                    "poster_url": "",
                    "clean_title": m["_file_title"][:512],
                    "year": fy if fy else m["year"],
                    "year_str": str(fy if fy else (m["year"] or ""))[:10],
                    "metadata_status": "missing",
                    "group_key": f"{norm_ft}:::{fy or ''}" if norm_ft else m["group_key"],
                }
                movies_to_update.append(upd)
                repaired_cleared += 1

        for m in missing_rows:
            rep = find_replacement(m)
            if rep:
                tc, _ttype, primary, _orig, start_yr, rt, genres_raw = rep
                rating_pair = ratings_map.get(tc)
                new_rating, new_votes = rating_pair if rating_pair else (None, None)
                upd = {
                    "id": m["id"],
                    "imdb_id": tc,
                    "clean_title": primary[:512],
                    "imdb_rating": new_rating,
                    "imdb_votes": new_votes,
                    "group_key": f"imdb:::{tc}",
                }
                if start_yr and not m["year"]:
                    upd["year"] = start_yr
                    upd["year_str"] = str(start_yr)
                if rt and rt > 0 and not m["runtime"]:
                    upd["runtime"] = rt
                ng = _normalize_genres(genres_raw)
                if ng and not m["genres"]:
                    upd["genres"] = ng
                if not m["poster_url"]:
                    upd["metadata_status"] = "missing"
                movies_to_update.append(upd)
                filled_missing += 1

        self.stdout.write("\n=== Repair Plan ===")
        self.stdout.write(f"  Valid ratings/votes updated : {ratings_refreshed}")
        self.stdout.write(f"  Genres backfilled           : {genres_backfilled}")
        self.stdout.write(f"  Runtimes backfilled         : {runtime_backfilled}")
        self.stdout.write(f"  Poisoned rematched to IMDb  : {repaired_rematched}")
        self.stdout.write(f"  Poisoned cleared for refetch: {repaired_cleared}")
        self.stdout.write(f"  Missing IMDb IDs filled     : {filled_missing}")
        self.stdout.write(f"  Stale MovieDetails to drop  : {len(details_to_delete_ids)}")

        if dry_run:
            self.stdout.write(self.style.WARNING("\n[DRY RUN] No database changes written."))
            return

        # Apply updates in chunks
        self.stdout.write("\nApplying updates to database...")
        field_keys = sorted({k for u in movies_to_update for k in u.keys() if k != "id"})
        if movies_to_update and field_keys:
            by_id = {u["id"]: u for u in movies_to_update}
            all_ids = list(by_id.keys())
            for i in range(0, len(all_ids), 500):
                chunk_ids = all_ids[i : i + 500]
                close_old_connections()
                objs = list(Movie.objects.filter(id__in=chunk_ids))
                dirty_fields = set()
                for obj in objs:
                    upd = by_id[obj.id]
                    for k, v in upd.items():
                        if k != "id":
                            setattr(obj, k, v)
                            dirty_fields.add(k)
                if objs and dirty_fields:
                    Movie.objects.bulk_update(objs, sorted(dirty_fields), batch_size=250)

        if details_to_delete_ids:
            for i in range(0, len(details_to_delete_ids), 500):
                close_old_connections()
                MovieDetail.objects.filter(movie_id__in=details_to_delete_ids[i : i + 500]).delete()

        # Keep valid MovieDetail.imdb_rating / imdb_id in sync
        if valid_detail_sync:
            close_old_connections()
            det_objs = list(MovieDetail.objects.filter(movie_id__in=list(valid_detail_sync.keys())))
            det_to_update = []
            for d in det_objs:
                new_r, tc = valid_detail_sync[d.movie_id]
                ch = False
                if new_r is not None and d.imdb_rating != new_r:
                    d.imdb_rating = new_r
                    ch = True
                if tc and d.imdb_id != tc:
                    d.imdb_id = tc
                    ch = True
                if ch:
                    det_to_update.append(d)
            if det_to_update:
                for i in range(0, len(det_to_update), 500):
                    close_old_connections()
                    MovieDetail.objects.bulk_update(
                        det_to_update[i : i + 500], ["imdb_rating", "imdb_id"], batch_size=250
                    )

        if do_reconcile:
            self.stdout.write("\nReconciling copy groups...")
            reconcile_copy_groups(log_fn=self.stdout.write)

        invalidate_catalog_cache()
        self.stdout.write(self.style.SUCCESS("\n[OK] Official IMDb dataset sync & repair completed!"))

    def _run_ratings_only(self, movies, needed_tconsts, ratings_path, dry_run, do_reconcile):
        ratings_map = {}
        self.stdout.write("Streaming title.ratings.tsv.gz...")
        with gzip.open(ratings_path, "rt", encoding="utf-8", errors="replace") as fh:
            fh.readline()
            for line in fh:
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 3:
                    continue
                tc = parts[0]
                if tc in needed_tconsts:
                    try:
                        ratings_map[tc] = (float(parts[1]), int(parts[2]))
                    except (ValueError, TypeError):
                        pass

        self.stdout.write(f"  Matched {len(ratings_map)} / {len(needed_tconsts)} IMDb IDs in title.ratings.")
        updates = {}
        for m in movies:
            tc = m["_clean_imdb"]
            if not tc or tc not in ratings_map:
                continue
            new_r, new_v = ratings_map[tc]
            if m["imdb_rating"] != new_r or m["imdb_votes"] != new_v:
                updates[m["id"]] = (new_r, new_v, tc)

        self.stdout.write(f"  Movies needing rating/vote refresh: {len(updates)}")
        if dry_run:
            self.stdout.write(self.style.WARNING("[DRY RUN] No database changes written."))
            return

        if updates:
            all_ids = list(updates.keys())
            for i in range(0, len(all_ids), 500):
                chunk_ids = all_ids[i : i + 500]
                close_old_connections()
                objs = list(Movie.objects.filter(id__in=chunk_ids))
                for obj in objs:
                    new_r, new_v, _tc = updates[obj.id]
                    obj.imdb_rating = new_r
                    obj.imdb_votes = new_v
                Movie.objects.bulk_update(objs, ["imdb_rating", "imdb_votes"], batch_size=250)

            close_old_connections()
            det_objs = list(MovieDetail.objects.filter(movie_id__in=all_ids))
            det_upd = []
            for d in det_objs:
                new_r, _new_v, _tc = updates[d.movie_id]
                if d.imdb_rating != new_r:
                    d.imdb_rating = new_r
                    det_upd.append(d)
            if det_upd:
                for i in range(0, len(det_upd), 500):
                    close_old_connections()
                    MovieDetail.objects.bulk_update(det_upd[i : i + 500], ["imdb_rating"], batch_size=250)

        if do_reconcile:
            reconcile_copy_groups(log_fn=self.stdout.write)

        invalidate_catalog_cache()
        self.stdout.write(self.style.SUCCESS(f"[OK] Refreshed {len(updates)} movie rating/vote records!"))
