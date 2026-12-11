import re
import logging
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import aiohttp

logger = logging.getLogger(__name__)

SHORT_URL_MARKERS = (
    'vm.tiktok.com',
    'vt.tiktok.com',
    'tt.site',
    'instagram.com/share',
    'ig.me',
)


def normalize_url_sync(url: str) -> str:
    """Нормализует URL без сетевых запросов (зеркала, query-параметры, YouTube v=)."""
    if not url:
        return ''

    cleaned = url.strip()
    # Приводим альтернативные/прокси-домены к каноническим
    cleaned = re.sub(
        r'https?://(?:www\.)?(?:tt\.site|vxtiktok\.com|tnktok\.com)/',
        'https://www.tiktok.com/',
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r'https?://(?:www\.)?(?:ddinstagram\.com|vxinstagram\.com|kkinstagram\.com)/',
        'https://www.instagram.com/',
        cleaned,
        flags=re.IGNORECASE,
    )

    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return cleaned

    host = parts.netloc.lower()
    path = parts.path

    if 'youtube.com' in host and path.lower() == '/watch':
        qs = parse_qs(parts.query)
        video_ids = qs.get('v')
        if video_ids and video_ids[0]:
            new_query = urlencode({'v': video_ids[0]})
            return urlunsplit((parts.scheme, parts.netloc, path, new_query, ''))

    return urlunsplit((parts.scheme, parts.netloc, path, '', ''))


async def resolve_url(url: str, timeout: int = 10) -> str:
    """Асинхронно разворачивает мобильные ссылки перед отдачей в парсеры."""
    if not url:
        return ''

    url = url.strip()
    url_lower = url.lower()
    needs_resolve = any(marker in url_lower for marker in SHORT_URL_MARKERS)

    if needs_resolve:
        try:
            headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
            client_timeout = aiohttp.ClientTimeout(total=timeout)
            async with aiohttp.ClientSession(headers=headers, timeout=client_timeout) as session:
                async with session.get(url, allow_redirects=True) as resp:
                    url = str(resp.url)
        except Exception as e:
            logger.warning(f"Не удалось развернуть ссылку {url}: {e}")

    return normalize_url_sync(url)
