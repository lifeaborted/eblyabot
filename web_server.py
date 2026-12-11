import asyncio
import os
import logging
import time
from aiohttp import web
from aiogram import Bot
from aiogram.types import FSInputFile
from config import BOT_TOKEN, PORT, DOWNLOAD_DIR
from downloaders.factory import DownloaderFactory, download_media
from utils.url_resolver import resolve_url
import database

logger = logging.getLogger(__name__)
WEB_DOWNLOAD_DIR = os.path.join(DOWNLOAD_DIR, 'web')
WEB_FILE_TTL = 60 * 60


def cleanup_old_web_files():
    os.makedirs(WEB_DOWNLOAD_DIR, exist_ok=True)
    cutoff = time.time() - WEB_FILE_TTL
    for entry in os.scandir(WEB_DOWNLOAD_DIR):
        try:
            if entry.is_file() and entry.stat().st_mtime < cutoff:
                os.remove(entry.path)
        except FileNotFoundError:
            pass


async def serve_webapp(request):
    return web.FileResponse(os.path.join('webapp', 'index.html'))


async def serve_video(request):
    filename = os.path.basename(request.match_info['filename'])
    file_path = os.path.join(WEB_DOWNLOAD_DIR, filename)
    if not os.path.isfile(file_path):
        file_path = os.path.join(DOWNLOAD_DIR, filename)
    if not os.path.isfile(file_path): return web.Response(status=404)
    return web.FileResponse(file_path)


async def api_download(request):
    # shortcut: idle files expire on the next download; add a timer if idle disk use matters.
    await asyncio.to_thread(cleanup_old_web_files)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({'success': False, 'error': 'Invalid JSON'}, status=400)

    raw_url = data.get('url', '') if isinstance(data, dict) else ''
    if not isinstance(raw_url, str) or not raw_url.strip().startswith(('http://', 'https://')):
        return web.json_response({'success': False, 'error': 'Invalid URL'}, status=400)

    url = await resolve_url(raw_url)

    existing = await database.get_video_by_url(url)
    if existing and existing.get('file_path') and os.path.exists(existing['file_path']):
        return web.json_response({
            'success': True, 'title': existing.get('title'),
            'file_id': existing.get('file_id'),
            'video_url': f"/videos/{os.path.basename(existing['file_path'])}",
            'media_type': existing.get('media_type')
        })

    downloader = DownloaderFactory.get(url, WEB_DOWNLOAD_DIR)
    if not downloader: return web.json_response({'success': False, 'error': 'Unsupported'})

    result = await download_media(downloader, url)
    if not result['success']: return web.json_response({'success': False, 'error': result['error']})

    media_type = result.get('media_type', 'video')
    file_path = result.get('file_path') if media_type == 'video' else result.get('image_paths', [None])[0]
    filename = os.path.basename(file_path) if file_path else None

    video_id = await database.add_video(
        url=url, user_id=data.get('user_id', 0), username=data.get('username'),
        file_path=file_path, file_id=existing.get('file_id') if existing else None,
        title=result['title'], media_type=media_type
    )

    return web.json_response({
        'success': True, 'title': result['title'],
        'video_url': f"/videos/{filename}" if filename else file_path,
        'video_id': video_id, 'media_type': media_type
    })


async def api_send(request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({'success': False, 'error': 'Invalid JSON'}, status=400)
    if not isinstance(data, dict):
        return web.json_response({'success': False, 'error': 'Invalid payload'}, status=400)
    chat_id = data.get('chat_id') or data.get('user_id')

    # aiogram 3 позволяет использовать Bot как асинхронный контекстный менеджер для закрытия сессии HTTP
    async with Bot(token=BOT_TOKEN) as bot:
        sent = None
        if data.get('file_id'):
            sent = await bot.send_video(chat_id=chat_id, video=data['file_id'], caption=f"🎵 {data.get('title')}")
        elif isinstance(data.get('video_url'), str) and data['video_url'].startswith('/videos/'):
            filename = os.path.basename(data['video_url'])
            file_path = os.path.join(WEB_DOWNLOAD_DIR, filename)
            if not os.path.isfile(file_path):
                file_path = os.path.join(DOWNLOAD_DIR, filename)
            if os.path.isfile(file_path):
                sent = await bot.send_video(chat_id=chat_id, video=FSInputFile(file_path),
                                            caption=f"🎵 {data.get('title')}")

        if sent and sent.video:
            await database.update_video_file_id(data['url'], sent.video.file_id)
            return web.json_response({'success': True})

    return web.json_response({'success': False, 'error': 'Failed'})


async def start_web_server():
    app = web.Application()
    app.add_routes([web.static('/static', os.path.join('webapp', 'static'))])
    app.router.add_get('/', serve_webapp)
    app.router.add_get('/videos/{filename}', serve_video)
    app.router.add_post('/api/download', api_download)
    app.router.add_post('/api/send', api_send)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '0.0.0.0', PORT, reuse_address=True)
    await site.start()
    logger.info(f"Веб-сервер aiohttp запущен на порту {PORT}")
