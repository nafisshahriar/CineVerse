"""Purge wrongly imported TV series / episode records and series CrawledDirectory rows."""

import os
from urllib.parse import unquote, urlparse

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from movies.cache_utils import invalidate_catalog_cache
from movies.models import CrawledDirectory, Movie
from movies.services import reconcile_copy_groups
from movies.utils import is_series_directory, is_series_episode_file


class Command(BaseCommand):
    help = "Remove TV/web series and episode records accidentally imported into the movie catalog."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would be deleted without modifying the database.",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        close_old_connections()

        bad_movies = []
        touched_group_keys = set()

        qs = Movie.objects.values("id", "clean_title", "title", "year", "file_url", "directory_url", "group_key")
        for row in qs.iterator(chunk_size=2000):
            furl = row["file_url"] or ""
            durl = row["directory_url"] or ""
            fname = os.path.basename(unquote(urlparse(furl).path))
            is_bad = (
                is_series_directory("", furl)
                or is_series_directory("", durl)
                or is_series_episode_file(fname, furl)
            )
            if is_bad:
                bad_movies.append(row)
                if row["group_key"]:
                    touched_group_keys.add(row["group_key"])

        bad_dir_ids = []
        for row in CrawledDirectory.objects.values("id", "url").iterator(chunk_size=2000):
            if is_series_directory("", row["url"] or ""):
                bad_dir_ids.append(row["id"])

        self.stdout.write(f"Found {len(bad_movies)} TV series/episode Movie row(s) to purge.")
        self.stdout.write(f"Found {len(bad_dir_ids)} TV series CrawledDirectory row(s) to purge.")

        for sample in bad_movies[:25]:
            label = sample["clean_title"] or sample["title"]
            self.stdout.write(f"  [SAMPLE] id={sample['id']} | {label} ({sample['year']}) | {unquote(sample['file_url'])[-85:]}")

        if dry_run:
            self.stdout.write(self.style.WARNING("[DRY RUN] No database changes made."))
            return

        if bad_movies:
            bad_ids = [r["id"] for r in bad_movies]
            total_deleted = 0
            for i in range(0, len(bad_ids), 500):
                close_old_connections()
                deleted, _ = Movie.objects.filter(id__in=bad_ids[i : i + 500]).delete()
                total_deleted += deleted
            self.stdout.write(self.style.SUCCESS(f"Deleted {len(bad_ids)} series/episode Movie row(s) ({total_deleted} total objects)."))

        if bad_dir_ids:
            for i in range(0, len(bad_dir_ids), 500):
                close_old_connections()
                CrawledDirectory.objects.filter(id__in=bad_dir_ids[i : i + 500]).delete()
            self.stdout.write(self.style.SUCCESS(f"Deleted {len(bad_dir_ids)} series CrawledDirectory row(s)."))

        if touched_group_keys:
            reconcile_copy_groups(group_keys=touched_group_keys)
        if bad_movies or bad_dir_ids:
            invalidate_catalog_cache()

        self.stdout.write(self.style.SUCCESS("[OK] Series purge complete."))
