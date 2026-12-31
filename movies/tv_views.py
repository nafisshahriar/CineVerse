"""
TV Series catalog views, filtering, AJAX endpoints, and episode browser API.
Strictly isolated from the Movie catalog views so Movie performance & tests
remain completely unaffected.
"""

import random
from urllib.parse import urljoin

from django.conf import settings
from django.core.cache import cache
from django.db.models import Case, Count, F, FloatField, Max, Min, Q, Value, When
from django.db.models.functions import Cast, Coalesce
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.template.loader import render_to_string
from django.utils import timezone

from .cache_utils import TV_INDEX_SUMMARY_CACHE_KEY, invalidate_tv_catalog_cache
from .models import TVSeries, TVSeriesSource
from .pagination import WindowCountPaginator
from .tv_services import (
    RES_PRIORITY,
    crawl_episodes_for_directory,
    enrich_tv_series_metadata,
    recompute_series_rollups,
)
from .views import get_page_range

TV_GENRES = [
    'Action & Adventure', 'Animation', 'Comedy', 'Crime', 'Documentary',
    'Drama', 'Family', 'Fantasy', 'History', 'Horror', 'Kids', 'Mystery',
    'Reality', 'Romance', 'Sci-Fi & Fantasy', 'Science Fiction',
    'Thriller', 'War & Politics', 'Western',
]

TV_CATEGORY_OPTIONS = ['TV Series', 'Korean Drama', 'Anime', 'Mini Series']

# Match both TMDB TV genre labels and IMDb genre labels seamlessly
_GENRE_ALIASES = {
    'action & adventure': ['Action & Adventure', 'Action', 'Adventure'],
    'action': ['Action', 'Action & Adventure'],
    'adventure': ['Adventure', 'Action & Adventure'],
    'sci-fi & fantasy': ['Sci-Fi & Fantasy', 'Science Fiction', 'Sci-Fi', 'Fantasy'],
    'science fiction': ['Science Fiction', 'Sci-Fi', 'Sci-Fi & Fantasy'],
    'sci-fi': ['Science Fiction', 'Sci-Fi', 'Sci-Fi & Fantasy'],
    'war & politics': ['War & Politics', 'War'],
    'war': ['War', 'War & Politics'],
}


def get_filtered_series_queryset(request):
    """Multi-parameter filtering & Bayesian weighted IMDb sorting for TVSeries."""
    q = request.GET.get('q', '').strip()
    year_from = request.GET.get('year_from', '').strip()
    year_to = request.GET.get('year_to', '').strip()
    min_rating = request.GET.get('min_rating', '').strip()
    min_votes = request.GET.get('min_votes', '').strip()
    sort_by = request.GET.get('sort', 'rating').strip()
    category = request.GET.get('category', '').strip()
    language = request.GET.get('language', '').strip()
    source = request.GET.get('source', '').strip()
    resolution = request.GET.get('resolution', '').strip()
    missing = request.GET.get('missing', '').strip()

    # Auto-swap reversed year ranges
    try:
        yf_int = int(year_from) if year_from else None
    except ValueError:
        yf_int = None
    try:
        yt_int = int(year_to) if year_to else None
    except ValueError:
        yt_int = None
    if yf_int is not None and yt_int is not None and yf_int > yt_int:
        yf_int, yt_int = yt_int, yf_int
        year_from, year_to = str(yf_int), str(yt_int)

    # Multi-genre support (?genre=A&genre=B or ?genre=A,B)
    raw_genres = list(request.GET.getlist('genres')) + list(request.GET.getlist('genre'))
    genres_param = []
    seen_genres = set()
    for rg in raw_genres:
        for part in rg.split(','):
            g_clean = part.strip()
            if g_clean and g_clean.lower() not in seen_genres:
                seen_genres.add(g_clean.lower())
                genres_param.append(g_clean)

    qs = TVSeries.objects.all()

    if q:
        mq = (
            Q(clean_title__icontains=q)
            | Q(title__icontains=q)
            | Q(creators__icontains=q)
            | Q(cast__icontains=q)
        )
        if q.isdigit():
            mq |= Q(year_str__icontains=q)
        qs = qs.filter(mq)

    if category:
        qs = qs.filter(category__iexact=category)

    if language:
        qs = qs.filter(language__iexact=language)

    if source:
        qs = qs.filter(sources_text__icontains=source)

    if resolution:
        qs = qs.filter(best_resolution__iexact=resolution)

    if yf_int is not None:
        qs = qs.filter(start_year__gte=yf_int)
    if yt_int is not None:
        qs = qs.filter(start_year__lte=yt_int)

    if min_rating:
        try:
            mr = float(min_rating)
            qs = qs.filter(imdb_rating__gte=mr)
        except ValueError:
            pass

    if min_votes:
        try:
            mv = int(min_votes)
            if mv > 0:
                qs = qs.filter(
                    Q(imdb_votes__gte=mv) | (Q(imdb_votes__isnull=True) & Q(vote_count__gte=mv))
                )
        except ValueError:
            pass

    if genres_param:
        for g in genres_param:
            aliases = _GENRE_ALIASES.get(g.lower(), [g])
            g_q = Q()
            for a in aliases:
                g_q |= Q(genres__icontains=a)
            qs = qs.filter(g_q)

    if missing == 'poster':
        qs = qs.filter(Q(poster_url__isnull=True) | Q(poster_url=''))
    elif missing == 'imdb':
        qs = qs.filter(imdb_rating__isnull=True)
    elif missing == 'genres':
        qs = qs.filter(Q(genres__isnull=True) | Q(genres=''))

    if sort_by == 'rating':
        # Bayesian Weighted IMDb Rating for TV (m=2500, C=7.2)
        v_expr = Cast(Coalesce(F('imdb_votes'), F('vote_count'), Value(0)), FloatField())
        weighted_expr = Case(
            When(
                imdb_rating__isnull=False,
                then=(v_expr * F('imdb_rating') + Value(2500.0 * 7.2)) / (v_expr + Value(2500.0)),
            ),
            default=Value(None),
            output_field=FloatField(),
        )
        qs = qs.annotate(weighted_imdb=weighted_expr).order_by(
            F('weighted_imdb').desc(nulls_last=True),
            F('imdb_votes').desc(nulls_last=True),
            F('popularity').desc(nulls_last=True),
            '-id',
        )
    elif sort_by == 'raw_rating':
        qs = qs.order_by(
            F('imdb_rating').desc(nulls_last=True),
            F('imdb_votes').desc(nulls_last=True),
            '-id',
        )
    elif sort_by == 'popularity':
        qs = qs.order_by(
            F('popularity').desc(nulls_last=True),
            F('imdb_votes').desc(nulls_last=True),
            '-id',
        )
    elif sort_by == 'votes':
        qs = qs.annotate(
            effective_votes=Coalesce(F('imdb_votes'), F('vote_count'))
        ).order_by(
            F('effective_votes').desc(nulls_last=True),
            F('imdb_rating').desc(nulls_last=True),
            '-id',
        )
    elif sort_by == 'recent':
        qs = qs.order_by(F('last_crawled').desc(nulls_last=True), '-id')
    elif sort_by == '-year':
        qs = qs.order_by(
            F('start_year').desc(nulls_last=True),
            F('imdb_votes').desc(nulls_last=True),
            '-id',
        )
    elif sort_by == 'year':
        qs = qs.order_by(F('start_year').asc(nulls_last=True), 'id')
    elif sort_by == 'title':
        qs = qs.order_by(F('clean_title').asc(nulls_last=True), 'id')
    elif sort_by == '-title':
        qs = qs.order_by(F('clean_title').desc(nulls_last=True), '-id')
    else:
        v_expr = Cast(Coalesce(F('imdb_votes'), F('vote_count'), Value(0)), FloatField())
        weighted_expr = Case(
            When(
                imdb_rating__isnull=False,
                then=(v_expr * F('imdb_rating') + Value(2500.0 * 7.2)) / (v_expr + Value(2500.0)),
            ),
            default=Value(None),
            output_field=FloatField(),
        )
        qs = qs.annotate(weighted_imdb=weighted_expr).order_by(
            F('weighted_imdb').desc(nulls_last=True),
            F('imdb_votes').desc(nulls_last=True),
            '-id',
        )

    qs = qs.only(
        'id', 'title', 'clean_title', 'start_year', 'end_year', 'year_str',
        'poster_url', 'genres', 'language', 'category', 'best_resolution',
        'sources_text', 'total_seasons', 'total_episodes', 'imdb_id',
        'imdb_rating', 'imdb_votes', 'popularity', 'vote_count', 'metadata_status',
        'last_crawled',
    )

    filters = {
        'year_from': year_from,
        'year_to': year_to,
        'min_rating': min_rating,
        'min_votes': min_votes,
        'sort': sort_by,
        'genres': genres_param,
        'category': category,
        'language': language,
        'source': source,
        'resolution': resolution,
        'missing': missing,
    }
    return qs, filters, q


def _get_cached_tv_summary() -> dict:
    cached = cache.get(TV_INDEX_SUMMARY_CACHE_KEY)
    if cached is not None:
        return cached

    stats = TVSeries.objects.aggregate(
        min_year=Min('start_year', filter=Q(start_year__isnull=False)),
        max_year=Max('start_year', filter=Q(start_year__isnull=False)),
        total_series=Count('id'),
        missing_posters=Count('id', filter=Q(poster_url__isnull=True) | Q(poster_url='')),
    )
    stats['total_sources'] = TVSeriesSource.objects.count()

    combined_meta = list(
        TVSeriesSource.objects.exclude(source='').order_by().annotate(_kind=Value('source')).values_list('_kind', 'source')
        .union(TVSeries.objects.exclude(language='').order_by().annotate(_kind=Value('language')).values_list('_kind', 'language'))
        .union(TVSeries.objects.exclude(category='').order_by().annotate(_kind=Value('category')).values_list('_kind', 'category'))
    )
    sources = sorted({val for k, val in combined_meta if k == 'source' and val}, key=str.lower)
    if not sources:
        sources = ['Dhaka-Flix 10', 'Dhaka-Flix 12', 'Dhaka-Flix 14', 'E-Box', 'E-Box Anime']
    languages = sorted({val for k, val in combined_meta if k == 'language' and val}, key=str.lower)
    categories = sorted({val for k, val in combined_meta if k == 'category' and val}, key=str.lower)
    if not categories:
        categories = list(TV_CATEGORY_OPTIONS)

    summary = {'stats': stats, 'sources': sources, 'languages': languages, 'categories': categories}
    ttl = getattr(settings, 'CATALOG_STATS_CACHE_SECONDS', 60)
    if ttl > 0:
        cache.set(TV_INDEX_SUMMARY_CACHE_KEY, summary, ttl)
    return summary


def series_index(request):
    """Main TV Series listing page matching CineVerse Obsidian Cinema design."""
    series_qs, filters, q = get_filtered_series_queryset(request)
    page = request.GET.get('page', 1)

    paginator = WindowCountPaginator(series_qs, 48)
    series_page = paginator.get_page(page)

    summary = _get_cached_tv_summary()
    stats = summary['stats']
    min_year = stats['min_year'] or 1960
    max_year = stats['max_year'] or 2026
    years = list(range(max_year, min_year - 1, -1))

    context = {
        'series_list': series_page,
        'query': q,
        'years': years,
        'filters': filters,
        'total_count': paginator.count,
        'unique_series_count': stats['total_series'],
        'total_sources_count': stats['total_sources'],
        'missing_posters_count': stats['missing_posters'],
        'page_range': get_page_range(series_page.number, paginator.num_pages),
        'category_options': summary['categories'],
        'language_options': summary['languages'],
        'source_options': summary['sources'],
        'resolution_options': [
            ('4K', '4K UHD'),
            ('1080P', '1080p FHD'),
            ('720P', '720p HD'),
            ('480P', '480p SD'),
        ],
        'genre_options': TV_GENRES,
        'rating_options': [
            ('9', 'IMDb 9.0+ ⭐'),
            ('8', 'IMDb 8.0+ ⭐'),
            ('7', 'IMDb 7.0+ ⭐'),
            ('6', 'IMDb 6.0+ ⭐'),
            ('5', 'IMDb 5.0+ ⭐'),
        ],
        'votes_options': [
            ('1000', '1K+ votes'),
            ('10000', '10K+ votes'),
            ('50000', '50K+ votes'),
            ('100000', '100K+ votes'),
        ],
        'sort_options': [
            ('rating', '⭐ Top Rated (IMDb)'),
            ('popularity', '🔥 Most Popular'),
            ('votes', '🗳️ Most IMDb Votes'),
            ('raw_rating', '💎 Raw IMDb Score'),
            ('-year', '📅 Newest First'),
            ('year', '📅 Oldest First'),
            ('recent', '🆕 Recently Added'),
            ('title', '🔤 Title A-Z'),
            ('-title', '🔤 Title Z-A'),
        ],
        'manage_require_auth': getattr(settings, 'MANAGE_REQUIRE_AUTH', False),
    }
    return render(request, 'movies/series_index.html', context)


def series_search_ajax(request):
    """AJAX endpoint for instant TV series filtering & pagination."""
    series_qs, filters, q = get_filtered_series_queryset(request)
    page = request.GET.get('page', 1)

    paginator = WindowCountPaginator(series_qs, 48)
    series_page = paginator.get_page(page)
    page_range = get_page_range(series_page.number, paginator.num_pages)

    html = render_to_string('movies/_series_cards.html', {
        'series_list': series_page,
        'total_count': paginator.count,
    })
    pagination_html = render_to_string('movies/_series_pagination.html', {
        'series_list': series_page,
        'query': q,
        'filters': filters,
        'page_range': page_range,
    })
    return JsonResponse({
        'html': html,
        'pagination_html': pagination_html,
        'count': paginator.count,
        'num_pages': paginator.num_pages,
        'current_page': series_page.number,
    })


def random_series_ajax(request):
    """Pick a random TV series matching active filters."""
    series_qs, _filters, _q = get_filtered_series_queryset(request)
    ids_qs = series_qs.order_by().values_list('id', flat=True)
    count = ids_qs.count()
    if count == 0:
        return JsonResponse({'success': False, 'message': 'No matching TV series found.'})
    series_id = ids_qs[random.randint(0, count - 1)]
    return JsonResponse({'success': True, 'series_id': series_id, 'count': count})


def _serialize_series_sources(series, skip_live_index: bool = False) -> list:
    sources_qs = list(series.sources.all().order_by('source', '-resolution', 'id'))
    touched = False

    for src in sources_qs:
        if not src.episodes_indexed and not skip_live_index:
            try:
                ep_data, s_count, e_count, best_res = crawl_episodes_for_directory(
                    src.directory_url, timeout=2.5,
                )
                src.episodes_data = ep_data
                src.season_count = s_count
                src.episode_count = e_count
                src.episodes_indexed = True
                src.last_crawled = timezone.now()
                if RES_PRIORITY.get(best_res, 0) > RES_PRIORITY.get(src.resolution or '', 0):
                    src.resolution = best_res
                src.save(update_fields=[
                    'episodes_data', 'season_count', 'episode_count',
                    'episodes_indexed', 'resolution', 'last_crawled',
                ])
                touched = True
            except Exception:
                # Never fail on Render where LAN ISP servers aren't reachable
                pass

    if touched:
        recompute_series_rollups([series.id])
        series.refresh_from_db(fields=['total_seasons', 'total_episodes', 'best_resolution', 'sources_text'])

    payload = []
    for src in sources_qs:
        base_url = src.directory_url if src.directory_url.endswith('/') else src.directory_url + '/'
        seasons_out = []
        for s_block in (src.episodes_data or []):
            eps_out = []
            for ep in (s_block.get('episodes') or []):
                rel = ep.get('rel_url') or ''
                full_ep_url = urljoin(base_url, rel) if rel else base_url
                eps_out.append({
                    'ep': ep.get('ep', 0),
                    'name': ep.get('name', ''),
                    'url': full_ep_url,
                    'res': ep.get('res', '') or src.resolution or '',
                })
            seasons_out.append({
                'season': s_block.get('season', 1),
                'label': s_block.get('label', f"Season {s_block.get('season', 1)}"),
                'episodes': eps_out,
            })
        payload.append({
            'id': src.id,
            'source': src.source,
            'directory_url': src.directory_url,
            'resolution': src.resolution or '',
            'audio_info': src.audio_info or '',
            'season_count': src.season_count,
            'episode_count': src.episode_count,
            'episodes_indexed': src.episodes_indexed,
            'seasons': seasons_out,
        })
    return payload


def _can_manage(request) -> bool:
    return (not getattr(settings, 'MANAGE_REQUIRE_AUTH', False)) or (
        request.user.is_authenticated and request.user.is_staff
    )


def series_detail_ajax(request, series_id):
    """Return full TV series details, cast/creators, and per-server season/episode lists."""
    series = get_object_or_404(TVSeries.objects.prefetch_related('sources'), pk=series_id)
    skip_live_index = request.GET.get('skip_live_index', '') in ('1', 'true', 'yes')

    if not series.poster_url and series.metadata_status == 'missing':
        try:
            ok, _msg = enrich_tv_series_metadata(series)
            if ok:
                invalidate_tv_catalog_cache()
                series.refresh_from_db()
        except Exception:
            pass

    sources_payload = _serialize_series_sources(series, skip_live_index=skip_live_index)

    return JsonResponse({
        'success': True,
        'id': series.id,
        'title': series.display_title,
        'year_display': series.year_display,
        'start_year': series.start_year,
        'category': series.category,
        'language': series.language,
        'poster_url': series.poster_url,
        'backdrop_url': series.backdrop_url,
        'overview': series.overview,
        'tagline': series.tagline,
        'genres': series.genre_list,
        'total_seasons': series.total_seasons,
        'total_episodes': series.total_episodes,
        'episode_runtime': series.episode_runtime,
        'series_status': series.series_status,
        'imdb_id': series.imdb_id,
        'imdb_rating': series.imdb_rating,
        'imdb_votes': series.imdb_votes,
        'imdb_votes_display': series.imdb_votes_display,
        'popularity': series.popularity,
        'networks': series.networks or [],
        'creators': series.creators or [],
        'cast': series.cast or [],
        'trailer_key': series.trailer_key or '',
        'trailer_url': series.trailer_url or '',
        'best_resolution': series.best_resolution or '',
        'season_badge': series.season_badge,
        'sources': sources_payload,
        'can_manage': _can_manage(request),
    })


def series_refresh_ajax(request, series_id):
    """Refresh TMDB metadata, optionally override year/IMDb ID, or rescan episodes."""
    series = get_object_or_404(TVSeries.objects.prefetch_related('sources'), pk=series_id)
    can_mgr = _can_manage(request)

    force_imdb = False
    if request.method == 'POST' and can_mgr:
        new_year = request.POST.get('year', '').strip()
        new_imdb = request.POST.get('imdb_id', '').strip()
        updates = []
        if new_year and new_year.isdigit():
            yr_i = int(new_year)
            if 1920 <= yr_i <= 2035:
                series.start_year = yr_i
                series.year_str = str(yr_i)
                updates.extend(['start_year', 'year_str'])
        if new_imdb:
            if not new_imdb.startswith('tt') and new_imdb.isdigit():
                new_imdb = f'tt{new_imdb}'
            series.imdb_id = new_imdb[:20]
            updates.append('imdb_id')
            force_imdb = True
        if updates:
            series.save(update_fields=updates)

    refresh_eps = (
        request.GET.get('refresh_episodes') == '1'
        or request.POST.get('refresh_episodes') == '1'
    )
    if refresh_eps:
        for src in series.sources.all():
            try:
                ep_data, s_count, e_count, best_res = crawl_episodes_for_directory(
                    src.directory_url, timeout=8,
                )
                src.episodes_data = ep_data
                src.season_count = s_count
                src.episode_count = e_count
                src.episodes_indexed = True
                src.last_crawled = timezone.now()
                if RES_PRIORITY.get(best_res, 0) > RES_PRIORITY.get(src.resolution or '', 0):
                    src.resolution = best_res
                src.save(update_fields=[
                    'episodes_data', 'season_count', 'episode_count',
                    'episodes_indexed', 'resolution', 'last_crawled',
                ])
            except Exception:
                pass
        recompute_series_rollups([series.id])
        series.refresh_from_db()

    ok, msg = True, 'Episodes rescanned.'
    if not refresh_eps or force_imdb or not series.poster_url:
        ok, msg = enrich_tv_series_metadata(series, force_imdb_id=force_imdb)
        invalidate_tv_catalog_cache()
        series.refresh_from_db()

    return JsonResponse({
        'success': ok,
        'message': msg,
        'id': series.id,
        'title': series.display_title,
        'year_display': series.year_display,
        'poster_url': series.poster_url,
        'imdb_rating': series.imdb_rating,
        'imdb_votes_display': series.imdb_votes_display,
        'genres': series.genre_list,
        'season_badge': series.season_badge,
        'sources': _serialize_series_sources(series, skip_live_index=True),
    })
