"""Add Movie.imdb_votes and PostgreSQL partial sort indexes for votes/recent."""

from django.db import migrations, models


def create_imdb_votes_indexes(apps, schema_editor):
    if schema_editor.connection.vendor != 'postgresql':
        return

    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS movies_movie_primary_imdb_votes_idx
            ON movies_movie (imdb_votes DESC NULLS LAST, id DESC)
            WHERE is_primary_copy = true;
            """
        )
        cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS movies_movie_primary_recent_idx
            ON movies_movie (last_crawled DESC NULLS LAST, id DESC)
            WHERE is_primary_copy = true;
            """
        )


def drop_imdb_votes_indexes(apps, schema_editor):
    if schema_editor.connection.vendor != 'postgresql':
        return

    with schema_editor.connection.cursor() as cursor:
        cursor.execute("DROP INDEX IF EXISTS movies_movie_primary_imdb_votes_idx;")
        cursor.execute("DROP INDEX IF EXISTS movies_movie_primary_recent_idx;")


class Migration(migrations.Migration):

    dependencies = [
        ('movies', '0013_postgres_search_and_sort_indexes'),
    ]

    operations = [
        migrations.AddField(
            model_name='movie',
            name='imdb_votes',
            field=models.IntegerField(blank=True, db_index=True, null=True),
        ),
        migrations.RunPython(create_imdb_votes_indexes, reverse_code=drop_imdb_votes_indexes),
    ]
