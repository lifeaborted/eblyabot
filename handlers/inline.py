import json
import logging
from typing import List, Optional

from aiogram import Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    ChosenInlineResult,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultCachedPhoto,
    InlineQueryResultCachedVideo,
    InlineQueryResultsButton,
    InputTextMessageContent,
)

import database
from utils.format import build_inline_slideshow_caption, strip_html_tags
from utils.url_resolver import normalize_url_sync, resolve_url

logger = logging.getLogger(__name__)
router = Router()

PAGE_SIZE = 25
SUPPORTED_DOMAINS = (
    'tiktok.com',
    'tt.site',
    'vxtiktok.com',
    'tnktok.com',
    'youtube.com',
    'youtu.be',
    'instagram.com',
    'ddinstagram.com',
    'vxinstagram.com',
    'kkinstagram.com',
    'ig.me',
)


def _is_supported_url(query: str) -> bool:
    low = query.lower()
    return any(d in low for d in SUPPORTED_DOMAINS)


def _extract_cover_photo_id(raw_file_id: str) -> Optional[str]:
    try:
        parsed = json.loads(raw_file_id)
        if isinstance(parsed, dict) and parsed.get("photos"):
            return parsed["photos"][0]
        if isinstance(parsed, list) and parsed:
            return parsed[0]
    except (json.JSONDecodeError, TypeError):
        pass
    return None


def _build_inline_item(video: dict, result_id: str):
    file_id = video.get('file_id')
    if not file_id:
        return None

    raw_title = video.get('title') or ''
    clean_title = strip_html_tags(raw_title)

    if video.get('media_type') == 'images':
        photo_file_id = _extract_cover_photo_id(file_id)
        if not photo_file_id:
            return None
        short_title = clean_title[:50] if clean_title != "Медиа" else "Слайдшоу"
        caption = build_inline_slideshow_caption(raw_title, video.get('url') or '')
        return InlineQueryResultCachedPhoto(
            id=result_id,
            photo_file_id=photo_file_id,
            title=f"Слайдшоу: {short_title}",
            description="Отправится обложка и ссылка",
            caption=caption,
        )

    video_title = clean_title[:64] if clean_title != "Медиа" else "Видеофайл"
    return InlineQueryResultCachedVideo(
        id=result_id,
        video_file_id=file_id,
        title=video_title,
    )


@router.inline_query()
async def inline_query_handler(inline_query: InlineQuery):
    query = inline_query.query.strip()
    try:
        offset = max(0, int(inline_query.offset)) if inline_query.offset else 0
    except ValueError:
        offset = 0

    results: List = []
    next_offset = ""
    button_config = None

    if not query:
        videos = await database.get_videos_page(limit=PAGE_SIZE, offset=offset)
        for video in videos:
            item = _build_inline_item(video, f"vid_{video['video_id']}")
            if item:
                results.append(item)
        if len(videos) == PAGE_SIZE:
            next_offset = str(offset + PAGE_SIZE)

    elif _is_supported_url(query):
        normalized = normalize_url_sync(query)
        existing_video = await database.get_video_by_url(normalized)
        if not existing_video and normalized != query:
            existing_video = await database.get_video_by_url(query)
        if not existing_video:
            resolved = await resolve_url(query, timeout=3)
            if resolved and resolved not in (normalized, query):
                existing_video = await database.get_video_by_url(resolved)
                normalized = resolved

        if existing_video and existing_video.get('file_id'):
            item = _build_inline_item(existing_video, f"vid_{existing_video['video_id']}")
            if item:
                results.append(item)

        if not results:
            # В ЛС с ботом и в личках с другими пользователями бот не перехватит текст в чате
            if inline_query.chat_type in ('sender', 'private'):
                button_config = InlineQueryResultsButton(
                    text="Скачать новое видео в ЛС",
                    start_parameter="new_download",
                )
            else:
                results.append(InlineQueryResultArticle(
                    id="download_in_chat",
                    title="Скачать в этот чат",
                    description="Нажмите для начала загрузки (бот должен быть в чате)",
                    input_message_content=InputTextMessageContent(
                        message_text=normalized or query,
                        parse_mode=None,
                    ),
                ))
    else:
        # Поиск по общей коллекции (по заголовку/автору/URL) с пагинацией
        videos = await database.get_videos_page(limit=PAGE_SIZE, offset=offset, search=query)
        for video in videos:
            item = _build_inline_item(video, f"vid_{video['video_id']}")
            if item:
                results.append(item)
        if len(videos) == PAGE_SIZE:
            next_offset = str(offset + PAGE_SIZE)

    try:
        await inline_query.answer(
            results,
            cache_time=0,
            is_personal=True,
            next_offset=next_offset,
            button=button_config,
        )
    except TelegramBadRequest as e:
        logger.warning(f"Ошибка answerInlineQuery ({e}). Пробую безопасный ответ без проблемных элементов.")
        # Защита от устаревшего/битого file_id или кривой разметки: пробуем поочередно убрать медиа с подписями
        if results and not query:
            safe_fallback = [r for r in results if isinstance(r, InlineQueryResultCachedVideo)]
            try:
                await inline_query.answer(
                    safe_fallback,
                    cache_time=0,
                    is_personal=True,
                    next_offset=next_offset,
                    button=button_config,
                )
                return
            except TelegramBadRequest as e2:
                logger.error(f"Повторный answerInlineQuery не удался: {e2}")
        try:
            await inline_query.answer(
                [],
                cache_time=0,
                is_personal=True,
                button=InlineQueryResultsButton(
                    text="Открыть бота для загрузки",
                    start_parameter="new_download",
                ),
            )
        except Exception:
            pass


@router.chosen_inline_result()
async def chosen_inline_result_handler(chosen_result: ChosenInlineResult):
    result_id = chosen_result.result_id or ''
    if result_id.startswith('vid_'):
        try:
            video_id = int(result_id.split('_', 1)[1])
            await database.touch_video(video_id)
            return
        except (ValueError, IndexError):
            pass

    query = (chosen_result.query or '').strip()
    if query and _is_supported_url(query):
        normalized = normalize_url_sync(query)
        video = await database.get_video_by_url(normalized) or await database.get_video_by_url(query)
        if video and video.get('file_id'):
            await database.update_video_file_id(video['url'], video['file_id'])
