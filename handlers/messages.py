import os
import re
import json
import asyncio
import logging
from typing import List, Optional

from aiogram import Router, F, Bot
from aiogram.types import Message, FSInputFile, InputMediaPhoto

from downloaders.factory import DownloaderFactory, download_media
from utils.cleanup import temp_files_cleanup
from config import DOWNLOAD_DIR
import database
from utils.url_resolver import resolve_url
from utils.format import format_caption

logger = logging.getLogger(__name__)
router = Router()

URL_REGEX = re.compile(
    r'https?://(?:www\.|vm\.|vt\.|m\.|mobile\.|music\.|dd\.|kk\.)?'
    r'(?:tiktok\.com|tt\.site|vxtiktok\.com|tnktok\.com|youtube\.com|youtu\.be|'
    r'instagram\.com|ddinstagram\.com|vxinstagram\.com|kkinstagram\.com|ig\.me)/[^\s,]+',
    re.IGNORECASE,
)

_cached_bot_username: Optional[str] = None


async def _get_bot_username(bot: Bot) -> Optional[str]:
    global _cached_bot_username
    if _cached_bot_username is None:
        me = await bot.get_me()
        _cached_bot_username = me.username.lower() if me.username else ''
    return _cached_bot_username or None


def extract_urls(message: Message, text: str) -> List[str]:
    candidates: List[str] = [
        match.group(0).rstrip('.,;!?)"]\'')
        for match in URL_REGEX.finditer(text)
    ]
    entities = message.entities if message.text else message.caption_entities
    if entities:
        for ent in entities:
            if ent.type == 'text_link' and ent.url and URL_REGEX.match(ent.url):
                candidates.append(ent.url.rstrip('.,;!?)"]\''))
    return list(dict.fromkeys(candidates))


def chunk_list(lst: list, n: int):
    for i in range(0, len(lst), n):
        yield lst[i:i + n]


def _thread_kwargs(target_chat_id: int, message: Message) -> dict:
    if target_chat_id == message.chat.id and getattr(message, 'message_thread_id', None):
        return {'message_thread_id': message.message_thread_id}
    return {}


@router.message(F.text | F.caption)
async def handle_message(message: Message, bot: Bot):
    if not message.from_user:
        return

    text = (message.text or message.caption or '').strip()
    if not text:
        return

    is_private = message.chat.type == 'private'
    reply_user = message.reply_to_message.from_user if message.reply_to_message else None
    is_reply_to_bot = bool(reply_user and reply_user.id == bot.id)
    is_via_bot = bool(message.via_bot and message.via_bot.id == bot.id)

    is_mentioned = False
    if not (is_private or is_reply_to_bot or is_via_bot):
        bot_username = await _get_bot_username(bot)
        is_mentioned = bool(bot_username and f"@{bot_username}" in text.lower())

    if not (is_private or is_reply_to_bot or is_mentioned or is_via_bot):
        return

    user_id = message.from_user.id
    urls = extract_urls(message, text)
    if not urls:
        if is_private:
            await message.answer('Пожалуйста, отправьте одну или несколько ссылок на TikTok, YouTube или Instagram.')
        return

    logger.info(f"--- [USER: {user_id}] Запрос в чате {message.chat.id} ({message.chat.type}), ссылок: {len(urls)} ---")

    try:
        await message.delete()
    except Exception:
        pass

    for url in urls:
        logger.info(f"[USER: {user_id}] Найдена ссылка: {url}")
        status_msg = await message.answer('Начинаю скачивание...')
        try:
            await process_url(message, bot, user_id, url, status_msg)
        except Exception:
            logger.exception(f"[USER: {user_id}] Ошибка обработки ссылки: {url}")
            try:
                await status_msg.edit_text(f'Не удалось обработать ссылку: {url}', parse_mode=None)
            except Exception:
                pass


async def process_url(message: Message, bot: Bot, user_id: int, url: str, status_msg: Message):
    resolved_url = await resolve_url(url)

    existing = await database.get_video_by_url(resolved_url)
    if existing and existing.get('file_id'):
        logger.info(f"[USER: {user_id}] Файл найден в БД. Выгружаем кэш...")
        await send_from_cache(message, bot, resolved_url, existing, status_msg)
        return

    downloader = DownloaderFactory.get(resolved_url, DOWNLOAD_DIR)
    if not downloader:
        logger.error(f"[USER: {user_id}] Загрузчик не найден для {url}")
        return await status_msg.edit_text("Этот сервис не поддерживается.")

    async def progress_cb(percent_or_text, speed=None, eta=None):
        try:
            if isinstance(percent_or_text, str):
                await status_msg.edit_text(percent_or_text)
            else:
                bar_len = 10
                filled = int(round(bar_len * percent_or_text / 100))
                bar = '█' * filled + '░' * (bar_len - filled)
                await status_msg.edit_text(
                    f"Загрузка...\n\n<code>[{bar}] {percent_or_text:.1f}%</code>\nСкорость: <code>{speed}</code> | Осталось: <code>{eta}</code>"
                )
        except Exception:
            pass

    logger.info(f"[USER: {user_id}] Старт скачивания через {type(downloader).__name__}...")
    result = await download_media(downloader, resolved_url, progress_callback=progress_cb)

    if not result.get('success'):
        error_text = result.get('error', 'неизвестная ошибка')
        logger.error(f"[USER: {user_id}] ОШИБКА ЗАГРУЗКИ: {error_text}")
        return await status_msg.edit_text(f"Не удалось скачать файл: {error_text}", parse_mode=None)

    media_type = result.get('media_type', 'video')
    uploader_name = result.get('uploader', 'Unknown')

    safe_caption = format_caption(
        uploader_name,
        result.get('title', ''),
        result.get('description', ''),
        result.get('tags', []),
    )

    logger.info(f"[USER: {user_id}] Скачивание завершено. Тип: {media_type}")

    cleanup_paths = [result.get('file_path')] if media_type == 'video' else list(result.get('image_paths', []))
    if result.get('audio_path'):
        cleanup_paths.append(result.get('audio_path'))
    if result.get('thumbnail_path'):
        cleanup_paths.append(result.get('thumbnail_path'))

    async with temp_files_cleanup(cleanup_paths):
        if media_type == 'video':
            file_path = result['file_path']
            file_size_mb = os.path.getsize(file_path) / (1024 * 1024)
            logger.info(f"[USER: {user_id}] Отправляю видеофайл ({file_size_mb:.1f} МБ)...")

            if file_size_mb > 50:
                return await status_msg.edit_text(
                    f"Видео слишком большое ({file_size_mb:.1f} МБ). Лимит Telegram для ботов — 50 МБ."
                )

            try:
                await status_msg.edit_text('Отправляю видео...')
            except Exception:
                pass

            sent = None
            for attempt in range(1, 4):
                try:
                    thumb_file = (
                        FSInputFile(result['thumbnail_path'])
                        if result.get('thumbnail_path') and os.path.exists(result['thumbnail_path'])
                        else None
                    )
                    sent = await message.answer_video(
                        video=FSInputFile(file_path),
                        caption=safe_caption,
                        thumbnail=thumb_file,
                        width=result.get('width'),
                        height=result.get('height'),
                        duration=result.get('duration'),
                        supports_streaming=True,
                        request_timeout=120,
                    )
                    break
                except Exception as e:
                    logger.warning(f"[USER: {user_id}] Попытка отправки видео {attempt}/3 не удалась: {e}")
                    if attempt == 3:
                        raise e
                    await asyncio.sleep(1.5)

            video_file_id = sent.video.file_id

            forward_chats = await database.get_user_forward_chats(user_id)
            if forward_chats:
                for f_chat in forward_chats:
                    if f_chat == message.chat.id:
                        continue
                    try:
                        await bot.send_video(f_chat, video=video_file_id, caption=safe_caption)
                    except Exception as e:
                        logger.error(f"[USER: {user_id}] Ошибка пересылки видео в {f_chat}: {e}")
                        await message.answer(f"Не удалось переслать видео в чат {f_chat}.")

            await database.add_video(
                url=resolved_url,
                user_id=user_id,
                username=message.from_user.username,
                file_path=file_path,
                file_id=video_file_id,
                title=safe_caption,
                media_type='video',
            )
            logger.info(f"[USER: {user_id}] Видео успешно отправлено и занесено в БД.")

        elif media_type == 'images':
            logger.info(f"[USER: {user_id}] Отправляю фото-карусель (картинок: {len(result['image_paths'])})...")
            try:
                await status_msg.edit_text('Отправляю слайдшоу...')
            except Exception:
                pass
            saved_file_ids = []
            audio_file_id = None
            thread_kw = _thread_kwargs(message.chat.id, message)

            for chunk_idx, chunk in enumerate(chunk_list(result['image_paths'], 10)):
                if len(chunk) == 1:
                    caption = safe_caption if chunk_idx == 0 else None
                    try:
                        msg = await bot.send_photo(
                            message.chat.id,
                            photo=FSInputFile(chunk[0]),
                            caption=caption,
                            **thread_kw,
                        )
                        if msg.photo:
                            saved_file_ids.append(msg.photo[-1].file_id)
                    except Exception as e:
                        logger.error(f"[USER: {user_id}] Ошибка отправки одиночного фото: {e}")
                    continue

                media_group = []
                for idx, img_path in enumerate(chunk):
                    caption = safe_caption if (chunk_idx == 0 and idx == 0) else None
                    media_group.append(InputMediaPhoto(type='photo', media=FSInputFile(img_path), caption=caption))

                current_group = list(media_group)
                while current_group:
                    try:
                        msgs = await bot.send_media_group(message.chat.id, media=current_group, **thread_kw)
                        saved_file_ids.extend([m.photo[-1].file_id for m in msgs if m.photo])
                        break
                    except Exception as e:
                        err_str = str(e)
                        match = re.search(r'failed to send message #(\d+)', err_str)
                        if match and "IMAGE_PROCESS_FAILED" in err_str:
                            bad_idx = int(match.group(1)) - 1
                            if 0 <= bad_idx < len(current_group):
                                logger.warning(f"Удаляю битое фото (индекс {bad_idx})")
                                current_group.pop(bad_idx)
                                if len(current_group) == 1:
                                    item = current_group[0]
                                    msg = await bot.send_photo(
                                        message.chat.id,
                                        photo=item.media,
                                        caption=item.caption,
                                        **thread_kw,
                                    )
                                    saved_file_ids.append(msg.photo[-1].file_id)
                                    break
                                continue
                        break

            if result.get('audio_path') and os.path.exists(result['audio_path']):
                try:
                    logger.info(f"[USER: {user_id}] Отправляю аудиодорожку...")
                    audio_msg = await message.answer_audio(
                        audio=FSInputFile(result['audio_path']),
                        caption="Оригинальный звук",
                        title="Оригинальный звук",
                        performer=uploader_name,
                    )
                    audio_file_id = audio_msg.audio.file_id
                except Exception as e:
                    logger.error(f"[USER: {user_id}] Ошибка отправки аудио: {e}")

            forward_chats = await database.get_user_forward_chats(user_id)
            if forward_chats and (saved_file_ids or audio_file_id):
                for f_chat in forward_chats:
                    if f_chat == message.chat.id:
                        continue
                    try:
                        if saved_file_ids:
                            for chunk_idx, chunk in enumerate(chunk_list(saved_file_ids, 10)):
                                mg = []
                                for idx, fid in enumerate(chunk):
                                    cap = safe_caption if (chunk_idx == 0 and idx == 0) else None
                                    mg.append(InputMediaPhoto(type='photo', media=fid, caption=cap))

                                if len(mg) == 1:
                                    await bot.send_photo(f_chat, photo=mg[0].media, caption=mg[0].caption)
                                else:
                                    await bot.send_media_group(f_chat, media=mg)
                        if audio_file_id:
                            await bot.send_audio(
                                f_chat,
                                audio=audio_file_id,
                                caption="Оригинальный звук",
                                title="Оригинальный звук",
                                performer=uploader_name,
                            )
                    except Exception as e:
                        logger.error(f"[USER: {user_id}] Ошибка пересылки слайдшоу в {f_chat}: {e}")
                        await message.answer(
                            f"Не удалось переслать контент в чат {f_chat}. Убедитесь, что бот имеет права на отправку сообщений."
                        )

            if saved_file_ids or audio_file_id:
                cache_data = {"photos": saved_file_ids, "audio": audio_file_id}
                await database.add_video(
                    url=resolved_url,
                    user_id=user_id,
                    username=message.from_user.username,
                    file_path=result['image_paths'][0] if result.get('image_paths') else None,
                    file_id=json.dumps(cache_data),
                    title=safe_caption,
                    media_type='images',
                )
                logger.info(f"[USER: {user_id}] Слайдшоу и аудио успешно сохранены в БД.")

    try:
        await status_msg.delete()
    except Exception:
        pass


async def send_from_cache(message: Message, bot: Bot, url: str, media_data: dict, status_msg: Message):
    user_id = message.from_user.id
    safe_caption = media_data.get('title', 'Медиа')
    file_id = media_data.get('file_id')

    forward_chats = await database.get_user_forward_chats(user_id)
    target_chats = [message.chat.id] + [c for c in forward_chats if c != message.chat.id]

    try:
        if media_data.get('media_type') == 'images' and file_id:
            logger.info(f"[USER: {user_id}] Выгрузка слайдшоу по File ID...")

            try:
                parsed_data = json.loads(file_id)
                if isinstance(parsed_data, dict):
                    photo_ids = parsed_data.get("photos", [])
                    audio_id = parsed_data.get("audio")
                elif isinstance(parsed_data, list):
                    photo_ids = parsed_data
                    audio_id = None
                else:
                    photo_ids = [file_id]
                    audio_id = None
            except json.JSONDecodeError:
                photo_ids = [file_id]
                audio_id = None

            for chat_id in target_chats:
                thread_kw = _thread_kwargs(chat_id, message)
                try:
                    if photo_ids:
                        for chunk_idx, chunk in enumerate(chunk_list(photo_ids, 10)):
                            media_group = [
                                InputMediaPhoto(
                                    type='photo',
                                    media=fid,
                                    caption=safe_caption if (chunk_idx == 0 and idx == 0) else None,
                                )
                                for idx, fid in enumerate(chunk)
                            ]
                            if len(media_group) == 1:
                                await bot.send_photo(
                                    chat_id,
                                    photo=media_group[0].media,
                                    caption=media_group[0].caption,
                                    **thread_kw,
                                )
                            else:
                                await bot.send_media_group(chat_id, media=media_group, **thread_kw)

                    if audio_id:
                        await bot.send_audio(chat_id, audio=audio_id, caption="Оригинальный звук", **thread_kw)
                except Exception as e:
                    if chat_id != message.chat.id:
                        await message.answer(f"Ошибка пересылки контента в чат {chat_id}.")
                    else:
                        raise e

            logger.info(f"[USER: {user_id}] Слайдшоу из кэша отправлено всем получателям.")
            try:
                await status_msg.delete()
            except Exception:
                pass

        elif file_id:
            logger.info(f"[USER: {user_id}] Выгрузка видео по File ID: {file_id}")
            for chat_id in target_chats:
                thread_kw = _thread_kwargs(chat_id, message)
                try:
                    await bot.send_video(chat_id, video=file_id, caption=safe_caption, **thread_kw)
                except Exception as e:
                    if chat_id != message.chat.id:
                        await message.answer(f"Ошибка пересылки контента в чат {chat_id}.")
                    else:
                        raise e

            await database.update_video_file_id(url, file_id)
            logger.info(f"[USER: {user_id}] Видео из кэша отправлено всем получателям.")
            try:
                await status_msg.delete()
            except Exception:
                pass
        else:
            logger.warning(f"[USER: {user_id}] Запись в кэше есть, но File ID отсутствует!")
            return await status_msg.edit_text('Файл не найден. Пожалуйста, отправьте ссылку еще раз.')

    except Exception as e:
        logger.error(f"[USER: {user_id}] Ошибка отправки из кэша: {e}")
        await status_msg.edit_text('Произошла ошибка при выгрузке из кэша. Пожалуйста, отправьте ссылку еще раз.')
