import asyncio
import os
import re
import json
import requests
from curl_cffi import requests as cffi_requests
import logging
import subprocess
import uuid
from typing import Optional, Callable
from .base import BaseDownloader, MAX_FILE_SIZE

logger = logging.getLogger(__name__)


class TiktokSlideshowDownloader(BaseDownloader):
    def get_ydl_opts(self) -> dict:
        return {}

    def _stitch_video(self, image_path: str, audio_path: str, video_id: str, run_id: str) -> str:
        output_path = os.path.join(self.download_dir, f"tt_stitch_{video_id}_{run_id}.mp4")
        cmd = [
            'ffmpeg', '-y',
            '-threads', '1',
            '-loop', '1', '-framerate', '1',
            '-i', image_path,
            '-i', audio_path,
            '-vf', "scale='min(720,iw)':-2",
            '-c:v', 'libx264',
            '-preset', 'ultrafast',
            '-tune', 'stillimage',
            '-x264-params', 'threads=1:rc-lookahead=10:ref=1:bframes=0',
            '-c:a', 'aac', '-b:a', '128k',
            '-pix_fmt', 'yuv420p',
            '-movflags', '+faststart',
            '-shortest',
            '-fflags', '+shortest',
            '-max_interleave_delta', '100M',
            output_path
        ]
        try:
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=60)
            if os.path.getsize(output_path) > MAX_FILE_SIZE:
                raise ValueError('Файл превышает лимит 50 МБ')
        except Exception:
            if os.path.exists(output_path):
                os.remove(output_path)
            raise
        return output_path

    async def download(self, url: str, progress_callback: Optional[Callable] = None, use_proxy: bool = True, worker_timeout: int = 120):
        return await asyncio.to_thread(self._sync_download_slideshow, url)

    def _sync_download_slideshow(self, url: str):
        video_id_match = re.search(r'/(?:photo|video)/(\d+)', url)
        video_id = video_id_match.group(1) if video_id_match else "unknown"
        run_id = uuid.uuid4().hex[:6]

        active_proxies = self.proxies
        images, audio, author, title = self._get_data(url, active_proxies)

        if not images:
            return {'success': False, 'error': 'Не удалось получить фотографии. Возможно, пост приватный.'}

        downloaded_imgs = []
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0.0.0 Safari/537.36',
            'Referer': 'https://www.tiktok.com/'
        }

        for idx, img_url in enumerate(images, 1):
            try:
                path = os.path.join(self.download_dir, f"tt_{video_id}_{run_id}_{idx}.jpg")
                if self._download_file(img_url, path, headers, active_proxies, 15):
                    if self._fix_image(path):
                        downloaded_imgs.append(path)
                    else:
                        if os.path.exists(path):
                            os.remove(path)
                else:
                    logger.warning(f"Фото {idx} не скачано")
            except Exception as e:
                logger.error(f"Ошибка скачивания фото {idx}: {e}")

        if not downloaded_imgs:
            return {'success': False, 'error': 'Не удалось обработать ни одну фотографию.'}

        audio_path = None
        if audio:
            try:
                candidate = os.path.join(self.download_dir, f"tt_{video_id}_{run_id}.mp3")
                if self._download_file(audio, candidate, headers, active_proxies, 15):
                    audio_path = candidate
            except Exception as e:
                logger.error(f"Ошибка скачивания аудио: {e}")

        if len(downloaded_imgs) == 1 and audio_path and os.path.exists(audio_path):
            try:
                video_path = self._stitch_video(downloaded_imgs[0], audio_path, video_id, run_id)
                # Генерируем превью прямо из исходной картинки без декодирования MP4 через ffmpeg
                from .base import _resize_image_to_thumb
                thumb_candidate = f"{os.path.splitext(video_path)[0]}_thumb.jpg"
                thumb_path = thumb_candidate if _resize_image_to_thumb(downloaded_imgs[0], thumb_candidate) else self._generate_thumbnail(video_path)
                if os.path.exists(downloaded_imgs[0]):
                    os.remove(downloaded_imgs[0])
                if os.path.exists(audio_path):
                    os.remove(audio_path)
                return {
                    'success': True,
                    'media_type': 'video',
                    'file_path': video_path,
                    'thumbnail_path': thumb_path,
                    'title': title,
                    'uploader': author,
                    'description': title
                }
            except Exception as e:
                logger.error(f"Ошибка склейки видео: {e}. Отдаю как фото + аудио.")

        return {
            'success': True,
            'media_type': 'images',
            'image_paths': downloaded_imgs,
            'audio_path': audio_path,
            'title': title,
            'uploader': author,
            'description': title
        }

    def _get_data(self, url: str, active_proxies: Optional[dict]):
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
        }

        logger.info("Попытка 1: Парсим оригинальный HTML TikTok через curl_cffi...")
        proxy_attempts = [active_proxies, None] if active_proxies else [None]
        for current_proxies in proxy_attempts:
            try:
                resp = cffi_requests.get(
                    url,
                    headers=headers,
                    proxies=current_proxies,
                    impersonate="chrome",
                    timeout=12,
                    allow_redirects=True
                )

                match = re.search(
                    r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>',
                    resp.text,
                    re.DOTALL
                )
                if match:
                    data = json.loads(match.group(1))
                    video_detail = data.get('__DEFAULT_SCOPE__', {}).get('webapp.video-detail', {})
                    item = video_detail.get('itemInfo', {}).get('itemStruct', {}) or video_detail.get('itemInfo', {})

                    images = []
                    if item.get('imagePost') and item['imagePost'].get('images'):
                        images = [
                            img['imageURL']['urlList'][0]
                            for img in item['imagePost']['images']
                            if img.get('imageURL') and img['imageURL'].get('urlList')
                        ]

                    audio = item.get('music', {}).get('playUrl')
                    author = item.get('author', 'Unknown')
                    if isinstance(author, dict):
                        author = author.get('nickname') or author.get('uniqueId') or 'Unknown'
                    desc = item.get('desc', '')

                    if images:
                        logger.info("Успех: Данные получены через HTML-парсер (REHYDRATION).")
                        return images, audio, author, desc

                match_sigi = re.search(r'<script id="SIGI_STATE"[^>]*>(.*?)</script>', resp.text, re.DOTALL)
                if match_sigi:
                    data = json.loads(match_sigi.group(1))
                    item_module = data.get('ItemModule', {})
                    if item_module:
                        first_key = list(item_module.keys())[0]
                        item = item_module[first_key]

                        images = []
                        if item.get('imagePost') and item['imagePost'].get('images'):
                            images = [
                                img['imageURL']['urlList'][0]
                                for img in item['imagePost']['images']
                                if img.get('imageURL') and img['imageURL'].get('urlList')
                            ]

                        audio = item.get('music', {}).get('playUrl')
                        author = item.get('author', 'Unknown')
                        desc = item.get('desc', '')

                        if images:
                            logger.info("Успех: Данные получены через HTML-парсер (SIGI_STATE).")
                            return images, audio, author, desc
            except Exception as e:
                logger.warning(f"Ошибка при работе собственного парсера HTML ({'proxy' if current_proxies else 'direct'}): {e}")

        logger.warning("Собственный парсер не нашел данных. Переключаюсь на резервный API.")

        logger.info("Попытка 2: Переход на резервный API (TikWM)...")
        for current_proxies in proxy_attempts:
            try:
                resp = requests.post(
                    "https://www.tikwm.com/api/",
                    data={"url": url, "hd": 1},
                    headers={'User-Agent': headers['User-Agent']},
                    proxies=current_proxies,
                    timeout=15
                )
                if resp.status_code == 200:
                    resp_json = resp.json()
                    if resp_json.get("code") == 0:
                        data = resp_json.get("data", {})
                        if data.get("images"):
                            logger.info("Успех: Данные получены через TikWM.")
                            return (
                                data["images"],
                                data.get("music", ""),
                                data.get("author", {}).get("nickname", "Unknown"),
                                data.get("title", "")
                            )
                else:
                    logger.warning(f"Резервный API TikWM вернул статус-код: {resp.status_code}")
            except Exception as e:
                logger.warning(f"Сбой подключения к резервному API TikWM ({'proxy' if current_proxies else 'direct'}): {e}")

        return None, None, None, None
