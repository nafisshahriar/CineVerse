"""
Sync TVSeries catalog against IMDb's official daily datasets
(https://datasets.imdbws.com/):
  - title.basics.tsv.gz (strictly tvSeries & tvMiniSeries)
  - title.ratings.tsv.gz (authentic averageRating & numVotes)

Also merges cross-server duplicate TVSeries rows that resolve to the same
imdb_id by re-parenting TVSeriesSource rows onto the surviving record.
"""

import gzip
import os
import tempfile
import time
from collections import defaultdict
from pathlib import Path

import requests
from django.core.management.base import BaseCommand
from django.db import close_old_connections

from movies.cache_utils import invalidate_tv_catalog_cache
from movies.models import TVSeries, TVSeriesSource
from movies.tv_services import recompute_series_rollups
from movies.utils import normalize_imdb_id, normalize_title_for_match, title_similarity

IMDB_DATASETS_BASE = "https://datasets.imdbws.com"
RATINGS_FILE = "title.ratings.tsv.gz"
BASICS_FILE = "title.basics.tsv.gz"
ALLOWED_TV_TYPES = {"tvSeries", "tvMiniSeries"}
GENRE_NORMALIZE = {"Sci-Fi": "Science Fiction"}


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
    help = "Sync TVSeries IMDb IDs, ratings, votes, years, genres, and merge cross-server duplicates."

    def add_arguments(self, parser):
        parser.add_argument(
            "--ratings-only",
            action="store_true",
            help="Fast sync: only refresh imdb_rating and imdb_votes for already matched TVSeries.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Simulate matching and deduplication without modifying database.",
        )
        parser.add_argument(
            "--force-download",
            action="store_true",
            help="Re-download IMDb dataset archives even if cached < 24h.",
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
        dry_run = options["dry_run"]
        force_dl = options["force_download"]

        custom_cache = bool(options["cache_dir"])
        cache_dir = Path(options["cache_dir"]) if custom_cache else Path(tempfile.gettempdir()) / "cineverse_imdb_cache"
        min_bytes = 1 if custom_cache else 100_000

        close_old_connections()
        rows = list(
            TVSeries.objects.values(
                "id", "title", "clean_title", "start_year", "end_year", "year_str",
                "group_key", "imdb_id", "imdb_rating", "imdb_votes", "genres",
                "episode_runtime", "poster_url", "total_episodes", "metadata_status",
            )
        )
        self.stdout.write(f"Loaded {len(rows)} TVSeries row(s).")
        if not rows:
            return

        for r in rows:
            r["_norm"] = normalize_title_for_match(r["clean_title"] or r["title"] or "")
            r["_clean_imdb"] = normalize_imdb_id(r["imdb_id"]) or ""

        needed_tconsts = {r["_clean_imdb"] for r in rows if r["_clean_imdb"]}

        if ratings_only:
            ratings_path = self._download_dataset(RATINGS_FILE, cache_dir, force_dl, min_cache_bytes=min_bytes)
            self._run_ratings_only(rows, needed_tconsts, ratings_path, dry_run)
            return

        needed_norms = {r["_norm"] for r in rows if r["_norm"]}
        basics_path = self._download_dataset(BASICS_FILE, cache_dir, force_dl, min_cache_bytes=min_bytes)
        ratings_path = self._download_dataset(RATINGS_FILE, cache_dir, force_dl, min_cache_bytes=min_bytes)

        basics_by_id = {}
        candidates_by_norm = defaultdict(list)

        self.stdout.write("Streaming title.basics.tsv.gz (tvSeries & tvMiniSeries only)...")
        with gzip.open(basics_path, "rt", encoding="utf-8", errors="replace") as fh:
            fh.readline()
            for line in fh:
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 9:
                    continue
                tconst, ttype, primary, original, _is_adult, start_yr_s, end_yr_s, rt_s, genres_raw = parts[:9]
                if ttype not in ALLOWED_TV_TYPES:
                    continue

                is_needed = tconst in needed_tconsts
                np = normalize_title_for_match(primary)
                no = normalize_title_for_match(original)
                hit_p = np in needed_norms
                hit_o = no in needed_norms
                if not is_needed and not hit_p and not hit_o:
                    continue

                sy = int(start_yr_s) if start_yr_s.isdigit() else None
                ey = int(end_yr_s) if end_yr_s.isdigit() else None
                rt = int(rt_s) if rt_s.isdigit() else None
                basics_by_id[tconst] = (tconst, ttype, primary, original, sy, ey, rt, genres_raw)
                if hit_p:
                    candidates_by_norm[np].append(tconst)
                if hit_o and no != np:
                    candidates_by_norm[no].append(tconst)

        self.stdout.write(f"  Indexed {len(basics_by_id)} TV IMDb titles ({len(candidates_by_norm)} normalized title keys).")

        ratings_map = {}
        self.stdout.write("Streaming title.ratings.tsv.gz...")
        with gzip.open(ratings_path, "rt", encoding="utf-8", errors="replace") as fh:
            fh.readline()
            for line in fh:
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 3:
                    continue
                tc = parts[0]
                if tc in basics_by_id:
                    try:
                        ratings_map[tc] = (float(parts[1]), int(parts[2]))
                    except (ValueError, TypeError):
                        pass
        self.stdout.write(f"  Matched ratings for {len(ratings_map)} TV IMDb titles.")

        # Match each TVSeries row to best IMDb record
        def pick_match(r: dict):
            existing_id = r["_clean_imdb"]
            if existing_id and existing_id in basics_by_id:
                return basics_by_id[existing_id]
            norm_k = r["_norm"]
            if not norm_k:
                return None
            cands = candidates_by_norm.get(norm_k) or ()
            if not cands:
                return None
            fy = r["start_year"]
            best = None
            best_score = None
            for tc in cands:
                rec = basics_by_id[tc]
                _tc, _tt, primary, original, sy, _ey, _rt, _gr = rec
                sim = max(title_similarity(r["clean_title"] or r["title"], primary), title_similarity(r["clean_title"] or r["title"], original))
                if sim < 0.85:
                    continue
                votes = ratings_map.get(tc, (0.0, 0))[1]
                if fy:
                    if not sy or abs(sy - fy) > 1:
                        continue
                    y_score = 2 if sy == fy else 1
                else:
                    # Yearless folder (common on E-Box): accept unique match or well-voted show
                    if len(cands) > 1 and votes < 50:
                        continue
                    y_score = 0
                sc = (y_score, round(sim, 2), votes)
                if best_score is None or sc > best_score:
                    best_score = sc
                    best = rec
            return best

        matched_by_imdb = defaultdict(list)  # imdb_id -> list of (row_dict, rec)
        unmatched = 0
        for r in rows:
            rec = pick_match(r)
            if rec:
                matched_by_imdb[rec[0]].append((r, rec))
            else:
                unmatched += 1

        matched_rows_total = sum(len(v) for v in matched_by_imdb.values())
        self.stdout.write(
            f"Matched {matched_rows_total}/{len(rows)} TVSeries row(s) to "
            f"{len(matched_by_imdb)} unique IMDb ID(s) ({unmatched} unmatched)."
        )

        # Prepare survivor updates and cross-server merges
        to_update = []
        merges = []  # (survivor_id, [dup_ids])
        merged_count = 0

        for tconst, group in matched_by_imdb.items():
            # Pick richest row as survivor
            group.sort(
                key=lambda item: (
                    1 if item[0]["poster_url"] else 0,
                    1 if item[0]["metadata_status"] == "ok" else 0,
                    item[0]["total_episodes"] or 0,
                    1 if item[0]["start_year"] else 0,
                    -item[0]["id"],
                ),
                reverse=True,
            )
            survivor, rec = group[0]
            dups = [item[0]["id"] for item in group[1:]]
            if dups:
                merges.append((survivor["id"], dups))
                merged_count += len(dups)

            _tc, _tt, primary, _orig, sy, ey, rt, genres_raw = rec
            rating_pair = ratings_map.get(tconst)
            new_rating = rating_pair[0] if rating_pair else survivor["imdb_rating"]
            new_votes = rating_pair[1] if rating_pair else survivor["imdb_votes"]
            norm_genres = _normalize_genres(genres_raw)
            new_sy = survivor["start_year"] or sy
            new_ey = ey or survivor["end_year"]
            if new_sy and new_ey and new_ey != new_sy:
                new_ys = f"{new_sy}–{new_ey}"
            elif new_sy:
                new_ys = str(new_sy)
            else:
                new_ys = survivor["year_str"] or ""

            obj = TVSeries(
                id=survivor["id"],
                imdb_id=tconst,
                imdb_rating=new_rating,
                imdb_votes=new_votes,
                start_year=new_sy,
                end_year=new_ey,
                year_str=new_ys[:16],
                genres=(survivor["genres"] or norm_genres)[:255],
                episode_runtime=survivor["episode_runtime"] or rt,
                group_key=f"imdb:{tconst}",
            )
            to_update.append(obj)

        self.stdout.write(f"Planned: {len(to_update)} series updates, {merged_count} duplicate row merge(s).")
        if dry_run:
            self.stdout.write(self.style.WARNING("[DRY RUN] No database changes made."))
            return

        close_old_connections()
        # 1. Execute merges FIRST so survivor group_key='imdb:<id>' never collides
        touched_survivors = []
        if merges:
            all_dup_ids = []
            for surv_id, dup_ids in merges:
                TVSeriesSource.objects.filter(series_id__in=dup_ids).update(series_id=surv_id)
                all_dup_ids.extend(dup_ids)
                touched_survivors.append(surv_id)
            TVSeries.objects.filter(id__in=all_dup_ids).delete()
            self.stdout.write(self.style.SUCCESS(f"Merged {len(all_dup_ids)} duplicate TVSeries row(s) into {len(merges)} survivor(s)."))

        # 2. Batch update survivors (skip any row whose target group_key could still collide with an untouched row)
        if to_update:
            update_ids = {o.id for o in to_update}
            existing_gk = {
                gk: sid for sid, gk in TVSeries.objects.values_list("id", "group_key")
                if sid not in update_ids
            }
            safe_updates = []
            gk_conflicts = 0
            for o in to_update:
                if o.group_key in existing_gk:
                    o.group_key = TVSeries.objects.filter(id=o.id).values_list("group_key", flat=True).first() or o.group_key
                    gk_conflicts += 1
                safe_updates.append(o)

            TVSeries.objects.bulk_update(
                safe_updates,
                ["imdb_id", "imdb_rating", "imdb_votes", "start_year", "end_year", "year_str", "genres", "episode_runtime", "group_key"],
                batch_size=500,
            )
            self.stdout.write(self.style.SUCCESS(f"Updated {len(safe_updates)} TVSeries row(s) (conflicts skipped={gk_conflicts})."))

        if touched_survivors:
            recompute_series_rollups(touched_survivors)

        invalidate_tv_catalog_cache()

    def _run_ratings_only(self, rows: list, needed_tconsts: set, ratings_path: Path, dry_run: bool):
        ratings_map = {}
        self.stdout.write("Streaming title.ratings.tsv.gz (ratings-only)...")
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

        updates = []
        for r in rows:
            tc = r["_clean_imdb"]
            pair = ratings_map.get(tc)
            if not pair:
                continue
            new_r, new_v = pair
            if r["imdb_rating"] != new_r or r["imdb_votes"] != new_v:
                updates.append(TVSeries(id=r["id"], imdb_rating=new_r, imdb_votes=new_v))

        self.stdout.write(f"Ratings refresh: {len(updates)} TVSeries row(s) changed (matched {len(ratings_map)} IDs).")
        if dry_run or not updates:
            return

        close_old_connections()
        TVSeries.objects.bulk_update(updates, ["imdb_rating", "imdb_votes"], batch_size=500)
        invalidate_tv_catalog_cache()
        self.stdout.write(self.style.SUCCESS(f"Refreshed ratings/votes on {len(updates)} TVSeries row(s)."))
