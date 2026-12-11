import os
import json
from datetime import datetime
from typing import Optional, List, Dict, Any
from config import DATABASE_NAME, DATABASE_URL, DB_TYPE
import logging

logger = logging.getLogger(__name__)

try:
    import asyncpg
    HAS_ASPG = True
except ImportError:
    asyncpg = None
    HAS_ASPG = False

try:
    import aiosqlite
except ImportError:
    aiosqlite = None


class DatabaseManager:
    def __init__(self):
        self.db_type = DB_TYPE
        self.pool = None

    async def init_db(self):
        """Initialize database connection and create tables"""
        if self.db_type == 'postgresql' and DATABASE_URL and HAS_ASPG:
            try:
                self.pool = await asyncpg.create_pool(
                    DATABASE_URL,
                    min_size=1,
                    max_size=5,
                    command_timeout=15
                )
                async with self.pool.acquire() as conn:
                    await self._create_postgres_tables(conn)
                logger.info("Подключение к PostgreSQL установлено.")
                return
            except Exception as e:
                logger.error(f"Не удалось подключиться к PostgreSQL ({e}). Переключаюсь на SQLite ({DATABASE_NAME}).")
                self.pool = None
                self.db_type = 'sqlite'

        self.db_type = 'sqlite'
        async with aiosqlite.connect(DATABASE_NAME) as db:
            await self._create_sqlite_tables(db)
        logger.info(f"Используется SQLite база: {DATABASE_NAME}")

    async def _create_sqlite_tables(self, db):
        """Create tables for SQLite database"""
        await db.execute('''
            CREATE TABLE IF NOT EXISTS videos (
                video_id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT NOT NULL UNIQUE,
                file_path TEXT,
                file_id TEXT,
                title TEXT,
                user_id INTEGER NOT NULL,
                username TEXT,
                media_type TEXT DEFAULT 'video',
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        await db.execute('''
            CREATE TABLE IF NOT EXISTS user_settings (
                user_id INTEGER PRIMARY KEY,
                forward_chats TEXT
            )
        ''')
        await db.commit()

        try:
            await db.execute('ALTER TABLE videos ADD COLUMN media_type TEXT DEFAULT "video"')
            await db.commit()
        except Exception:
            pass

        await db.execute('CREATE INDEX IF NOT EXISTS idx_videos_created_at ON videos (created_at DESC)')
        await db.commit()

    async def _create_postgres_tables(self, conn):
        """Create tables for PostgreSQL database"""
        await conn.execute('''
            CREATE TABLE IF NOT EXISTS videos (
                video_id SERIAL PRIMARY KEY,
                url TEXT NOT NULL UNIQUE,
                file_path TEXT,
                file_id TEXT,
                title TEXT,
                user_id BIGINT NOT NULL,
                username TEXT,
                media_type TEXT DEFAULT 'video',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        await conn.execute('''
            CREATE TABLE IF NOT EXISTS user_settings (
                user_id BIGINT PRIMARY KEY,
                forward_chats TEXT
            )
        ''')

        try:
            await conn.execute('ALTER TABLE videos ADD COLUMN IF NOT EXISTS media_type TEXT DEFAULT \'video\'')
        except Exception as e:
            logger.debug(f"Postgres column check: {e}")

        try:
            await conn.execute('ALTER TABLE videos ALTER COLUMN user_id TYPE BIGINT')
        except Exception as e:
            logger.debug(f"Postgres user_id BIGINT migration check: {e}")

        await conn.execute('CREATE INDEX IF NOT EXISTS idx_videos_created_at ON videos (created_at DESC)')

    async def add_video(self, url: str, user_id: int, username: str = None,
                        file_path: str = None, file_id: str = None,
                        title: str = None, media_type: str = 'video'):
        if self.db_type == 'postgresql' and self.pool:
            async with self.pool.acquire() as conn:
                result = await conn.fetchval(
                    '''INSERT INTO videos
                       (url, user_id, username, file_path, file_id, title, media_type)
                       VALUES ($1, $2, $3, $4, $5, $6, $7) 
                       ON CONFLICT (url) DO UPDATE 
                       SET file_id = EXCLUDED.file_id,
                           file_path = EXCLUDED.file_path,
                           title = EXCLUDED.title,
                           media_type = EXCLUDED.media_type,
                           created_at = CURRENT_TIMESTAMP
                       RETURNING video_id''',
                    url, user_id, username, file_path, file_id, title, media_type
                )
                return result
        else:
            async with aiosqlite.connect(DATABASE_NAME) as db:
                cursor = await db.execute(
                    '''INSERT INTO videos
                       (url, user_id, username, file_path, file_id, title, media_type)
                       VALUES (?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(url) DO UPDATE
                       SET file_id = excluded.file_id,
                           file_path = excluded.file_path,
                           title = excluded.title,
                           media_type = excluded.media_type,
                           created_at = CURRENT_TIMESTAMP''',
                    (url, user_id, username, file_path, file_id, title, media_type)
                )
                await db.commit()
                if cursor.lastrowid:
                    return cursor.lastrowid
                async with db.execute('SELECT video_id FROM videos WHERE url = ?', (url,)) as c2:
                    row = await c2.fetchone()
                    return row[0] if row else None

    async def get_user_videos(self, user_id: int) -> List[Dict[str, Any]]:
        if self.db_type == 'postgresql' and self.pool:
            async with self.pool.acquire() as conn:
                rows = await conn.fetch(
                    'SELECT * FROM videos WHERE user_id = $1 ORDER BY created_at DESC',
                    user_id
                )
                return [dict(row) for row in rows]
        else:
            async with aiosqlite.connect(DATABASE_NAME) as db:
                db.row_factory = aiosqlite.Row
                async with db.execute(
                        'SELECT * FROM videos WHERE user_id = ? ORDER BY created_at DESC',
                        (user_id,)
                ) as cursor:
                    rows = await cursor.fetchall()
                    return [dict(row) for row in rows]

    async def get_video_by_id(self, video_id: int) -> Optional[Dict[str, Any]]:
        if self.db_type == 'postgresql' and self.pool:
            async with self.pool.acquire() as conn:
                row = await conn.fetchrow(
                    'SELECT * FROM videos WHERE video_id = $1',
                    video_id
                )
                return dict(row) if row else None
        else:
            async with aiosqlite.connect(DATABASE_NAME) as db:
                db.row_factory = aiosqlite.Row
                async with db.execute(
                        'SELECT * FROM videos WHERE video_id = ?',
                        (video_id,)
                ) as cursor:
                    row = await cursor.fetchone()
                    return dict(row) if row else None

    async def get_video_by_url(self, url: str) -> Optional[Dict[str, Any]]:
        if self.db_type == 'postgresql' and self.pool:
            async with self.pool.acquire() as conn:
                row = await conn.fetchrow(
                    'SELECT * FROM videos WHERE url = $1',
                    url
                )
                return dict(row) if row else None
        else:
            async with aiosqlite.connect(DATABASE_NAME) as db:
                db.row_factory = aiosqlite.Row
                async with db.execute(
                        'SELECT * FROM videos WHERE url = ?',
                        (url,)
                ) as cursor:
                    row = await cursor.fetchone()
                    return dict(row) if row else None

    async def update_video_file_id(self, url: str, file_id: str):
        if self.db_type == 'postgresql' and self.pool:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    'UPDATE videos SET file_id = $1, created_at = $2 WHERE url = $3',
                    file_id, datetime.now().replace(microsecond=0), url
                )
        else:
            async with aiosqlite.connect(DATABASE_NAME) as db:
                await db.execute(
                    'UPDATE videos SET file_id = ?, created_at = ? WHERE url = ?',
                    (file_id, datetime.now().replace(microsecond=0).isoformat(sep=' '), url)
                )
                await db.commit()

        logger.info(f"Обновлен file_id в БД для URL: {url}")

    async def get_total_videos(self) -> int:
        if self.db_type == 'postgresql' and self.pool:
            async with self.pool.acquire() as conn:
                result = await conn.fetchval('SELECT COUNT(*) FROM videos')
                return result
        else:
            async with aiosqlite.connect(DATABASE_NAME) as db:
                async with db.execute('SELECT COUNT(*) FROM videos') as cursor:
                    result = await cursor.fetchone()
                    return result[0]

    async def check_url_exists(self, url: str) -> bool:
        if self.db_type == 'postgresql' and self.pool:
            async with self.pool.acquire() as conn:
                result = await conn.fetchval(
                    'SELECT video_id FROM videos WHERE url = $1',
                    url
                )
                return result is not None
        else:
            async with aiosqlite.connect(DATABASE_NAME) as db:
                async with db.execute(
                        'SELECT video_id FROM videos WHERE url = ?',
                        (url,)
                ) as cursor:
                    result = await cursor.fetchone()
                    return result is not None

    async def get_all_videos(self) -> List[Dict[str, Any]]:
        if self.db_type == 'postgresql' and self.pool:
            async with self.pool.acquire() as conn:
                rows = await conn.fetch(
                    'SELECT * FROM videos ORDER BY created_at DESC, video_id DESC'
                )
                return [dict(row) for row in rows]
        else:
            async with aiosqlite.connect(DATABASE_NAME) as db:
                db.row_factory = aiosqlite.Row
                async with db.execute(
                        'SELECT * FROM videos ORDER BY created_at DESC, video_id DESC'
                ) as cursor:
                    rows = await cursor.fetchall()
                    return [dict(row) for row in rows]

    async def get_videos_page(self, limit: int = 25, offset: int = 0,
                              search: Optional[str] = None) -> List[Dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 50))
        safe_offset = max(0, int(offset))
        pattern = f"%{search.strip()}%" if search and search.strip() else None

        if self.db_type == 'postgresql' and self.pool:
            async with self.pool.acquire() as conn:
                if pattern:
                    rows = await conn.fetch(
                        '''SELECT * FROM videos
                           WHERE file_id IS NOT NULL AND file_id != ''
                             AND (COALESCE(title, '') ILIKE $1 OR url ILIKE $1)
                           ORDER BY created_at DESC, video_id DESC
                           LIMIT $2 OFFSET $3''',
                        pattern, safe_limit, safe_offset
                    )
                else:
                    rows = await conn.fetch(
                        '''SELECT * FROM videos
                           WHERE file_id IS NOT NULL AND file_id != ''
                           ORDER BY created_at DESC, video_id DESC
                           LIMIT $1 OFFSET $2''',
                        safe_limit, safe_offset
                    )
                return [dict(row) for row in rows]
        else:
            async with aiosqlite.connect(DATABASE_NAME) as db:
                db.row_factory = aiosqlite.Row
                if pattern:
                    await db.create_function('py_lower', 1, lambda s: s.lower() if isinstance(s, str) else '')
                    lower_pattern = pattern.lower()
                    async with db.execute(
                            '''SELECT * FROM videos
                               WHERE file_id IS NOT NULL AND file_id != ''
                                 AND (py_lower(COALESCE(title, '')) LIKE ? OR py_lower(url) LIKE ?)
                               ORDER BY created_at DESC, video_id DESC
                               LIMIT ? OFFSET ?''',
                            (lower_pattern, lower_pattern, safe_limit, safe_offset)
                    ) as cursor:
                        rows = await cursor.fetchall()
                        return [dict(row) for row in rows]
                else:
                    async with db.execute(
                            '''SELECT * FROM videos
                               WHERE file_id IS NOT NULL AND file_id != ''
                               ORDER BY created_at DESC, video_id DESC
                               LIMIT ? OFFSET ?''',
                            (safe_limit, safe_offset)
                    ) as cursor:
                        rows = await cursor.fetchall()
                        return [dict(row) for row in rows]

    async def touch_video(self, video_id: int):
        now = datetime.now().replace(microsecond=0)
        if self.db_type == 'postgresql' and self.pool:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    'UPDATE videos SET created_at = $1 WHERE video_id = $2',
                    now, video_id
                )
        else:
            async with aiosqlite.connect(DATABASE_NAME) as db:
                await db.execute(
                    'UPDATE videos SET created_at = ? WHERE video_id = ?',
                    (now.isoformat(sep=' '), video_id)
                )
                await db.commit()

    async def set_user_forward_chats(self, user_id: int, chats: str):
        if self.db_type == 'postgresql' and self.pool:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    '''INSERT INTO user_settings (user_id, forward_chats)
                       VALUES ($1, $2)
                       ON CONFLICT (user_id) DO UPDATE SET forward_chats = EXCLUDED.forward_chats''',
                    user_id, chats
                )
        else:
            async with aiosqlite.connect(DATABASE_NAME) as db:
                await db.execute(
                    '''INSERT INTO user_settings (user_id, forward_chats)
                       VALUES (?, ?)
                       ON CONFLICT(user_id) DO UPDATE SET forward_chats=excluded.forward_chats''',
                    (user_id, chats)
                )
                await db.commit()

    async def get_user_forward_chats(self, user_id: int) -> list:
        if self.db_type == 'postgresql' and self.pool:
            async with self.pool.acquire() as conn:
                result = await conn.fetchval('SELECT forward_chats FROM user_settings WHERE user_id = $1', user_id)
                if result:
                    return [int(x.strip()) for x in result.split(',') if x.strip()]
        else:
            async with aiosqlite.connect(DATABASE_NAME) as db:
                async with db.execute('SELECT forward_chats FROM user_settings WHERE user_id = ?',
                                      (user_id,)) as cursor:
                    row = await cursor.fetchone()
                    if row and row[0]:
                        return [int(x.strip()) for x in row[0].split(',') if x.strip()]
        return []


db_manager = DatabaseManager()


async def init_db():
    return await db_manager.init_db()


async def add_video(url: str, user_id: int, username: str = None,
                    file_path: str = None, file_id: str = None,
                    title: str = None, media_type: str = 'video'):
    return await db_manager.add_video(url, user_id, username, file_path, file_id, title, media_type)


async def get_user_videos(user_id: int):
    return await db_manager.get_user_videos(user_id)


async def get_video_by_id(video_id: int):
    return await db_manager.get_video_by_id(video_id)


async def get_video_by_url(url: str):
    return await db_manager.get_video_by_url(url)


async def update_video_file_id(url: str, file_id: str):
    return await db_manager.update_video_file_id(url, file_id)


async def get_total_videos():
    return await db_manager.get_total_videos()


async def check_url_exists(url: str):
    return await db_manager.check_url_exists(url)


async def get_all_videos():
    return await db_manager.get_all_videos()


async def get_videos_page(limit: int = 25, offset: int = 0, search: Optional[str] = None):
    return await db_manager.get_videos_page(limit=limit, offset=offset, search=search)


async def touch_video(video_id: int):
    return await db_manager.touch_video(video_id)


async def set_user_forward_chats(user_id: int, chats: str):
    return await db_manager.set_user_forward_chats(user_id, chats)


async def get_user_forward_chats(user_id: int) -> list:
    return await db_manager.get_user_forward_chats(user_id)