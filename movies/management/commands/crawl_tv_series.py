"""
Crawl TV, Web, Mini, and Anime series directories from Dhaka-Flix & E-Box
into the strictly isolated TVSeries / TVSeriesSource tables.

Stage 1 (show discovery): walks configured roots and batch-upserts shows & sources.
Stage 2 (episode indexing): concurrently scans season folders and stores compact
relative-path episodes_data JSONB on each TVSeriesSource.
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import unquote, urlparse

import requests
from django.core.management.base import BaseCommand
from django.db import close_old_connections
from django.db.models import F
from django.utils import timezone

from movies.cache_utils import invalidate_tv_catalog_cache
from movies.models import TVSeries, TVSeriesSource
from movies.tv_services import (
    DEFAULT_TV_ROOTS,
    RES_PRIORITY,
    crawl_episodes_for_directory,
    parse_series_folder_name,
    recompute_series_rollups,
)
from movies.utils import (
    CRAWL_HEADERS,
    extract_last_modified_from_text,
    is_directory_link,
    list_h5ai_directory,
)

SKIP_BUCKET_DIRS = {
    'subs', 'sub', 'subtitles', 'sample', 'extras', 'movies', 'games',
    'softwares', 'tutorials', 'tutorial', 'software', 'android games',
    'console games', 'pc games',
}


def _folder_basename(url: str, fallback: str = '') -> str:
    path = unquote(urlparse(url).path).rstrip('/')
    if path:
        seg = path.split('/')[-1].strip()
        if seg:
            return seg
    return unquote(str(fallback or '')).strip(' /\\')


def _discover_shows_for_root(root: dict, session: requests.Session, timeout: int) -> list:
    """Return list of dicts representing discovered show directories for a root config."""
    name = root['name']
    url = root['url'] if root['url'].endswith('/') else root['url'] + '/'
    mode = root.get('mode', 'direct')
    default_category = root.get('category', 'TV Series')
    default_language = root.get('language', '')

    results = []

    def _collect_direct(dir_url: str, cat_hint: str = ''):
        items = list_h5ai_directory(dir_url, timeout=timeout, session=session)
        for text, full_url, raw_line in items:
            if not is_directory_link(full_url, text):
                continue
            dname = _folder_basename(full_url, text)
            if not dname or dname.lower() in SKIP_BUCKET_DIRS:
                continue
            norm_url = full_url if full_url.endswith('/') else full_url + '/'
            rmod = extract_last_modified_from_text(raw_line)
            parsed = parse_series_folder_name(
                dname,
                default_category=default_category,
                default_language=default_language,
                category_hint=cat_hint,
            )
            if not parsed['group_key']:
                continue
            parsed['source'] = name
            parsed['directory_url'] = norm_url
            parsed['category_hint'] = cat_hint
            parsed['remote_modified'] = rmod
            results.append(parsed)

    if mode == 'direct':
        _collect_direct(url, cat_hint='')
    else:
        buckets = list_h5ai_directory(url, timeout=timeout, session=session)
        for text, b_url, _raw in buckets:
            if not is_directory_link(b_url, text):
                continue
            bname = _folder_basename(b_url, text)
            if not bname or bname.lower() in SKIP_BUCKET_DIRS:
                continue
            norm_burl = b_url if b_url.endswith('/') else b_url + '/'
            cat_hint = bname if mode == 'country_buckets' else ''
            try:
                _collect_direct(norm_burl, cat_hint=cat_hint)
            except Exception:
                continue

    return results


class Command(BaseCommand):
    help = "Crawl TV/Web/Anime series directories into TVSeries and TVSeriesSource tables."

    def add_arguments(self, parser):
        parser.add_argument('--source', default='', help='Filter roots by source name substring.')
        parser.add_argument('--url', default='', help='Optional single TV root URL override (uses mode=direct).')
        parser.add_argument('--skip-episodes', action='store_true', help='Stage 1 only: discover show folders.')
        parser.add_argument('--episodes-only', action='store_true', help='Stage 2 only: index episodes for pending sources.')
        parser.add_argument('--force-episodes', action='store_true', help='Re-index episodes even if already indexed.')
        parser.add_argument('--limit', type=int, default=0, help='Max sources to index episodes for (0 = all).')
        parser.add_argument('--workers', type=int, default=8, help='Concurrent worker threads for episode indexing.')
        parser.add_argument('--timeout', type=int, default=10, help='HTTP timeout in seconds.')

    def handle(self, *args, **options):
        source_filter = (options['source'] or '').strip().lower()
        url_override = (options['url'] or '').strip()
        skip_episodes = options['skip_episodes']
        episodes_only = options['episodes_only']
        force_episodes = options['force_episodes']
        limit = options['limit'] or 0
        workers = max(1, options['workers'])
        timeout = max(3, options['timeout'])

        t0 = time.time()

        if not episodes_only:
            roots = []
            if url_override:
                roots = [{
                    'name': options['source'].strip() or 'Custom TV',
                    'url': url_override,
                    'mode': 'direct',
                    'category': 'TV Series',
                    'language': '',
                }]
            else:
                for r in DEFAULT_TV_ROOTS:
                    if not source_filter or source_filter in r['name'].lower():
                        roots.append(r)

            if not roots:
                self.stdout.write(self.style.WARNING('No matching TV roots configured.'))
                return

            self._run_stage1_discovery(roots, timeout)

        if not skip_episodes:
            self._run_stage2_episodes(source_filter, force_episodes, limit, workers, timeout)

        invalidate_tv_catalog_cache()
        self.stdout.write(self.style.SUCCESS(f"crawl_tv_series finished in {time.time() - t0:.1f}s."))

    def _run_stage1_discovery(self, roots: list, timeout: int):
        session = requests.Session()
        session.headers.update(CRAWL_HEADERS)

        discovered = []
        seen_urls = set()
        for root in roots:
            self.stdout.write(f"Scanning TV root: {root['name']} -> {root['url']} (mode={root['mode']})")
            try:
                items = _discover_shows_for_root(root, session, timeout)
                added = 0
                for it in items:
                    if it['directory_url'] in seen_urls:
                        continue
                    seen_urls.add(it['directory_url'])
                    discovered.append(it)
                    added += 1
                self.stdout.write(self.style.SUCCESS(f"  Discovered {added} show folder(s)."))
            except Exception as exc:
                self.stdout.write(self.style.WARNING(f"  [WARN] Root unreachable ({root['url']}): {exc}"))

        if not discovered:
            self.stdout.write(self.style.WARNING('No TV series folders discovered.'))
            return

        now = timezone.now()
        close_old_connections()

        # Prefetch existing TVSeries and TVSeriesSource in memory (2 fast queries total)
        existing_sources = {
            row['directory_url']: row
            for row in TVSeriesSource.objects.values(
                'id', 'series_id', 'directory_url', 'remote_modified',
                'episodes_indexed', 'resolution', 'audio_info', 'language_hint', 'category_hint',
            )
        }
        existing_series_by_key = {
            row['group_key']: row
            for row in TVSeries.objects.values('id', 'group_key', 'clean_title', 'start_year', 'language', 'category')
        }
        # Also build secondary lookup by (normalized_title, start_year) so rows merged to imdb:... aren't duplicated
        existing_series_by_ty = {}
        for row in existing_series_by_key.values():
            gk_key = (row['clean_title'].lower(), row['start_year'])
            existing_series_by_ty.setdefault(gk_key, row)

        # Create missing TVSeries rows first
        new_series_objs = []
        new_series_keys = set()
        for item in discovered:
            dir_url = item['directory_url']
            if dir_url in existing_sources:
                continue
            gk = item['group_key']
            if gk in existing_series_by_key or gk in new_series_keys:
                continue
            ty = (item['clean_title'].lower(), item['start_year'])
            if ty in existing_series_by_ty:
                continue
            new_series_keys.add(gk)
            new_series_objs.append(TVSeries(
                title=item['raw_name'][:512],
                clean_title=item['clean_title'][:512],
                start_year=item['start_year'],
                end_year=item['end_year'],
                year_str=(item['year_str'] or '')[:16],
                group_key=gk[:512],
                language=(item['language'] or '')[:40],
                category=(item['category'] or 'TV Series')[:40],
                best_resolution=(item['resolution'] or '')[:20],
                sources_text=(item['source'] or '')[:255],
                last_crawled=now,
            ))

        if new_series_objs:
            TVSeries.objects.bulk_create(new_series_objs, batch_size=500, ignore_conflicts=True)
            self.stdout.write(f"  Created {len(new_series_objs)} new TVSeries record(s).")
            # Refresh lookup for created rows
            for row in TVSeries.objects.filter(group_key__in=[o.group_key for o in new_series_objs]).values(
                'id', 'group_key', 'clean_title', 'start_year', 'language', 'category'
            ):
                existing_series_by_key[row['group_key']] = row
                existing_series_by_ty.setdefault((row['clean_title'].lower(), row['start_year']), row)

        # Create new TVSeriesSource rows & queue updates for changed remote_modified
        new_sources = []
        update_sources = []
        touched_series_ids = set()

        for item in discovered:
            dir_url = item['directory_url']
            existing = existing_sources.get(dir_url)
            if existing:
                touched_series_ids.add(existing['series_id'])
                new_rmod = item['remote_modified']
                old_rmod = existing['remote_modified']
                changed = bool(new_rmod and old_rmod and new_rmod > old_rmod)
                res_better = RES_PRIORITY.get(item['resolution'], 0) > RES_PRIORITY.get(existing['resolution'], 0)
                if changed or res_better or (new_rmod and not old_rmod):
                    src_obj = TVSeriesSource(
                        id=existing['id'],
                        series_id=existing['series_id'],
                        remote_modified=new_rmod or old_rmod,
                        resolution=item['resolution'] if res_better else existing['resolution'],
                        episodes_indexed=False if changed else existing['episodes_indexed'],
                        last_crawled=now,
                    )
                    update_sources.append(src_obj)
                continue

            parent = existing_series_by_key.get(item['group_key']) or existing_series_by_ty.get(
                (item['clean_title'].lower(), item['start_year'])
            )
            if not parent:
                continue
            touched_series_ids.add(parent['id'])
            new_sources.append(TVSeriesSource(
                series_id=parent['id'],
                source=item['source'][:64],
                directory_url=dir_url[:1000],
                raw_folder_name=item['raw_name'][:512],
                category_hint=(item['category_hint'] or '')[:80],
                resolution=(item['resolution'] or '')[:20],
                audio_info=(item['audio_info'] or '')[:64],
                language_hint=(item['language'] or '')[:40],
                remote_modified=item['remote_modified'],
                last_crawled=now,
            ))

        if new_sources:
            TVSeriesSource.objects.bulk_create(new_sources, batch_size=500, ignore_conflicts=True)
            self.stdout.write(f"  Created {len(new_sources)} new TVSeriesSource record(s).")

        if update_sources:
            TVSeriesSource.objects.bulk_update(
                update_sources,
                ['remote_modified', 'resolution', 'episodes_indexed', 'last_crawled'],
                batch_size=500,
            )
            self.stdout.write(f"  Updated {len(update_sources)} existing TVSeriesSource record(s).")

        if touched_series_ids:
            recomputed = recompute_series_rollups(touched_series_ids)
            self.stdout.write(f"  Refreshed rollups on {recomputed} TVSeries record(s).")

    def _run_stage2_episodes(self, source_filter: str, force: bool, limit: int, workers: int, timeout: int):
        close_old_connections()
        qs = TVSeriesSource.objects.select_related('series').order_by(
            F('series__imdb_votes').desc(nulls_last=True),
            F('series__imdb_rating').desc(nulls_last=True),
            'id',
        )
        if not force:
            qs = qs.filter(episodes_indexed=False)
        if source_filter:
            qs = qs.filter(source__icontains=source_filter)
        if limit > 0:
            qs = qs[:limit]

        targets = list(qs.only('id', 'series_id', 'source', 'directory_url', 'resolution'))
        total = len(targets)
        if not total:
            self.stdout.write('Stage 2: No pending TVSeriesSource rows to index.')
            return

        self.stdout.write(f"Stage 2: Indexing episodes for {total} source folder(s) with {workers} worker(s)...")
        local_state = threading.local()

        def _worker(src_obj):
            sess = getattr(local_state, 'session', None)
            if sess is None:
                sess = requests.Session()
                sess.headers.update(CRAWL_HEADERS)
                local_state.session = sess
            try:
                ep_data, s_count, e_count, best_res = crawl_episodes_for_directory(
                    src_obj.directory_url, session=sess, timeout=timeout,
                )
                return src_obj, ep_data, s_count, e_count, best_res, None
            except Exception as exc:
                return src_obj, None, 0, 0, '', exc

        now = timezone.now()
        batch_updates = []
        touched_series = set()
        ok_count = 0
        err_count = 0
        total_eps_indexed = 0

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_worker, s) for s in targets]
            for idx, fut in enumerate(as_completed(futures), start=1):
                src_obj, ep_data, s_count, e_count, best_res, err = fut.result()
                if err is not None:
                    err_count += 1
                    continue

                src_obj.episodes_data = ep_data
                src_obj.season_count = s_count
                src_obj.episode_count = e_count
                src_obj.episodes_indexed = True
                src_obj.last_crawled = now
                if RES_PRIORITY.get(best_res, 0) > RES_PRIORITY.get(src_obj.resolution or '', 0):
                    src_obj.resolution = best_res
                batch_updates.append(src_obj)
                touched_series.add(src_obj.series_id)
                ok_count += 1
                total_eps_indexed += e_count

                if len(batch_updates) >= 100:
                    close_old_connections()
                    TVSeriesSource.objects.bulk_update(
                        batch_updates,
                        ['episodes_data', 'season_count', 'episode_count', 'episodes_indexed', 'resolution', 'last_crawled'],
                        batch_size=100,
                    )
                    recompute_series_rollups(touched_series)
                    batch_updates.clear()
                    touched_series.clear()
                    self.stdout.write(
                        f"  [{idx}/{total}] indexed={ok_count} errors={err_count} episodes={total_eps_indexed}"
                    )

        if batch_updates:
            close_old_connections()
            TVSeriesSource.objects.bulk_update(
                batch_updates,
                ['episodes_data', 'season_count', 'episode_count', 'episodes_indexed', 'resolution', 'last_crawled'],
                batch_size=100,
            )
            recompute_series_rollups(touched_series)

        self.stdout.write(
            self.style.SUCCESS(
                f"Stage 2 complete: {ok_count}/{total} folders indexed, "
                f"{total_eps_indexed} episode(s) mapped, {err_count} error(s)."
            )
        )
