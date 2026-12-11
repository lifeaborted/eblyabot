import asyncio
import json
import logging
import os
import random
import re
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests
from curl_cffi import requests as cffi_requests

from .base import BaseDownloader, MAX_FILE_SIZE

logger = logging.getLogger(__name__)

USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/124.0.0.0 Safari/537.36'
)

NETWORK_ERROR_MARKERS = (
    'timed out',
    'curl: (28)',
    'transporterror',
    'proxy',
    'unable to download webpage',
    'connection reset',
    'connection aborted',
    'unexpected eof',
    'failed to perform',
)


def _is_network_error(error_text: str) -> bool:
    low = (error_text or '').lower()
    return any(marker in low for marker in NETWORK_ERROR_MARKERS)


def _generate_device_id() -> str:
    return str(random.randint(7250000000000000000, 7450000000000000000))


class TiktokVideoDownloader(BaseDownloader):
    def get_ydl_opts(self) -> dict:
        return {
            'outtmpl': f'{self.download_dir}/%(id)s.%(ext)s',
            'quiet': False,
            'merge_output_format': 'mp4',
            'socket_timeout': 12,
            'retries': 1,
            'extractor_retries': 1,
            'extractor_args': {
                'tiktok': {
                    'api_hostname': ['api16-normal-c-useast1a.tiktokv.com'],
                    'device_id': [_generate_device_id()],
                }
            },
        }

    async def download(
        self,
        url: str,
        progress_callback: Optional[Callable] = None,
        use_proxy: bool = True,
        worker_timeout: int = 120,
    ) -> Dict[str, Any]:
        # === Шаг 1a: yt-dlp (через прокси, если активен) ===
        has_proxy = bool(use_proxy and self.proxy_url)
        logger.info(f"TikTok Шаг 1: yt-dlp ({'через прокси' if has_proxy else 'напрямую'}) для {url}")
        result = await super().download(
            url,
            progress_callback=progress_callback,
            use_proxy=has_proxy,
            worker_timeout=worker_timeout,
        )
        if result.get('success'):
            return result

        primary_error = result.get('error', '')

        # Если файл превышает лимит 50 МБ — дальше пробовать бессмысленно
        if '50 мб' in primary_error.lower():
            return result

        # === Шаг 1b: если прокси отвалился по сети/таймауту — быстрый ретрай напрямую ===
        if has_proxy and _is_network_error(primary_error):
            logger.warning(f"TikTok yt-dlp через прокси не удался ({primary_error}). Пробую напрямую без прокси...")
            direct_result = await super().download(
                url,
                progress_callback=progress_callback,
                use_proxy=False,
                worker_timeout=90,
            )
            if direct_result.get('success'):
                return direct_result
            primary_error = direct_result.get('error', primary_error)
            if '50 мб' in primary_error.lower():
                return direct_result

        # === Шаг 2: собственный лёгкий HTML-парсер на curl_cffi.Session (с сохранением кук) ===
        logger.info("TikTok Шаг 2: Пробую собственный HTML-парсер (curl_cffi.Session)...")
        if progress_callback:
            try:
                await progress_callback("⏳ Пробую альтернативный способ загрузки TikTok...")
            except Exception:
                pass

        html_result = await asyncio.to_thread(self._sync_html_fallback, url)
        if html_result.get('success'):
            return html_result

        # === Шаг 3: TikWM — последний резерв ===
        logger.info("TikTok Шаг 3: Переход на последний резерв (TikWM API)...")
        tikwm_result = await asyncio.to_thread(self._sync_tikwm_fallback, url)
        if tikwm_result.get('success'):
            return tikwm_result

        return {
            'success': False,
            'error': primary_error or html_result.get('error') or tikwm_result.get('error') or 'Не удалось скачать видео из TikTok.',
        }

    def _extract_video_id(self, url: str) -> str:
        match = re.search(r'/(?:video|photo)/(\d+)', url)
        return match.group(1) if match else 'tt'

    def _parse_item_struct(self, html_text: str) -> Optional[dict]:
        match = re.search(
            r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>',
            html_text,
            re.DOTALL,
        )
        if match:
            try:
                data = json.loads(match.group(1))
                video_detail = data.get('__DEFAULT_SCOPE__', {}).get('webapp.video-detail', {})
                item = video_detail.get('itemInfo', {}).get('itemStruct') or video_detail.get('itemInfo')
                if isinstance(item, dict) and item:
                    return item
            except json.JSONDecodeError:
                pass

        match_sigi = re.search(r'<script id="SIGI_STATE"[^>]*>(.*?)</script>', html_text, re.DOTALL)
        if match_sigi:
            try:
                data = json.loads(match_sigi.group(1))
                item_module = data.get('ItemModule', {})
                if isinstance(item_module, dict) and item_module:
                    first_key = next(iter(item_module))
                    item = item_module[first_key]
                    if isinstance(item, dict) and item:
                        return item
            except json.JSONDecodeError:
                pass

        return None

    def _pick_video_urls(self, video_obj: dict) -> List[str]:
        candidates: List[str] = []

        # Пробуем bitrateInfo (предпочитаем H.264 и размер < 50 МБ)
        bitrate_info = video_obj.get('bitrateInfo') or []
        h264_urls: List[str] = []
        other_urls: List[str] = []
        for entry in bitrate_info:
            if not isinstance(entry, dict):
                continue
            play_addr = entry.get('PlayAddr') or {}
            data_size = int(play_addr.get('DataSize') or 0)
            if data_size and data_size > MAX_FILE_SIZE:
                continue
            urls = play_addr.get('UrlList') or []
            codec = str(entry.get('CodecType') or '').lower()
            target = h264_urls if ('h264' in codec or 'avc' in codec) else other_urls
            for u in urls:
                if isinstance(u, str) and u.startswith('http'):
                    target.append(u)

        candidates.extend(h264_urls)

        for key in ('playAddr', 'downloadAddr'):
            val = video_obj.get(key)
            if isinstance(val, str) and val.startswith('http'):
                candidates.append(val)

        candidates.extend(other_urls)
        return list(dict.fromkeys(candidates))

    def _download_with_cffi_session(self, session: cffi_requests.Session, video_url: str, path: str, proxies: Optional[dict]) -> bool:
        success = False
        try:
            headers = {
                'User-Agent': USER_AGENT,
                'Referer': 'https://www.tiktok.com/',
            }
            resp = session.get(video_url, headers=headers, proxies=proxies, timeout=25, stream=True)
            if resp.status_code != 200:
                return False
            content_length = resp.headers.get('Content-Length', '')
            if content_length.isdecimal() and int(content_length) > MAX_FILE_SIZE:
                return False

            size = 0
            with open(path, 'wb') as out:
                for chunk in resp.iter_content(chunk_size=64 * 1024):
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > MAX_FILE_SIZE:
                        return False
                    out.write(chunk)
            success = size > 10 * 1024
            return success
        except Exception as e:
            logger.debug(f"Ошибка скачивания TikTok CDN через curl_cffi: {e}")
            return False
        finally:
            if not success and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass

    def _sync_html_fallback(self, url: str) -> Dict[str, Any]:
        video_id = self._extract_video_id(url)
        run_id = uuid.uuid4().hex[:6]
        proxy_attempts: List[Optional[dict]] = []
        if self.proxies:
            proxy_attempts.append(self.proxies)
        proxy_attempts.append(None)

        headers = {
            'User-Agent': USER_AGENT,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
        }

        for active_proxies in proxy_attempts:
            try:
                with cffi_requests.Session(impersonate='chrome') as session:
                    resp = session.get(
                        url,
                        headers=headers,
                        proxies=active_proxies,
                        timeout=12,
                        allow_redirects=True,
                    )
                    if resp.status_code != 200:
                        continue

                    item = self._parse_item_struct(resp.text)
                    if not item:
                        continue

                    author = item.get('author', 'Unknown')
                    if isinstance(author, dict):
                        author = author.get('nickname') or author.get('uniqueId') or 'Unknown'
                    desc = item.get('desc') or ''

                    # Если по /video/ ссылке внезапно оказалось слайдшоу (imagePost)
                    if item.get('imagePost') and item['imagePost'].get('images'):
                        img_urls = [
                            img['imageURL']['urlList'][0]
                            for img in item['imagePost']['images']
                            if img.get('imageURL') and img['imageURL'].get('urlList')
                        ]
                        downloaded_imgs = []
                        img_headers = {'User-Agent': USER_AGENT, 'Referer': 'https://www.tiktok.com/'}
                        for idx, img_url in enumerate(img_urls, 1):
                            p = os.path.join(self.download_dir, f"tt_{video_id}_{run_id}_{idx}.jpg")
                            if self._download_file(img_url, p, img_headers, active_proxies, 15) and self._fix_image(p):
                                downloaded_imgs.append(p)
                        if downloaded_imgs:
                            audio_path = None
                            audio_url = (item.get('music') or {}).get('playUrl')
                            if audio_url:
                                cand = os.path.join(self.download_dir, f"tt_{video_id}_{run_id}.mp3")
                                if self._download_file(audio_url, cand, img_headers, active_proxies, 15):
                                    audio_path = cand
                            logger.info("Успех: TikTok слайдшоу получено через собственный HTML-парсер.")
                            return {
                                'success': True,
                                'media_type': 'images',
                                'image_paths': downloaded_imgs,
                                'audio_path': audio_path,
                                'title': desc,
                                'description': desc,
                                'uploader': author,
                                'tags': [],
                            }

                    video_obj = item.get('video') or {}
                    video_urls = self._pick_video_urls(video_obj)
                    if not video_urls:
                        continue

                    video_path = os.path.join(self.download_dir, f"tt_{video_id}_{run_id}.mp4")
                    for v_url in video_urls[:4]:
                        if self._download_with_cffi_session(session, v_url, video_path, active_proxies):
                            cover_url = video_obj.get('originCover') or video_obj.get('cover')
                            thumb_path = self._generate_thumbnail(
                                video_path,
                                thumbnail_url=cover_url,
                                headers={'User-Agent': USER_AGENT, 'Referer': 'https://www.tiktok.com/'},
                                proxies=active_proxies,
                            )
                            duration = video_obj.get('duration')
                            logger.info("Успех: TikTok видео получено через собственный HTML-парсер.")
                            return {
                                'success': True,
                                'media_type': 'video',
                                'file_path': video_path,
                                'thumbnail_path': thumb_path,
                                'width': video_obj.get('width'),
                                'height': video_obj.get('height'),
                                'duration': int(duration) if duration else None,
                                'title': desc,
                                'description': desc,
                                'uploader': author,
                                'tags': [],
                            }
            except Exception as e:
                logger.warning(f"TikTok HTML-парсер ({'proxy' if active_proxies else 'direct'}) не удался: {e}")

        return {'success': False, 'error': 'HTML-парсер TikTok не смог извлечь видео.'}

    def _sync_tikwm_fallback(self, url: str) -> Dict[str, Any]:
        video_id = self._extract_video_id(url)
        run_id = uuid.uuid4().hex[:6]
        proxy_attempts: List[Optional[dict]] = []
        if self.proxies:
            proxy_attempts.append(self.proxies)
        proxy_attempts.append(None)

        headers = {'User-Agent': USER_AGENT}
        media_headers = {'User-Agent': USER_AGENT, 'Referer': 'https://www.tikwm.com/'}

        for active_proxies in proxy_attempts:
            try:
                resp = requests.post(
                    'https://www.tikwm.com/api/',
                    data={'url': url, 'hd': 1},
                    headers=headers,
                    proxies=active_proxies,
                    timeout=15,
                )
                if resp.status_code != 200:
                    continue
                payload = resp.json()
                if payload.get('code') != 0:
                    continue

                data = payload.get('data') or {}
                author_obj = data.get('author') or {}
                author = author_obj.get('nickname') or author_obj.get('unique_id') or 'Unknown'
                title = data.get('title') or ''

                # Если TikWM вернул слайдшоу
                if data.get('images'):
                    downloaded_imgs = []
                    for idx, img_url in enumerate(data['images'], 1):
                        p = os.path.join(self.download_dir, f"tt_{video_id}_{run_id}_{idx}.jpg")
                        if self._download_file(img_url, p, media_headers, active_proxies, 15) and self._fix_image(p):
                            downloaded_imgs.append(p)
                    if downloaded_imgs:
                        audio_path = None
                        if data.get('music'):
                            cand = os.path.join(self.download_dir, f"tt_{video_id}_{run_id}.mp3")
                            if self._download_file(data['music'], cand, media_headers, active_proxies, 15):
                                audio_path = cand
                        logger.info("Успех: TikTok слайдшоу получено через TikWM.")
                        return {
                            'success': True,
                            'media_type': 'images',
                            'image_paths': downloaded_imgs,
                            'audio_path': audio_path,
                            'title': title,
                            'description': title,
                            'uploader': author,
                            'tags': [],
                        }

                video_candidates: List[str] = []
                hd_size = int(data.get('hd_size') or 0)
                if data.get('hdplay') and (not hd_size or hd_size <= MAX_FILE_SIZE):
                    video_candidates.append(data['hdplay'])
                if data.get('play'):
                    video_candidates.append(data['play'])

                video_path = os.path.join(self.download_dir, f"tt_{video_id}_{run_id}.mp4")
                for v_url in video_candidates:
                    if self._download_file(v_url, video_path, media_headers, active_proxies, 25):
                        cover_url = data.get('origin_cover') or data.get('cover')
                        thumb_path = self._generate_thumbnail(
                            video_path,
                            thumbnail_url=cover_url,
                            headers=media_headers,
                            proxies=active_proxies,
                        )
                        duration = data.get('duration')
                        logger.info("Успех: TikTok видео получено через резервный TikWM API.")
                        return {
                            'success': True,
                            'media_type': 'video',
                            'file_path': video_path,
                            'thumbnail_path': thumb_path,
                            'width': data.get('width'),
                            'height': data.get('height'),
                            'duration': int(duration) if duration else None,
                            'title': title,
                            'description': title,
                            'uploader': author,
                            'tags': [],
                        }
            except Exception as e:
                logger.warning(f"TikWM резерв ({'proxy' if active_proxies else 'direct'}) не удался: {e}")

        return {'success': False, 'error': 'Резервный TikWM API не смог скачать видео.'}
