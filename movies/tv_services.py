"""
TV Series Parsing, Episode Indexing & TMDB TV Metadata Service
==============================================================
Strictly isolated from the Movie catalog so episodes can never pollute movies.
"""

import math
import re
from collections import defaultdict
from typing import Dict, List, Optional, Tuple
from urllib.parse import unquote, urljoin, urlparse

import requests

from movies.services import tmdb_service
from movies.utils import (
    CRAWL_HEADERS,
    MEDIA_EXTS,
    TMDB_LANG_MAP,
    detect_resolution,
    is_directory_link,
    list_h5ai_directory,
    normalize_imdb_id,
    normalize_title_for_match,
    title_similarity,
)

TV_MEDIA_EXTS = MEDIA_EXTS + ('.xvid', '.mpg', '.mpeg', '.rmvb', '.ogm')

DEFAULT_TV_ROOTS: List[Dict[str, str]] = [
    {
        'name': 'Dhaka-Flix 12',
        'url': 'http://172.16.50.12/DHAKA-FLIX-12/TV-WEB-Series/',
        'mode': 'buckets',
        'category': 'TV Series',
        'language': '',
    },
    {
        'name': 'Dhaka-Flix 14',
        'url': 'http://172.16.50.14/DHAKA-FLIX-14/KOREAN%20TV%20%26%20WEB%20Series/',
        'mode': 'direct',
        'category': 'Korean Drama',
        'language': 'Korean',
    },
    {
        'name': 'Dhaka-Flix 10',
        'url': 'http://172.16.50.10/DHAKA-FLIX-10/Anime%20%26%20Cartoon%20TV%20Series/',
        'mode': 'buckets',
        'category': 'Anime',
        'language': 'Japanese',
    },
    {
        'name': 'E-Box',
        'url': 'http://fs.ebox.live/TV-Series/',
        'mode': 'country_buckets',
        'category': 'TV Series',
        'language': '',
    },
    {
        'name': 'E-Box Anime',
        'url': 'http://fs.ebox.live/Animated%20and%20Anime-Series/',
        'mode': 'direct',
        'category': 'Anime',
        'language': 'Japanese',
    },
    {
        'name': 'E-Box Anime',
        'url': 'http://fs.ebox.live/Anime/Series/',
        'mode': 'direct',
        'category': 'Anime',
        'language': 'Japanese',
    },
]

EBOX_COUNTRY_LANG_MAP: Dict[str, str] = {
    'arabic-tv-series': 'Arabic',
    'australian-tv-series': 'English',
    'british-tv-series': 'English',
    'canadian-tv-series': 'English',
    'chinese-tv-series': 'Chinese',
    'danish-tv-series': 'Danish',
    'egyptian-tv-series': 'Arabic',
    'english-tv-series': 'English',
    'french-tv-series': 'French',
    'german-tv-series': 'German',
    'indian-tv-series': 'Hindi',
    'indonesia-tv-series': 'Indonesian',
    'indonesian-tv-series': 'Indonesian',
    'irish-tv-series': 'English',
    'israeli-tv-series': 'Hebrew',
    'italian-tv-series': 'Italian',
    'japanese-tv-series': 'Japanese',
    'korean-tv-series': 'Korean',
    'norwegian-tv-series': 'Norwegian',
    'other-tv-series': '',
    'pakistani-tv-series': 'Urdu',
    'russian-tv-series': 'Russian',
    'spanish-tv-series': 'Spanish',
    'swedish-tv-series': 'Swedish',
    'thai-tv-series': 'Thai',
    'turkish-tv-series': 'Turkish',
}

TV_SKIP_SUBDIRS = {
    'subs', 'sub', 'subtitle', 'subtitles', 'sample', 'samples',
    'extras', 'extra', 'trailers', 'trailer', 'featurettes', 'featurette',
    'ost', 'soundtrack', 'soundtracks', 'wallpapers', 'posters', 'artwork',
    'fonts', 'cd', 'bonus',
}

RES_PRIORITY = {'4K': 4, '2160P': 4, '1080P': 3, '720P': 2, '480P': 1, '': 0}

_DHAKA_TV_TAG_RE = re.compile(
    r'\(\s*(TV\s+Mini\s+Series|TV\s+Series|TV\s+Cartoon|TV\s+Show|Mini\s+Series|Web\s+Series|TV\s+Special)'
    r'(?:\s+(19\d\d|20[0-3]\d)(?:\s*[–\-—~]+\s*(19\d\d|20[0-3]\d)?)?)?\s*\)',
    re.I,
)
_PAREN_YEAR_RANGE_RE = re.compile(
    r'[\(\[]\s*(19\d\d|20[0-3]\d)(?:\s*[–\-—~]+\s*(19\d\d|20[0-3]\d)?)?\s*[\)\]]'
)
_AUDIO_TAG_RE = re.compile(
    r'\[\s*(Dual\s*Audio|Multi\s*Audio|Hindi\s*Dubbed|Eng(?:lish)?\s*Dubbed|Bangla\s*Dubbed|Korean\s*Language)\s*\]',
    re.I,
)
_BRACKET_NOISE_RE = re.compile(
    r'\[\s*(?:All\s*Seasons?|Complete(?:\s*Series)?|Ongoing|Completed|Dual\s*Audio|Multi\s*Audio|'
    r'Hindi\s*Dubbed|Eng(?:lish)?\s*Dubbed|Bangla\s*Dubbed|Korean\s*Language|E-?BOX|MYFLIX|'
    r'HEVC|x265|x264|10bit|ESub|MSub|MSubs|SoftSub|HardSub|WEB-?DL|WEBRip|BluRay|BDRip|HDRip)'
    r'[^\]]*\]',
    re.I,
)
_RES_STRIP_RE = re.compile(r'(?:^|[\s._\-\(\[])(2160p|4k|1080p|720p|480p)(?:$|[\s._\-\)\]])', re.I)

_SEASON_PATTERNS = [
    re.compile(r'\b(?:season|series|book|chapter|cour)[\s._-]*(\d{1,2})\b', re.I),
    re.compile(r'(?:^|[\s._\-\(\[])s(\d{1,2})(?:$|[\s._\-\)\]])', re.I),
    re.compile(r'\b(?:vol(?:ume)?|part)[\s._-]*(\d{1,2})\b', re.I),
]
_SPECIAL_DIR_RE = re.compile(r'\b(?:specials?|ova|oad|ona|extras?|movies?\s*&\s*specials?)\b', re.I)

_EP_SE_RE = re.compile(r'(?:^|[^a-z0-9])s(\d{1,2})\s*[._-]?\s*e(\d{1,3})(?:[^a-z0-9]|$)', re.I)
_EP_X_RE = re.compile(r'(?:^|[^a-z0-9])(\d{1,2})x(\d{2,3})(?:[^a-z0-9]|$)', re.I)
_EP_WORD_RE = re.compile(r'(?:^|[^a-z0-9])(?:ep(?:isode)?|e)[\s._-]*(\d{1,3})(?:[^a-z0-9]|$)', re.I)
_EP_LEAD_NUM_RE = re.compile(r'^(\d{1,3})(?:\s*[\.\-–—_:]\s*|\s+)(.+)$')
_EP_RELEASE_NOISE_RE = re.compile(
    r'\b(?:2160p|1080p|720p|480p|4k|web-?dl|webrip|bluray|bdrip|brrip|hdtv|hdrip|tvrip|dvdrip|'
    r'x264|x265|hevc|h\.?264|h\.?265|10bit|aac\d*\.?\d*|ac3|eac3|ddp\d*\.?\d*|dd5\.1|dts|'
    r'esub|msub|msubs|softsub|hardsub|dual[\s._-]*audio|multi[\s._-]*audio|e-?box|myflix|'
    r'nf|amzn|dsnp|hmax|atvp|hulu|pcok|pahe|msmod|aceares|mkvcage|rarbg|psa|galaxy|megusta)\b.*$',
    re.I,
)


def make_series_group_key(clean_title: str, start_year: Optional[int] = None) -> str:
    """Build deterministic grouping key for matching a series across servers."""
    norm = normalize_title_for_match(clean_title)
    if not norm:
        return ''
    if start_year:
        return f"title:{norm}:{start_year}"
    return f"title:{norm}"


def parse_series_folder_name(
    raw_name: str,
    default_category: str = 'TV Series',
    default_language: str = '',
    category_hint: str = '',
) -> Dict:
    """Parse a Dhaka-Flix / E-Box series folder name into structured metadata."""
    decoded = unquote(str(raw_name or '')).strip(' /\\')
    resolution = detect_resolution(decoded)

    audio_matches = _AUDIO_TAG_RE.findall(decoded)
    audio_info = ', '.join(dict.fromkeys(a.strip() for a in audio_matches if a.strip()))[:64]

    category = default_category or 'TV Series'
    language = default_language or ''
    if category_hint:
        hint_key = category_hint.strip(' /\\').lower()
        mapped_lang = EBOX_COUNTRY_LANG_MAP.get(hint_key)
        if mapped_lang:
            language = mapped_lang
        if hint_key == 'korean-tv-series':
            category = 'Korean Drama'

    start_year: Optional[int] = None
    end_year: Optional[int] = None
    year_str = ''
    cleaned = decoded

    # 1. Dhaka-Flix style: Show Name (TV Series 2015–2018) 1080p [Dual Audio]
    m_tv = _DHAKA_TV_TAG_RE.search(cleaned)
    if m_tv:
        tag_kind = re.sub(r'\s+', ' ', m_tv.group(1)).lower()
        if 'mini' in tag_kind and category != 'Anime':
            category = 'Mini Series'
        elif 'cartoon' in tag_kind:
            category = 'Anime'
        if m_tv.group(2):
            start_year = int(m_tv.group(2))
            if m_tv.group(3):
                end_year = int(m_tv.group(3))
                year_str = f"{start_year}–{end_year}"
            else:
                year_str = str(start_year)
        cleaned = cleaned[:m_tv.start()] + ' ' + cleaned[m_tv.end():]
    else:
        # 2. Generic (YYYY) or (YYYY–YYYY)
        paren_matches = [
            m for m in _PAREN_YEAR_RANGE_RE.finditer(cleaned)
            if cleaned[:m.start()].strip(' -._:,#/\\()[]')
        ]
        if paren_matches:
            pm = paren_matches[-1]
            start_year = int(pm.group(1))
            if pm.group(2):
                end_year = int(pm.group(2))
                year_str = f"{start_year}–{end_year}"
            else:
                year_str = str(start_year)
            cleaned = cleaned[:pm.start()] + ' ' + cleaned[pm.end():]

    # Strip audio / release / quality bracket tags
    cleaned = _BRACKET_NOISE_RE.sub(' ', cleaned)
    cleaned = _RES_STRIP_RE.sub(' ', cleaned)
    # Remove trailing orphan release/season markers
    cleaned = re.sub(r'\s*\b(?:all\s+seasons?|complete\s+series|dual\s+audio|multi\s+audio)\b\s*$', '', cleaned, flags=re.I)
    # Convert underscores to spaces (e.g. Appleseed_XIII -> Appleseed XIII)
    cleaned = cleaned.replace('_', ' ')
    # Normalize spaced hyphenated subtitles cleanly without wrecking "365-Repeat"
    cleaned = re.sub(r'\s+', ' ', cleaned).strip(' -–—.,:;()[]')
    # Remove leftover empty parens/brackets
    cleaned = re.sub(r'[\(\[]\s*[\)\]]', '', cleaned).strip(' -–—.,:;')

    if not cleaned:
        cleaned = decoded.replace('_', ' ').strip()

    if not language and category == 'Korean Drama':
        language = 'Korean'

    return {
        'raw_name': decoded,
        'clean_title': cleaned,
        'start_year': start_year,
        'end_year': end_year,
        'year_str': year_str,
        'category': category,
        'language': language,
        'resolution': resolution,
        'audio_info': audio_info,
        'group_key': make_series_group_key(cleaned, start_year),
    }


def parse_season_label(folder_name: str) -> Tuple[int, str]:
    """Extract (season_number, display_label) from a season/volume/part folder name."""
    raw = unquote(str(folder_name or '')).strip(' /\\').replace('_', ' ')
    raw_clean = re.sub(r'\s+', ' ', raw).strip()
    if not raw_clean:
        return 1, 'Season 1'

    if _SPECIAL_DIR_RE.search(raw_clean) and not re.search(r'\bseason[\s._-]*\d+\b', raw_clean, re.I):
        return 0, 'Specials'

    for pat in _SEASON_PATTERNS:
        m = pat.search(raw_clean)
        if m:
            num = int(m.group(1))
            if 'vol' in raw_clean.lower():
                return num, f"Vol. {num}"
            if 'part' in raw_clean.lower() and 'season' not in raw_clean.lower():
                return num, f"Part {num}"
            # Keep short qualifier like "(Korean Language)" if present
            qual = ''
            m_q = re.search(r'\(([^)]{2,30})\)', raw_clean)
            if m_q and not m_q.group(1).isdigit():
                qual = f" ({m_q.group(1).strip()})"
            return num, f"Season {num}{qual}"

    return 1, raw_clean[:40]


def parse_episode_file(filename: str, fallback_season: int = 1, fallback_ep: int = 1) -> Dict:
    """Parse episode number, season number, resolution, and clean display name from filename."""
    raw = unquote(str(filename or '')).strip()
    base = raw
    for ext in TV_MEDIA_EXTS:
        if base.lower().endswith(ext):
            base = base[:-len(ext)]
            break

    res = detect_resolution(base)
    season_num = fallback_season
    ep_num: Optional[int] = None
    title_part = ''

    m_se = _EP_SE_RE.search(base)
    if m_se:
        season_num = int(m_se.group(1))
        ep_num = int(m_se.group(2))
        title_part = base[m_se.end():]
    else:
        m_x = _EP_X_RE.search(base)
        if m_x:
            season_num = int(m_x.group(1))
            ep_num = int(m_x.group(2))
            title_part = base[m_x.end():]
        else:
            m_w = _EP_WORD_RE.search(base)
            if m_w:
                ep_num = int(m_w.group(1))
                title_part = base[m_w.end():]
            else:
                m_lead = _EP_LEAD_NUM_RE.match(base.strip())
                if m_lead:
                    ep_num = int(m_lead.group(1))
                    title_part = m_lead.group(2)

    if ep_num is None:
        ep_num = fallback_ep

    # Clean episode display name (remove brackets, codec/release noise, separators)
    ep_name = title_part.replace('_', ' ').replace('.', ' ')
    ep_name = re.sub(r'\[[^\]]*\]', ' ', ep_name)
    ep_name = _EP_RELEASE_NOISE_RE.sub('', ep_name)
    ep_name = re.sub(r'\s+', ' ', ep_name).strip(' -–—.,:_()[]')
    if len(ep_name) < 2 or ep_name.isdigit():
        ep_name = f"Episode {ep_num}"
    else:
        ep_name = ep_name[:120]

    return {
        'season': season_num,
        'ep': ep_num,
        'name': ep_name,
        'res': res,
    }


def crawl_episodes_for_directory(
    directory_url: str,
    session: Optional[requests.Session] = None,
    timeout: int = 10,
    max_depth: int = 2,
) -> Tuple[List[Dict], int, int, str]:
    """
    Crawl a single series directory up to `max_depth` levels and return compact
    relative-path episodes_data grouped by season:
      (episodes_data, season_count, episode_count, best_resolution)
    """
    base_url = directory_url if directory_url.endswith('/') else directory_url + '/'
    sess = session or requests.Session()
    if session is None:
        sess.headers.update(CRAWL_HEADERS)

    seasons_map: Dict[int, Dict] = {}
    best_res = ''

    def _note_res(r: str):
        nonlocal best_res
        if RES_PRIORITY.get(r, 0) > RES_PRIORITY.get(best_res, 0):
            best_res = r

    def _walk(cur_url: str, depth: int, season_num: int, season_label: str):
        items = list_h5ai_directory(cur_url, timeout=timeout, session=sess)
        subdirs = []
        media_files = []
        for text, full_url, _raw in items:
            clean_name = unquote(urlparse(full_url).path.rstrip('/').split('/')[-1])
            if is_directory_link(full_url, text):
                low = clean_name.lower()
                if low in TV_SKIP_SUBDIRS:
                    continue
                if depth < max_depth:
                    subdirs.append((clean_name, full_url if full_url.endswith('/') else full_url + '/'))
            else:
                low_path = urlparse(full_url).path.lower()
                if low_path.endswith(TV_MEDIA_EXTS):
                    media_files.append((clean_name, full_url))

        if media_files:
            media_files.sort(key=lambda x: x[0].lower())
            for idx, (fname, furl) in enumerate(media_files, start=1):
                parsed = parse_episode_file(fname, fallback_season=season_num, fallback_ep=idx)
                eff_season = parsed['season']
                if eff_season == season_num:
                    eff_label = season_label
                elif eff_season == 0:
                    eff_label = 'Specials'
                else:
                    eff_label = f"Season {eff_season}"

                rel_url = furl[len(base_url):] if furl.startswith(base_url) else furl
                if parsed['res']:
                    _note_res(parsed['res'])

                bucket = seasons_map.get(eff_season)
                if bucket is None:
                    bucket = {'season': eff_season, 'label': eff_label, 'episodes': []}
                    seasons_map[eff_season] = bucket
                elif eff_label and len(eff_label) > len(bucket['label']) and bucket['label'].startswith('Season '):
                    bucket['label'] = eff_label

                bucket['episodes'].append({
                    'ep': parsed['ep'],
                    'name': parsed['name'],
                    'rel_url': rel_url,
                    'res': parsed['res'],
                })

        if subdirs:
            subdirs.sort(key=lambda x: x[0].lower())
            for dname, durl in subdirs:
                sub_snum, sub_slabel = parse_season_label(dname)
                if depth >= 1 and sub_snum == 1 and season_num != 1 and not re.search(r'\b(?:season|s\d|vol|part)\b', dname, re.I):
                    sub_snum, sub_slabel = season_num, season_label
                _walk(durl, depth + 1, sub_snum, sub_slabel)

    _walk(base_url, 0, 1, 'Season 1')

    episodes_data: List[Dict] = []
    total_eps = 0
    for snum in sorted(seasons_map.keys()):
        entry = seasons_map[snum]
        # Deduplicate identical rel_urls if server listed them twice
        seen_rel = set()
        eps_clean = []
        for ep in sorted(entry['episodes'], key=lambda e: (e['ep'], e['rel_url'])):
            if ep['rel_url'] in seen_rel:
                continue
            seen_rel.add(ep['rel_url'])
            eps_clean.append(ep)
        if eps_clean:
            total_eps += len(eps_clean)
            episodes_data.append({
                'season': entry['season'],
                'label': entry['label'],
                'episodes': eps_clean,
            })

    season_count = sum(1 for s in episodes_data if s['season'] > 0) or len(episodes_data)
    return episodes_data, season_count, total_eps, best_res


def recompute_series_rollups(series_ids, batch_size: int = 500) -> int:
    """Recompute sources_text, best_resolution, total_seasons, total_episodes on TVSeries rows."""
    from movies.models import TVSeries, TVSeriesSource

    ids = list(dict.fromkeys(int(i) for i in series_ids if i))
    if not ids:
        return 0

    src_map: Dict[int, list] = defaultdict(list)
    for row in TVSeriesSource.objects.filter(series_id__in=ids).values(
        'series_id', 'source', 'resolution', 'season_count', 'episode_count'
    ):
        src_map[row['series_id']].append(row)

    to_update = []
    for series in TVSeries.objects.filter(id__in=ids).only(
        'id', 'sources_text', 'best_resolution', 'total_seasons', 'total_episodes'
    ):
        rows = src_map.get(series.id, [])
        sources_list = sorted({r['source'] for r in rows if r['source']}, key=str.lower)
        new_sources_text = ', '.join(sources_list)[:255]
        new_best_res = ''
        max_seasons = 0
        max_eps = 0
        for r in rows:
            res = r['resolution'] or ''
            if RES_PRIORITY.get(res, 0) > RES_PRIORITY.get(new_best_res, 0):
                new_best_res = res
            if (r['season_count'] or 0) > max_seasons:
                max_seasons = r['season_count'] or 0
            if (r['episode_count'] or 0) > max_eps:
                max_eps = r['episode_count'] or 0

        if (
            series.sources_text != new_sources_text
            or series.best_resolution != new_best_res
            or (max_seasons and series.total_seasons != max_seasons)
            or (max_eps and series.total_episodes != max_eps)
        ):
            series.sources_text = new_sources_text
            series.best_resolution = new_best_res
            if max_seasons:
                series.total_seasons = max_seasons
            if max_eps:
                series.total_episodes = max_eps
            to_update.append(series)

    if to_update:
        TVSeries.objects.bulk_update(
            to_update,
            ['sources_text', 'best_resolution', 'total_seasons', 'total_episodes'],
            batch_size=batch_size,
        )
    return len(to_update)


# ---------------------------------------------------------------------------
# TMDB TV Metadata Service
# ---------------------------------------------------------------------------

def _score_tmdb_tv_candidate(candidate: Dict, query_title: str, target_year: Optional[int]) -> Optional[tuple]:
    """Score a TMDB /search/tv candidate strictly by title similarity & first air year."""
    cand_titles = [candidate.get('name') or '', candidate.get('original_name') or '']
    sim = max((title_similarity(query_title, ct) for ct in cand_titles if ct), default=0.0)
    if sim < 0.62:
        return None

    year_score = 0.0
    if target_year is not None:
        fad = candidate.get('first_air_date') or ''
        if not (len(fad) >= 4 and fad[:4].isdigit()):
            return None
        cand_year = int(fad[:4])
        y_diff = abs(cand_year - target_year)
        if y_diff > 2 or (y_diff == 2 and sim < 0.88):
            return None
        year_score = 1.0 if y_diff == 0 else (0.5 if y_diff == 1 else 0.0)

    votes = candidate.get('vote_count') or 0
    return (year_score, round(sim, 2), math.log1p(max(0, votes)))


def find_tv_by_imdb_id(imdb_id: str) -> Optional[Dict]:
    """Lookup a TV show strictly from TMDB /find/{imdb_id} tv_results."""
    clean_id = normalize_imdb_id(imdb_id)
    if not clean_id:
        return None
    data = tmdb_service._get(f'/find/{clean_id}', {'external_source': 'imdb_id'})
    if data:
        tv_results = data.get('tv_results') or []
        if tv_results:
            return tv_results[0]
    return None


def search_tv_candidates(title: str, year: str = '') -> List[Dict]:
    params = {'query': title}
    if year:
        params['first_air_date_year'] = year
    data = tmdb_service._get('/search/tv', params)
    return data.get('results', []) if data else []


def search_tv_multipass(title: str, year: str = '') -> Optional[Dict]:
    """Multi-pass TMDB TV search with strict title-similarity and air-year guards."""
    if not title:
        return None

    def clean_query(t: str) -> str:
        t = re.sub(r'[°•\*\+~`!@#\$%\^&={}\[\]|\\<>\?]+', ' ', t)
        t = re.sub(r'[\._\-]+', ' ', t)
        return re.sub(r'\s+', ' ', t).strip()

    def pick_best(candidates: List[Dict], q_title: str, t_year: Optional[int]) -> Optional[Dict]:
        best = None
        best_score = None
        for c in candidates:
            sc = _score_tmdb_tv_candidate(c, q_title, t_year)
            if sc is not None and (best_score is None or sc > best_score):
                best = c
                best_score = sc
        return best

    clean_t = clean_query(title)
    year_str = str(year).strip() if year else ''
    target_year = int(year_str) if (year_str and year_str.isdigit()) else None

    if clean_t and year_str:
        res = pick_best(search_tv_candidates(clean_t, year_str), clean_t, target_year)
        if res:
            return res
    if clean_t and target_year:
        for adj_y in (target_year - 1, target_year + 1):
            res = pick_best(search_tv_candidates(clean_t, str(adj_y)), clean_t, target_year)
            if res:
                return res
    if clean_t:
        res = pick_best(search_tv_candidates(clean_t, ''), clean_t, target_year)
        if res:
            return res
    return None


def get_tv_extended_details(title: str, year: str = '', imdb_id: str = '') -> Optional[Dict]:
    """Fetch complete TMDB TV show details including credits, trailer, and external IDs."""
    if not tmdb_service.api_key:
        return None

    clean_imdb = normalize_imdb_id(imdb_id)
    match = find_tv_by_imdb_id(clean_imdb) if clean_imdb else None
    if not match and title:
        match = search_tv_multipass(title, year)
    if not match or not match.get('id'):
        return None

    tmdb_id = match['id']
    details = tmdb_service._get(
        f'/tv/{tmdb_id}',
        {'append_to_response': 'credits,videos,external_ids'},
    )
    if not details:
        return None

    ext_ids = details.get('external_ids') or {}
    credits = details.get('credits') or {}
    videos = (details.get('videos') or {}).get('results') or []

    trailer_key = ''
    trailer_url = None
    youtube_vids = [v for v in videos if v.get('site') == 'YouTube' and v.get('key')]
    youtube_vids.sort(
        key=lambda v: (
            0 if v.get('type') == 'Trailer' else (1 if v.get('type') == 'Teaser' else 2),
            0 if v.get('official') else 1,
        )
    )
    if youtube_vids:
        trailer_key = youtube_vids[0]['key']
        trailer_url = f"https://www.youtube.com/watch?v={trailer_key}"

    cast = []
    for member in (credits.get('cast') or [])[:12]:
        profile = member.get('profile_path')
        cast.append({
            'name': member.get('name', ''),
            'character': member.get('character', ''),
            'profile_path': tmdb_service.profile_url(profile) if profile else None,
        })

    creators = []
    for cr in (details.get('created_by') or [])[:5]:
        profile = cr.get('profile_path')
        creators.append({
            'name': cr.get('name', ''),
            'profile_path': tmdb_service.profile_url(profile) if profile else None,
        })

    networks = [n['name'] for n in (details.get('networks') or []) if n.get('name')][:4]
    runtimes = [rt for rt in (details.get('episode_run_time') or []) if isinstance(rt, int) and rt > 0]
    ep_runtime = runtimes[0] if runtimes else None

    orig_lang = details.get('original_language') or ''
    lang_name = TMDB_LANG_MAP.get(orig_lang.lower(), '') if orig_lang else ''

    fad = details.get('first_air_date') or ''
    lad = details.get('last_air_date') or ''
    start_year = int(fad[:4]) if len(fad) >= 4 and fad[:4].isdigit() else None
    status = details.get('status') or ''
    end_year = (
        int(lad[:4])
        if (status in ('Ended', 'Canceled') and len(lad) >= 4 and lad[:4].isdigit())
        else None
    )

    return {
        'tmdb_id': tmdb_id,
        'title': details.get('name') or match.get('name') or title,
        'poster_url': tmdb_service.poster_url(details.get('poster_path')),
        'backdrop_url': tmdb_service.backdrop_url(details.get('backdrop_path')),
        'overview': details.get('overview') or '',
        'tagline': details.get('tagline') or '',
        'genres': [g['name'] for g in (details.get('genres') or []) if g.get('name')],
        'language': lang_name,
        'networks': networks,
        'creators': creators,
        'cast': cast,
        'trailer_key': trailer_key,
        'trailer_url': trailer_url,
        'imdb_id': normalize_imdb_id(ext_ids.get('imdb_id') or '') or clean_imdb or '',
        'total_seasons': details.get('number_of_seasons') or 0,
        'total_episodes': details.get('number_of_episodes') or 0,
        'episode_runtime': ep_runtime,
        'series_status': status,
        'popularity': details.get('popularity'),
        'vote_count': details.get('vote_count'),
        'vote_average': details.get('vote_average'),
        'start_year': start_year,
        'end_year': end_year,
    }


def enrich_tv_series_metadata(series, force_imdb_id: bool = False) -> Tuple[bool, str]:
    """
    Fetch and apply TMDB TV details onto a TVSeries instance while preserving
    authentic IMDb ratings/votes from IMDb datasets.
    """
    query_title = series.clean_title or series.title
    year_arg = str(series.start_year) if series.start_year else ''
    imdb_arg = series.imdb_id if (series.imdb_id and (force_imdb_id or series.imdb_id.startswith('tt'))) else ''

    ext = get_tv_extended_details(query_title, year=year_arg, imdb_id=imdb_arg)
    if not ext:
        series.metadata_status = 'not_found'
        series.save(update_fields=['metadata_status', 'last_updated'])
        return False, 'No matching TMDB TV series found.'

    update_fields = ['metadata_status', 'last_updated']
    series.metadata_status = 'ok'

    if ext.get('tmdb_id'):
        series.tmdb_id = ext['tmdb_id']
        update_fields.append('tmdb_id')
    if ext.get('title') and (not series.clean_title or force_imdb_id or not series.imdb_id):
        series.clean_title = ext['title'][:512]
        update_fields.append('clean_title')
    if ext.get('poster_url'):
        series.poster_url = ext['poster_url']
        update_fields.append('poster_url')
    if ext.get('backdrop_url'):
        series.backdrop_url = ext['backdrop_url']
        update_fields.append('backdrop_url')
    if ext.get('overview'):
        series.overview = ext['overview']
        update_fields.append('overview')
    if ext.get('tagline'):
        series.tagline = ext['tagline'][:512]
        update_fields.append('tagline')
    if ext.get('genres'):
        series.genres = ', '.join(ext['genres'])[:255]
        update_fields.append('genres')
    if ext.get('language') and not series.language:
        series.language = ext['language'][:40]
        update_fields.append('language')
    if ext.get('networks'):
        series.networks = ext['networks']
        update_fields.append('networks')
    if ext.get('creators'):
        series.creators = ext['creators']
        update_fields.append('creators')
    if ext.get('cast'):
        series.cast = ext['cast']
        update_fields.append('cast')
    if ext.get('trailer_key'):
        series.trailer_key = ext['trailer_key']
        series.trailer_url = ext.get('trailer_url')
        update_fields.extend(['trailer_key', 'trailer_url'])
    if ext.get('imdb_id') and (not series.imdb_id or force_imdb_id):
        series.imdb_id = ext['imdb_id']
        update_fields.append('imdb_id')
    if ext.get('episode_runtime') and not series.episode_runtime:
        series.episode_runtime = ext['episode_runtime']
        update_fields.append('episode_runtime')
    if ext.get('series_status'):
        series.series_status = ext['series_status'][:40]
        update_fields.append('series_status')
    if ext.get('total_seasons') and not series.total_seasons:
        series.total_seasons = ext['total_seasons']
        update_fields.append('total_seasons')
    if ext.get('total_episodes') and not series.total_episodes:
        series.total_episodes = ext['total_episodes']
        update_fields.append('total_episodes')
    if ext.get('popularity') is not None:
        series.popularity = ext['popularity']
        update_fields.append('popularity')
    if ext.get('vote_count') is not None:
        series.vote_count = ext['vote_count']
        update_fields.append('vote_count')
    if ext.get('vote_average') is not None:
        series.vote_average = ext['vote_average']
        update_fields.append('vote_average')
    if ext.get('start_year') and not series.start_year:
        series.start_year = ext['start_year']
        update_fields.append('start_year')
    if ext.get('end_year') and not series.end_year:
        series.end_year = ext['end_year']
        update_fields.append('end_year')

    if series.start_year and series.end_year and series.end_year != series.start_year:
        series.year_str = f"{series.start_year}–{series.end_year}"
        update_fields.append('year_str')
    elif series.start_year and not series.year_str:
        series.year_str = str(series.start_year)
        update_fields.append('year_str')

    series.save(update_fields=list(dict.fromkeys(update_fields)))
    return True, f"Updated {series.display_title} (TMDB {series.tmdb_id})"
