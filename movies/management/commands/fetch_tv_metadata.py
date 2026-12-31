"""
Batch-enrich TVSeries metadata (posters, backdrops, overviews, cast, creators,
networks, trailers) from TMDB, prioritizing highest-voted IMDb shows first.
"""

import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from django.core.management.base import BaseCommand
from django.db import close_old_connections
from django.db.models import F, Q

from movies.cache_utils import invalidate_tv_catalog_cache
from movies.models import TVSeries
from movies.tv_services import enrich_tv_series_metadata


class Command(BaseCommand):
    help = "Fetch TMDB posters, backdrops, cast, creators, and trailers for TVSeries."

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=200, help='Max series to enrich (0 = all).')
        parser.add_argument('--workers', type=int, default=4, help='Concurrent TMDB worker threads.')
        parser.add_argument('--delay', type=float, default=0.15, help='Per-request sleep delay in seconds.')
        parser.add_argument('--only-missing-posters', action='store_true', help='Only enrich series missing posters.')
        parser.add_argument('--force', action='store_true', help='Re-fetch even already enriched series.')

    def handle(self, *args, **options):
        limit = options['limit']
        workers = max(1, options['workers'])
        delay = max(0.0, options['delay'])
        only_missing_posters = options['only_missing_posters']
        force = options['force']

        close_old_connections()
        qs = TVSeries.objects.all()
        if not force:
            if only_missing_posters:
                qs = qs.filter(Q(poster_url__isnull=True) | Q(poster_url=''))
            else:
                qs = qs.filter(
                    Q(metadata_status='missing') | Q(poster_url__isnull=True) | Q(poster_url='')
                ).exclude(metadata_status='not_found')

        qs = qs.order_by(
            F('imdb_votes').desc(nulls_last=True),
            F('imdb_rating').desc(nulls_last=True),
            'id',
        )
        if limit and limit > 0:
            qs = qs[:limit]

        targets = list(qs)
        total = len(targets)
        if not total:
            self.stdout.write('No TVSeries rows need TMDB metadata enrichment.')
            return

        self.stdout.write(f"Enriching {total} TVSeries row(s) with {workers} worker(s)...")

        def _work(series):
            close_old_connections()
            if delay > 0:
                time.sleep(delay)
            try:
                return enrich_tv_series_metadata(series)
            except Exception as exc:
                return False, str(exc)

        ok = 0
        fail = 0
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_work, s) for s in targets]
            for idx, fut in enumerate(as_completed(futs), start=1):
                success, _msg = fut.result()
                if success:
                    ok += 1
                else:
                    fail += 1
                if idx % 50 == 0 or idx == total:
                    elapsed = max(0.1, time.time() - t0)
                    rate = idx / elapsed
                    self.stdout.write(f"  [{idx}/{total}] ok={ok} not_found={fail} ({rate:.1f}/s)")

        invalidate_tv_catalog_cache()
        self.stdout.write(self.style.SUCCESS(f"TMDB TV enrichment complete: ok={ok}, not_found={fail}."))
