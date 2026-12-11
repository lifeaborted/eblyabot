import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import time
import logging
import uuid
import shutil
from abc import ABC, abstractmethod
from typing import Dict, Any, Callable, Optional, Tuple

import requests

try:
    from PIL import Image, ImageOps
    HAS_PILLOW = True
except ImportError:
    Image = None
    ImageOps = None
    HAS_PILLOW = False

logger = logging.getLogger(__name__)
ytdlp_logger = logging.getLogger('yt-dlp')

MAX_FILE_SIZE = 50 * 1024 * 1024
MAX_THUMB_DOWNLOAD_SIZE = 5 * 1024 * 1024
MAX_TELEGRAM_THUMB_SIZE = 200 * 1024

PROGRESS_PREFIX = "__PROGRESS__:"
RESULT_PREFIX = "__RESULT__:"

PROXY_ALIVE_TTL = 60.0
PROXY_DEAD_TTL = 180.0
_proxy_health_cache: Dict[str, Tuple[bool, float]] = {}

PROXY_TIMEOUT_MARKERS = (
    'sockshttpsconnection',
    'sockshttpconnection',
    'socks5',
    'proxyerror',
    'timed out',
    'curl: (28)',
    'curl: (7)',
    'curl: (97)',
    'transporterror',
    'failed to perform',
)


def _is_proxy_failure(error_text: str) -> bool:
    low = (error_text or '').lower()
    return any(m in low for m in PROXY_TIMEOUT_MARKERS)


def mark_proxy_unhealthy(proxy_url: Optional[str]):
    if proxy_url:
        _proxy_health_cache[proxy_url] = (False, time.monotonic() + PROXY_DEAD_TTL)


def reset_proxy_health_cache():
    _proxy_health_cache.clear()


def check_proxy_tunnel_alive(proxy_url: str, timeout: float = 2.5) -> bool:
    """Проверяет, что SOCKS5/HTTP прокси реально пропускает трафик (а не просто слушает локальный порт)."""
    now = time.monotonic()
    cached = _proxy_health_cache.get(proxy_url)
    if cached and now < cached[1]:
        return cached[0]

    alive = False
    try:
        resp = requests.get(
            'https://1.1.1.1/cdn-cgi/trace',
            proxies={'http': proxy_url, 'https': proxy_url},
            timeout=timeout,
        )
        alive = resp.status_code == 200
    except Exception:
        alive = False

    ttl = PROXY_ALIVE_TTL if alive else PROXY_DEAD_TTL
    _proxy_health_cache[proxy_url] = (alive, now + ttl)
    if not alive:
        logger.warning(f"Прокси {proxy_url} не отвечает (туннель мёртв). Пропускаю прокси на {int(PROXY_DEAD_TTL)}с.")
    return alive

DEFAULT_IMAGE_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0.0.0 Safari/537.36'
}


def download_file_limited(
    url: str,
    path: str,
    headers: dict,
    proxies: Optional[dict],
    timeout: int,
    max_size: int = MAX_FILE_SIZE,
    min_size: int = 1024,
) -> bool:
    success = False
    try:
        with requests.get(url, headers=headers, proxies=proxies, timeout=timeout, stream=True) as response:
            content_length = response.headers.get('Content-Length', '')
            if response.status_code != 200 or (content_length.isdecimal() and int(content_length) > max_size):
                return False
            size = 0
            with open(path, 'wb') as output:
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > max_size:
                        return False
                    output.write(chunk)
            success = size >= min_size
            return success
    except Exception:
        return False
    finally:
        if not success and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass


def fix_image_file(img_path: str) -> bool:
    """Конвертирует WebP/PNG/прочие фото в чистый JPEG для Telegram (Pillow с фолбэком на ffmpeg)."""
    tmp_path = img_path + ".tmp.jpg"
    if HAS_PILLOW:
        try:
            with Image.open(img_path) as im:
                im = ImageOps.exif_transpose(im)
                if im.mode != 'RGB':
                    im = im.convert('RGB')
                im.save(tmp_path, format='JPEG', quality=90, optimize=True)
            if os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 1024:
                os.replace(tmp_path, img_path)
                return True
        except Exception as e:
            logger.debug(f"Pillow не смог конвертировать {img_path} ({e}), пробую ffmpeg...")
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    cmd = [
        'ffmpeg', '-y',
        '-threads', '1',
        '-i', img_path,
        '-c:v', 'mjpeg',
        '-pix_fmt', 'yuv420p',
        '-map_metadata', '-1',
        '-frames:v', '1',
        tmp_path,
    ]
    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=30)
        if os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 1024:
            os.replace(tmp_path, img_path)
            return True
    except Exception as e:
        logger.warning(f"Ошибка конвертации изображения {img_path}: {e}")
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
    return False


def _resize_image_to_thumb(src_path: str, thumb_path: str) -> bool:
    if not HAS_PILLOW:
        return False
    try:
        with Image.open(src_path) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode != 'RGB':
                im = im.convert('RGB')
            im.thumbnail((320, 320))
            for quality in (80, 65, 50):
                im.save(thumb_path, format='JPEG', quality=quality, optimize=True)
                if os.path.exists(thumb_path) and 0 < os.path.getsize(thumb_path) <= MAX_TELEGRAM_THUMB_SIZE:
                    return True
    except Exception as e:
        logger.debug(f"Не удалось уменьшить превью через Pillow: {e}")
    if os.path.exists(thumb_path):
        try:
            os.remove(thumb_path)
        except OSError:
            pass
    return False


def generate_thumbnail_file(
    video_path: str,
    thumbnail_url: Optional[str] = None,
    headers: Optional[dict] = None,
    proxies: Optional[dict] = None,
) -> Optional[str]:
    """Генерирует JPEG-превью <=320x320 и <=200 КБ по требованиям Telegram API.

    Сначала пытается скачать готовый thumbnail_url и уменьшить через Pillow (без декодирования видео в ffmpeg).
    """
    thumb_path = f"{os.path.splitext(video_path)[0]}_thumb.jpg"

    if thumbnail_url and HAS_PILLOW:
        raw_thumb = f"{os.path.splitext(video_path)[0]}_raw_thumb"
        req_headers = headers or DEFAULT_IMAGE_HEADERS
        try:
            if download_file_limited(
                thumbnail_url,
                raw_thumb,
                req_headers,
                proxies,
                timeout=10,
                max_size=MAX_THUMB_DOWNLOAD_SIZE,
                min_size=100,
            ):
                if _resize_image_to_thumb(raw_thumb, thumb_path):
                    return thumb_path
        finally:
            if os.path.exists(raw_thumb):
                try:
                    os.remove(raw_thumb)
                except OSError:
                    pass

    cmd = [
        'ffmpeg', '-y',
        '-threads', '1',
        '-ss', '00:00:00.100',
        '-i', video_path,
        '-frames:v', '1',
        '-vf', 'scale=320:320:force_original_aspect_ratio=decrease',
        '-q:v', '5',
        thumb_path,
    ]
    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=25)
        if os.path.exists(thumb_path) and 0 < os.path.getsize(thumb_path) <= MAX_TELEGRAM_THUMB_SIZE:
            return thumb_path
    except Exception:
        pass
    if os.path.exists(thumb_path):
        try:
            os.remove(thumb_path)
        except OSError:
            pass
    return None


class BaseDownloader(ABC):
    def __init__(self, download_dir: str):
        self.download_dir = download_dir
        os.makedirs(self.download_dir, exist_ok=True)

    @property
    def _candidate_proxy_url(self) -> Optional[str]:
        env_proxy = os.getenv('PROXY_URL')
        if env_proxy:
            return env_proxy
        try:
            with socket.create_connection(('127.0.0.1', 1080), timeout=0.3):
                return 'socks5h://127.0.0.1:1080'
        except OSError:
            return None

    @property
    def proxy_url(self) -> Optional[str]:
        """Возвращает рабочий прокси (из PROXY_URL или wireproxy), если туннель реально пропускает трафик."""
        candidate = self._candidate_proxy_url
        if not candidate:
            return None
        if check_proxy_tunnel_alive(candidate):
            return candidate
        return None

    @property
    def proxies(self) -> Optional[Dict[str, str]]:
        """Словарь прокси для библиотеки requests"""
        p = self.proxy_url
        return {'http': p, 'https': p} if p else None

    @abstractmethod
    def get_ydl_opts(self) -> dict:
        pass

    def _fix_image(self, img_path: str) -> bool:
        return fix_image_file(img_path)

    def _generate_thumbnail(
        self,
        video_path: str,
        thumbnail_url: Optional[str] = None,
        headers: Optional[dict] = None,
        proxies: Optional[dict] = None,
    ) -> Optional[str]:
        return generate_thumbnail_file(
            video_path,
            thumbnail_url=thumbnail_url,
            headers=headers,
            proxies=proxies if proxies is not None else self.proxies,
        )

    def _download_file(self, url: str, path: str, headers: dict, proxies: Optional[dict], timeout: int) -> bool:
        return download_file_limited(url, path, headers, proxies, timeout, max_size=MAX_FILE_SIZE, min_size=1024)

    def _cleanup_run_files(self, run_id: str):
        try:
            for entry in os.scandir(self.download_dir):
                if run_id in entry.name and entry.is_file():
                    try:
                        os.remove(entry.path)
                    except OSError:
                        pass
        except OSError:
            pass

    async def _run_ytdlp_subprocess(
        self,
        payload: Dict[str, Any],
        progress_callback: Optional[Callable] = None,
        worker_timeout: int = 180,
    ) -> Dict[str, Any]:
        env = os.environ.copy()
        env.setdefault("NODE_OPTIONS", "--max-old-space-size=64")
        env.setdefault("MALLOC_ARENA_MAX", "2")
        env["PYTHONUNBUFFERED"] = "1"

        proc = await asyncio.create_subprocess_exec(
            sys.executable, '-m', 'downloaders._ytdlp_worker',
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )

        result: Optional[Dict[str, Any]] = None

        async def _read_stdout():
            nonlocal result
            assert proc.stdout is not None
            while True:
                line_bytes = await proc.stdout.readline()
                if not line_bytes:
                    break
                line = line_bytes.decode('utf-8', errors='replace').strip()
                if line.startswith(PROGRESS_PREFIX) and progress_callback:
                    try:
                        prog = json.loads(line[len(PROGRESS_PREFIX):])
                        await progress_callback(prog['percent'], prog['speed'], prog['eta'])
                    except Exception:
                        pass
                elif line.startswith(RESULT_PREFIX):
                    try:
                        result = json.loads(line[len(RESULT_PREFIX):])
                    except json.JSONDecodeError:
                        result = {'success': False, 'error': 'Некорректный ответ worker yt-dlp'}

        async def _read_stderr():
            assert proc.stderr is not None
            while True:
                line_bytes = await proc.stderr.readline()
                if not line_bytes:
                    break
                line = line_bytes.decode('utf-8', errors='replace').rstrip()
                if not line:
                    continue
                if line.startswith('ERROR:'):
                    ytdlp_logger.error(line[6:].strip())
                elif line.startswith('WARNING:'):
                    ytdlp_logger.warning(line[8:].strip())
                elif line.startswith('INFO:'):
                    ytdlp_logger.debug(line[5:].strip())
                else:
                    ytdlp_logger.debug(line)

        try:
            assert proc.stdin is not None
            try:
                proc.stdin.write(json.dumps(payload, ensure_ascii=False).encode('utf-8'))
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass

            await asyncio.wait_for(
                asyncio.gather(_read_stdout(), _read_stderr(), proc.wait()),
                timeout=worker_timeout,
            )
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            logger.error(f"Превышен общий таймаут ({worker_timeout}с) для yt-dlp worker")
            return {'success': False, 'error': f'Превышено время ожидания загрузки ({worker_timeout} сек).'}
        except asyncio.CancelledError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            raise

        if result is not None:
            return result

        rc = proc.returncode
        return {'success': False, 'error': f'Процесс загрузки завершился неожиданно (код {rc}).'}

    async def download(
        self,
        url: str,
        progress_callback: Optional[Callable] = None,
        use_proxy: bool = True,
        worker_timeout: int = 180,
    ) -> Dict[str, Any]:
        opts = self.get_ydl_opts()
        run_id = uuid.uuid4().hex
        opts['outtmpl'] = opts['outtmpl'].replace('%(id)s', f'%(id)s_{run_id}')

        active_proxy = (await asyncio.to_thread(lambda: self.proxy_url)) if use_proxy else None
        if active_proxy:
            opts['proxy'] = active_proxy
        else:
            opts.pop('proxy', None)

        # Копируем read-only cookiefile во временный файл, чтобы yt-dlp не падал с Errno 30
        temp_cookie_path = None
        orig_cookie = opts.get('cookiefile')
        if orig_cookie and os.path.exists(orig_cookie) and os.path.getsize(orig_cookie) > 0:
            temp_cookie_path = os.path.join(self.download_dir, f"cookies_{run_id}.txt")
            try:
                shutil.copyfile(orig_cookie, temp_cookie_path)
                opts['cookiefile'] = temp_cookie_path
            except Exception as e:
                logger.warning(f"Не удалось скопировать cookies: {e}")
                opts.pop('cookiefile', None)

        opts['max_filesize'] = MAX_FILE_SIZE
        opts['postprocessor_args'] = {'ffmpeg': ['-threads', '1']}
        opts['concurrent_fragment_downloads'] = 1
        opts.setdefault('source_address', '0.0.0.0')
        opts.setdefault('socket_timeout', 12)
        opts.setdefault('retries', 1)
        opts.setdefault('extractor_retries', 1)

        payload = {
            'url': url,
            'opts': opts,
            'download_dir': self.download_dir,
            'run_id': run_id,
            'proxy_url': active_proxy,
            'send_progress': progress_callback is not None,
        }

        try:
            result = await self._run_ytdlp_subprocess(
                payload,
                progress_callback=progress_callback,
                worker_timeout=worker_timeout,
            )
            if not result.get('success'):
                self._cleanup_run_files(run_id)
                # Если прокси отвалился по таймауту во время загрузки — помечаем его мёртвым и сразу пробуем напрямую
                if active_proxy and _is_proxy_failure(result.get('error', '')):
                    mark_proxy_unhealthy(active_proxy)
                    logger.warning(f"Прокси {active_proxy} дал сбой ({result.get('error')}). Повторяю загрузку напрямую...")
                    return await BaseDownloader.download(
                        self,
                        url,
                        progress_callback=progress_callback,
                        use_proxy=False,
                        worker_timeout=worker_timeout,
                    )
            return result
        except asyncio.CancelledError:
            self._cleanup_run_files(run_id)
            raise
        finally:
            if temp_cookie_path and os.path.exists(temp_cookie_path):
                try:
                    os.remove(temp_cookie_path)
                except OSError:
                    pass
