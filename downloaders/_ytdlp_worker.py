import json
import os
import re
import sys
import time
import logging
from typing import Dict, Any

import yt_dlp

from downloaders.base import (
    MAX_FILE_SIZE,
    download_file_limited,
    fix_image_file,
    generate_thumbnail_file,
)

PROGRESS_PREFIX = "__PROGRESS__:"
RESULT_PREFIX = "__RESULT__:"

DEFAULT_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0.0.0 Safari/537.36'
}


class _StderrYtdlpLogger:
    def debug(self, msg: str):
        if msg.startswith('[debug] '):
            return
        print(f"INFO:{msg}", file=sys.stderr, flush=True)

    def info(self, msg: str):
        print(f"INFO:{msg}", file=sys.stderr, flush=True)

    def warning(self, msg: str):
        print(f"WARNING:{msg}", file=sys.stderr, flush=True)

    def error(self, msg: str):
        print(f"ERROR:{msg}", file=sys.stderr, flush=True)


def _emit(prefix: str, payload: Dict[str, Any]):
    print(prefix + json.dumps(payload, ensure_ascii=False), file=sys.stdout, flush=True)


def _best_thumbnail_url(info: dict):
    thumb = info.get('thumbnail')
    if thumb:
        return thumb
    thumbs = info.get('thumbnails') or []
    for item in reversed(thumbs):
        if isinstance(item, dict) and item.get('url'):
            return item['url']
    return None


def run_download(payload: Dict[str, Any]) -> Dict[str, Any]:
    url = payload['url']
    opts = dict(payload['opts'])
    download_dir = payload['download_dir']
    run_id = payload['run_id']
    proxy_url = payload.get('proxy_url')
    proxies = {'http': proxy_url, 'https': proxy_url} if proxy_url else None
    send_progress = bool(payload.get('send_progress', False))

    opts['logger'] = _StderrYtdlpLogger()
    last_update_time = [0.0]
    downloaded_by_file: Dict[str, int] = {}

    def ytdl_hook(d):
        if d.get('status') == 'downloading':
            fname = d.get('filename') or '_default'
            cur_bytes = int(d.get('downloaded_bytes') or 0)
            downloaded_by_file[fname] = cur_bytes
            if cur_bytes > MAX_FILE_SIZE or sum(downloaded_by_file.values()) > MAX_FILE_SIZE:
                raise ValueError('Файл превышает лимит 50 МБ')

            if send_progress:
                now = time.time()
                if now - last_update_time[0] < 3.0:
                    return
                last_update_time[0] = now

                total = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
                percent = (cur_bytes / total * 100) if total > 0 else 0.0
                speed = re.sub(r'\x1b\[[0-9;]*m', '', str(d.get('_speed_str', 'N/A'))).strip()
                eta = re.sub(r'\x1b\[[0-9;]*m', '', str(d.get('_eta_str', 'N/A'))).strip()
                _emit(PROGRESS_PREFIX, {'percent': percent, 'speed': speed, 'eta': eta})

    opts['progress_hooks'] = [ytdl_hook]

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if not info:
                return {'success': False, 'error': 'Не удалось получить метаданные по ссылке.'}

            title = info.get('title') or ''
            description = info.get('description') or ''
            uploader = info.get('uploader') or info.get('creator') or info.get('channel') or 'Unknown'
            tags = info.get('tags') or []

            image_paths = []
            video_paths = []
            audio_path = None

            # 1. Физические скачанные файлы в requested_downloads
            if 'requested_downloads' in info:
                for req in info['requested_downloads']:
                    fp = req.get('filepath')
                    if fp and os.path.exists(fp):
                        ext = os.path.splitext(fp)[1].lower()
                        if ext in ['.jpg', '.jpeg', '.png', '.webp']:
                            image_paths.append(fp)
                        elif ext in ['.mp3', '.m4a', '.wav', '.aac', '.ogg']:
                            audio_path = fp
                        elif ext in ['.mp4', '.mkv', '.webm', '.mov']:
                            video_paths.append(fp)

            # 2. Вложенные элементы (карусели Instagram / TikTok)
            if 'entries' in info and info['entries']:
                for idx, entry in enumerate(info['entries']):
                    if not entry:
                        continue

                    entry_has_file = False
                    if 'requested_downloads' in entry:
                        for req in entry['requested_downloads']:
                            fp = req.get('filepath')
                            if fp and os.path.exists(fp):
                                entry_has_file = True
                                ext = os.path.splitext(fp)[1].lower()
                                if ext in ['.jpg', '.jpeg', '.png', '.webp']:
                                    image_paths.append(fp)
                                elif ext in ['.mp3', '.m4a', '.wav', '.aac', '.ogg']:
                                    audio_path = fp
                                elif ext in ['.mp4', '.mkv', '.webm', '.mov']:
                                    video_paths.append(fp)

                    if not entry_has_file:
                        try:
                            fp = ydl.prepare_filename(entry)
                            mp4_fp = f"{os.path.splitext(fp)[0]}.mp4"
                            actual_fp = mp4_fp if os.path.exists(mp4_fp) else (fp if os.path.exists(fp) else None)
                            if actual_fp:
                                entry_has_file = True
                                ext = os.path.splitext(actual_fp)[1].lower()
                                if ext in ['.jpg', '.jpeg', '.png', '.webp']:
                                    image_paths.append(actual_fp)
                                elif ext in ['.mp3', '.m4a', '.wav', '.aac', '.ogg']:
                                    audio_path = actual_fp
                                elif ext in ['.mp4', '.mkv', '.webm', '.mov']:
                                    video_paths.append(actual_fp)
                        except Exception:
                            pass

                    if not entry_has_file:
                        img_url = entry.get('url') or entry.get('thumbnail')
                        if not img_url and entry.get('thumbnails'):
                            img_url = entry['thumbnails'][-1].get('url')

                        if img_url:
                            out_path = os.path.join(download_dir, f"{info.get('id', 'post')}_{run_id}_img_{idx}.jpg")
                            try:
                                if download_file_limited(img_url, out_path, DEFAULT_HEADERS, proxies, 15) and fix_image_file(out_path):
                                    image_paths.append(out_path)
                            except Exception as e:
                                print(f"ERROR:Не удалось скачать картинку слайда {img_url}: {e}", file=sys.stderr, flush=True)
                            if out_path not in image_paths and os.path.exists(out_path):
                                os.remove(out_path)

            image_paths = list(dict.fromkeys(image_paths))

            if image_paths:
                for path in video_paths:
                    if os.path.exists(path):
                        os.remove(path)
                return {
                    'success': True,
                    'media_type': 'images',
                    'image_paths': image_paths,
                    'audio_path': audio_path,
                    'title': title,
                    'description': description,
                    'uploader': uploader,
                    'tags': tags,
                }

            # 3. Обычное видео
            single_filename = video_paths[0] if video_paths else None
            if not single_filename:
                prepared = ydl.prepare_filename(info)
                mp4_candidate = f"{os.path.splitext(prepared)[0]}.mp4"
                if os.path.exists(mp4_candidate):
                    single_filename = mp4_candidate
                elif os.path.exists(prepared):
                    single_filename = prepared

            if single_filename and os.path.exists(single_filename):
                if os.path.getsize(single_filename) > MAX_FILE_SIZE:
                    return {'success': False, 'error': 'Файл превышает лимит 50 МБ'}

                thumb_url = _best_thumbnail_url(info)
                thumb_path = generate_thumbnail_file(
                    single_filename,
                    thumbnail_url=thumb_url,
                    headers=DEFAULT_HEADERS,
                    proxies=proxies,
                )
                return {
                    'success': True,
                    'media_type': 'video',
                    'file_path': single_filename,
                    'thumbnail_path': thumb_path,
                    'width': info.get('width'),
                    'height': info.get('height'),
                    'duration': int(info['duration']) if info.get('duration') else None,
                    'title': title,
                    'description': description,
                    'uploader': uploader,
                    'tags': tags,
                }

            # 4. Одиночный фото-пост
            if not info.get('formats'):
                img_url = _best_thumbnail_url(info)
                if img_url:
                    out_path = os.path.join(download_dir, f"{info.get('id', 'single')}_{run_id}_img.jpg")
                    try:
                        if download_file_limited(img_url, out_path, DEFAULT_HEADERS, proxies, 15) and fix_image_file(out_path):
                            return {
                                'success': True,
                                'media_type': 'images',
                                'image_paths': [out_path],
                                'audio_path': None,
                                'title': title,
                                'description': description,
                                'uploader': uploader,
                                'tags': tags,
                            }
                    except Exception as e:
                        print(f"ERROR:Не удалось скачать одиночное фото {img_url}: {e}", file=sys.stderr, flush=True)
                    if os.path.exists(out_path):
                        os.remove(out_path)

            return {'success': False, 'error': 'Файл не был найден на диске после скачивания.'}

    except Exception as e:
        err = re.sub(r'\x1b\[[0-9;]*m', '', str(e)).replace('ERROR:', '').strip()
        print(f"ERROR:Ошибка при скачивании yt-dlp: {err}", file=sys.stderr, flush=True)
        return {'success': False, 'error': err}


def main():
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    raw = sys.stdin.read()
    if not raw.strip():
        _emit(RESULT_PREFIX, {'success': False, 'error': 'Пустой вход для yt-dlp worker'})
        return
    payload = json.loads(raw)
    result = run_download(payload)
    _emit(RESULT_PREFIX, result)


if __name__ == '__main__':
    main()
