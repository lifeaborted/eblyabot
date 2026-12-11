import re
import html
from typing import Optional

TELEGRAM_CAPTION_LIMIT = 1024


def format_caption(uploader: str, title: str, description: str, tags: list = None) -> str:
    raw_text = description if description else title

    # 1. Собираем теги
    text_hashtags = re.findall(r'#\w+', raw_text)
    explicit_tags = [f"#{t}" for t in (tags or [])]

    all_tags = text_hashtags + explicit_tags
    seen = set()
    unique_tags = [x for x in all_tags if not (x in seen or seen.add(x))]

    # 2. Очищаем описание от хэштегов
    clean_desc = re.sub(r'#\w+', '', raw_text).strip()

    # 3. Экранируем спецсимволы для HTML
    safe_uploader = html.escape(uploader) if uploader and uploader != "Unknown" else "Неизвестный автор"
    safe_desc = html.escape(clean_desc)
    safe_tags = html.escape(" ".join(unique_tags))

    # Собираем базовые блоки подписи
    header_parts = [f"<b>{safe_uploader}</b>"]
    if safe_tags:
        header_parts.append(safe_tags)

    header_text = "\n".join(header_parts)

    # 4. Жесткий расчет лимита для описания
    # Максимум Телеграма = 1024. Оставим небольшой запас (1000 символов),
    # чтобы HTML-теги оформления точно не переполнили лимит.
    max_total_len = 1000
    allowed_desc_len = max_total_len - len(header_text) - 2  # 2 символа на переносы строк (\n\n)

    if safe_desc and allowed_desc_len > 3:
        if len(safe_desc) > allowed_desc_len:
            # Обрезаем описание ровно по остатку места и добавляем троеточие
            safe_desc = safe_desc[:allowed_desc_len - 3] + "..."
        return f"{header_text}\n\n{safe_desc}"

    if len(header_text) > max_total_len:
        plain_header = strip_html_tags(header_text)
        return html.escape(plain_header[:max_total_len - 3] + "...")

    return header_text


def strip_html_tags(text: Optional[str]) -> str:
    if not text:
        return "Медиа"
    unescaped = html.unescape(re.sub(r'<[^>]+>', '', text))
    cleaned = re.sub(r'\s+', ' ', unescaped).strip()
    return cleaned or "Медиа"


def _rendered_length(html_text: str) -> int:
    return len(html.unescape(re.sub(r'<[^>]+>', '', html_text)))


def build_inline_slideshow_caption(title: Optional[str], url: str, max_len: int = TELEGRAM_CAPTION_LIMIT) -> str:
    """Безопасно собирает HTML-подпись для обложки слайдшоу в inline-режиме (строго <= 1024 символов)."""
    safe_url = html.escape(url or '', quote=False)
    suffix = f"\n\nСмотреть полностью: {safe_url}" if safe_url else ""
    suffix_rendered = len(html.unescape(suffix))

    if suffix_rendered >= max_len:
        return html.escape((url or '')[:max_len], quote=False)

    body = (title or '').strip()
    if not body:
        return suffix.lstrip('\n')

    candidate = f"{body}{suffix}"
    if _rendered_length(candidate) <= max_len:
        return candidate

    # Если исходная HTML-подпись с URL не помещается — аккуратно обрезаем plain-текст без поломки HTML-тегов
    allowed_body = max_len - suffix_rendered
    plain_body = html.unescape(re.sub(r'<[^>]+>', '', body)).strip()
    if allowed_body <= 3:
        return suffix.lstrip('\n')
    trimmed = plain_body[:allowed_body - 3].rstrip() + "..."
    return f"{html.escape(trimmed, quote=False)}{suffix}"
