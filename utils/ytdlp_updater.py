import asyncio
import importlib.metadata
import logging
import os
import re
import sys
from typing import Optional, Tuple

import aiohttp

from downloaders.factory import download_semaphore

logger = logging.getLogger(__name__)


def normalize_version_tuple(version_str: Optional[str]) -> Tuple[int, ...]:
    """Приводит версии вида '2026.12.06' и '2026.12.6' к одинаковому кортежу (2026, 12, 6)."""
    if not version_str:
        return ()
    return tuple(int(part) for part in re.findall(r'\d+', version_str))


def get_installed_ytdlp_version() -> str:
    """Читает версию yt-dlp из метаданных пакета без импорта модуля в основной процесс."""
    try:
        return importlib.metadata.version('yt-dlp')
    except importlib.metadata.PackageNotFoundError:
        return 'not-installed'


async def fetch_latest_pypi_version(package: str = 'yt-dlp', timeout: int = 10) -> Optional[str]:
    url = f"https://pypi.org/pypi/{package}/json"
    try:
        client_timeout = aiohttp.ClientTimeout(total=timeout)
        async with aiohttp.ClientSession(timeout=client_timeout) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
                return (data.get('info') or {}).get('version')
    except Exception as e:
        logger.warning(f"Не удалось проверить последнюю версию {package} на PyPI: {e}")
        return None


async def check_and_update_ytdlp(force: bool = False) -> Tuple[bool, str]:
    """Проверяет PyPI и при наличии новой версии обновляет yt-dlp и yt-dlp-ejs.

    Поскольку yt-dlp запускается в отдельном подпроцессе на каждую загрузку,
    новая версия подхватывается сразу без перезапуска контейнера.
    """
    current = get_installed_ytdlp_version()
    latest = await fetch_latest_pypi_version('yt-dlp')

    cur_tuple = normalize_version_tuple(current)
    lat_tuple = normalize_version_tuple(latest)

    if not force and latest and (current == latest or (cur_tuple and cur_tuple == lat_tuple)):
        return False, f"yt-dlp актуален ({current})"

    if not force and not latest:
        return False, f"Не удалось проверить PyPI (текущая версия: {current})"

    async with download_semaphore:
        env = os.environ.copy()
        env.setdefault("MALLOC_ARENA_MAX", "2")
        cmd = [
            sys.executable, '-m', 'pip', 'install',
            '--no-cache-dir', '--upgrade', '--no-deps',
            'yt-dlp', 'yt-dlp-ejs',
        ]
        logger.info(f"Обновляю yt-dlp ({current} -> {latest or 'latest'})...")
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=120)
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            return False, f"Таймаут обновления yt-dlp (осталась версия {current})"

        if proc.returncode != 0:
            err = stderr.decode('utf-8', errors='replace').strip().splitlines()[-1:]
            detail = err[0] if err else f"exit code {proc.returncode}"
            logger.error(f"Ошибка обновления yt-dlp: {detail}")
            return False, f"Ошибка обновления yt-dlp: {detail}"

        new_version = get_installed_ytdlp_version()
        if new_version != current:
            msg = f"yt-dlp обновлён: {current} -> {new_version}"
            logger.info(msg)
            return True, msg

        return False, f"yt-dlp уже последней версии ({new_version})"


async def ytdlp_auto_update_loop(interval_hours: int = 24):
    if interval_hours <= 0:
        logger.info("Автообновление yt-dlp отключено (YTDLP_AUTO_UPDATE_HOURS <= 0).")
        return

    # Ждём 60 секунд после старта, чтобы не нагружать контейнер при деплое
    await asyncio.sleep(60)
    while True:
        try:
            updated, msg = await check_and_update_ytdlp(force=False)
            if updated:
                logger.info(f"[auto-update] {msg}")
            else:
                logger.debug(f"[auto-update] {msg}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"[auto-update] Сбой фоновой проверки yt-dlp: {e}")

        await asyncio.sleep(interval_hours * 3600)
