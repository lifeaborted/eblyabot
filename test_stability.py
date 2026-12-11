import asyncio
import importlib
import json
import os
import re
import sys
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN_DO_NOT_USE")

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerInlineQuery

import database
import web_server
from downloaders.base import BaseDownloader, check_proxy_tunnel_alive, reset_proxy_health_cache
from downloaders.instagram import InstagramDownloader
from downloaders.tiktok_slideshow import TiktokSlideshowDownloader
from downloaders.tiktok_video import TiktokVideoDownloader
from downloaders.youtube import YoutubeDownloader
from handlers import inline as inline_handler
from handlers import messages as messages_handler
from utils.format import build_inline_slideshow_caption, format_caption, strip_html_tags
from utils.url_resolver import normalize_url_sync
from utils.ytdlp_updater import check_and_update_ytdlp, get_installed_ytdlp_version, normalize_version_tuple


class ConfigAndDatabaseTests(unittest.IsolatedAsyncioTestCase):
    def test_config_autodetects_postgres_from_database_url(self):
        import config
        with patch.dict(os.environ, {"BOT_TOKEN": "123:abc", "DATABASE_URL": "postgresql://u:p@h/db"}, clear=False):
            os.environ.pop("DB_TYPE", None)
            importlib.reload(config)
            self.assertEqual(config.DB_TYPE, "postgresql")

        with patch.dict(os.environ, {"BOT_TOKEN": "123:abc", "DATABASE_URL": "postgresql://u:p@h/db", "DB_TYPE": "sqlite"}, clear=False):
            importlib.reload(config)
            self.assertEqual(config.DB_TYPE, "sqlite")

        os.environ.pop("DATABASE_URL", None)
        os.environ.pop("DB_TYPE", None)
        importlib.reload(config)

    async def test_sqlite_pagination_search_touch_and_bigint_user_id(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            with patch.object(database, "DATABASE_NAME", db_path):
                mgr = database.DatabaseManager()
                mgr.db_type = "sqlite"
                await mgr.init_db()

                big_uid = 5702532679
                v1 = await mgr.add_video(
                    url="https://www.tiktok.com/@a/video/1",
                    user_id=big_uid,
                    username="alice",
                    file_id="vid_file_1",
                    title="<b>Alice</b>\n\nКотик играет",
                    media_type="video",
                )
                v2 = await mgr.add_video(
                    url="https://www.tiktok.com/@b/video/2",
                    user_id=big_uid,
                    username="bob",
                    file_id=None,  # без file_id не должно попадать в инлайн
                    title="Без кэша",
                    media_type="video",
                )
                v3 = await mgr.add_video(
                    url="https://www.tiktok.com/@c/video/3",
                    user_id=big_uid,
                    username="carol",
                    file_id="vid_file_3",
                    title="<b>Carol</b>\n\nСобачка бегает",
                    media_type="video",
                )
                self.assertIsNotNone(v1)
                self.assertIsNotNone(v2)
                self.assertIsNotNone(v3)

                page1 = await mgr.get_videos_page(limit=1, offset=0)
                page2 = await mgr.get_videos_page(limit=1, offset=1)
                self.assertEqual(len(page1), 1)
                self.assertEqual(len(page2), 1)
                self.assertNotEqual(page1[0]["video_id"], page2[0]["video_id"])

                search_res = await mgr.get_videos_page(limit=10, offset=0, search="котик")
                self.assertEqual(len(search_res), 1)
                self.assertEqual(search_res[0]["file_id"], "vid_file_1")

                await mgr.touch_video(v1)
                row = await mgr.get_video_by_id(v1)
                self.assertEqual(row["user_id"], big_uid)

    async def test_postgres_ddl_uses_bigint_and_fallback_to_sqlite(self):
        executed_sql = []

        class FakeConn:
            async def execute(self, sql, *args):
                executed_sql.append(sql)

        mgr = database.DatabaseManager()
        await mgr._create_postgres_tables(FakeConn())
        joined = "\n".join(executed_sql)
        self.assertIn("user_id BIGINT NOT NULL", joined)
        self.assertIn("ALTER TABLE videos ALTER COLUMN user_id TYPE BIGINT", joined)

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "fallback.db")
            with patch.object(database, "DATABASE_NAME", db_path), \
                 patch.object(database, "DATABASE_URL", "postgresql://bad:bad@127.0.0.1:1/bad"), \
                 patch.object(database, "HAS_ASPG", True), \
                 patch.object(database, "asyncpg") as fake_asyncpg:
                fake_asyncpg.create_pool = AsyncMock(side_effect=OSError("connection refused"))
                mgr2 = database.DatabaseManager()
                mgr2.db_type = "postgresql"
                await mgr2.init_db()
                self.assertEqual(mgr2.db_type, "sqlite")
                self.assertTrue(os.path.exists(db_path))


class UrlAndCaptionTests(unittest.TestCase):
    def test_normalize_url_sync(self):
        self.assertEqual(
            normalize_url_sync("https://www.youtube.com/watch?si=abc123&v=dQw4w9WgXcQ&t=42s"),
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        )
        self.assertEqual(
            normalize_url_sync("https://www.instagram.com/reel/ABC123/?igsh=xyz"),
            "https://www.instagram.com/reel/ABC123/",
        )
        self.assertEqual(
            normalize_url_sync("https://vxtiktok.com/@user/video/123?is_from_webapp=1"),
            "https://www.tiktok.com/@user/video/123",
        )
        self.assertEqual(
            normalize_url_sync("https://ddinstagram.com/p/XYZ/?utm_source=ig"),
            "https://www.instagram.com/p/XYZ/",
        )

    def test_inline_slideshow_caption_never_exceeds_1024(self):
        long_title = format_caption("Author", "", "A" * 1500, ["tag1", "tag2"])
        long_url = "https://www.tiktok.com/@very_long_username_here/photo/7717599206042586420?a=1&b=2"
        caption = build_inline_slideshow_caption(long_title, long_url)
        rendered = re.sub(r"<[^>]+>", "", caption).replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
        self.assertLessEqual(len(rendered), 1024)
        self.assertIn("&amp;", caption)
        self.assertIn("Смотреть полностью:", caption)

        # NULL / empty title
        self.assertIn("Смотреть полностью:", build_inline_slideshow_caption(None, "https://tiktok.com/@a/photo/1"))
        self.assertEqual(strip_html_tags(None), "Медиа")


class InlineAndGroupHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def test_inline_pagination_search_url_cache_and_bad_request_recovery(self):
        fake_videos = [
            {
                "video_id": i,
                "url": f"https://www.tiktok.com/@u/video/{i}",
                "file_id": f"fid_{i}",
                "title": f"<b>User {i}</b>\n\nЗаголовок {i}" if i % 2 == 0 else None,
                "media_type": "video",
            }
            for i in range(1, 26)
        ]

        # 1. Пустой запрос: 25 элементов -> next_offset="25"
        iq = MagicMock()
        iq.query = ""
        iq.offset = ""
        iq.chat_type = "supergroup"
        iq.answer = AsyncMock()

        with patch.object(database, "get_videos_page", new=AsyncMock(return_value=fake_videos)):
            await inline_handler.inline_query_handler(iq)

        iq.answer.assert_awaited_once()
        results, kwargs = iq.answer.call_args.args[0], iq.answer.call_args.kwargs
        self.assertEqual(len(results), 25)
        self.assertEqual(kwargs["next_offset"], "25")
        self.assertEqual(results[0].title, "Видеофайл")  # None title -> безопасный дефолт
        self.assertIn("User 2", results[1].title)

        # 2. Поиск по тексту
        iq_search = MagicMock()
        iq_search.query = "котики"
        iq_search.offset = "0"
        iq_search.chat_type = "group"
        iq_search.answer = AsyncMock()
        mock_page = AsyncMock(return_value=fake_videos[:2])
        with patch.object(database, "get_videos_page", new=mock_page):
            await inline_handler.inline_query_handler(iq_search)
        mock_page.assert_awaited_once_with(limit=25, offset=0, search="котики")

        # 3. URL с query-параметрами должен попасть в кэш после нормализации
        iq_url = MagicMock()
        iq_url.query = "https://www.tiktok.com/@u/video/2?is_from_webapp=1"
        iq_url.offset = ""
        iq_url.chat_type = "private"
        iq_url.answer = AsyncMock()
        with patch.object(database, "get_video_by_url", new=AsyncMock(side_effect=lambda u: fake_videos[1] if u == "https://www.tiktok.com/@u/video/2" else None)):
            await inline_handler.inline_query_handler(iq_url)
        res_url = iq_url.answer.call_args.args[0]
        self.assertEqual(len(res_url), 1)
        self.assertEqual(res_url[0].id, "vid_2")

        # 4. Cache miss в private-чате с другим человеком -> кнопка перехода в ЛС
        iq_miss_priv = MagicMock()
        iq_miss_priv.query = "https://www.tiktok.com/@u/video/999"
        iq_miss_priv.offset = ""
        iq_miss_priv.chat_type = "private"
        iq_miss_priv.answer = AsyncMock()
        with patch.object(database, "get_video_by_url", new=AsyncMock(return_value=None)), \
             patch.object(inline_handler, "resolve_url", new=AsyncMock(return_value="https://www.tiktok.com/@u/video/999")):
            await inline_handler.inline_query_handler(iq_miss_priv)
        self.assertEqual(iq_miss_priv.answer.call_args.args[0], [])
        self.assertIsNotNone(iq_miss_priv.answer.call_args.kwargs["button"])

        # 5. Ошибка TelegramBadRequest при answer не должна ронять хендлер
        iq_err = MagicMock()
        iq_err.query = ""
        iq_err.offset = ""
        iq_err.chat_type = "group"
        iq_err.answer = AsyncMock(side_effect=[
            TelegramBadRequest(method=AnswerInlineQuery(inline_query_id="1", results=[]), message="Bad Request: MEDIA_CAPTION_TOO_LONG"),
            None,
        ])
        with patch.object(database, "get_videos_page", new=AsyncMock(return_value=fake_videos[:3])):
            await inline_handler.inline_query_handler(iq_err)
        self.assertEqual(iq_err.answer.await_count, 2)

        # 6. chosen_inline_result обновляет created_at по vid_<id>
        chosen = MagicMock()
        chosen.result_id = "vid_42"
        chosen.query = ""
        with patch.object(database, "touch_video", new=AsyncMock()) as mock_touch:
            await inline_handler.chosen_inline_result_handler(chosen)
        mock_touch.assert_awaited_once_with(42)

    async def test_group_handler_caches_get_me_and_guards_none_user_and_topics(self):
        messages_handler._cached_bot_username = None
        bot = MagicMock()
        bot.id = 999
        bot.get_me = AsyncMock(return_value=types.SimpleNamespace(username="MyTestBot"))

        # Сообщение без from_user (анонимный админ / пост из канала) не падает
        anon_msg = MagicMock()
        anon_msg.from_user = None
        await messages_handler.handle_message(anon_msg, bot)
        bot.get_me.assert_not_awaited()

        # Два обычных сообщения в группе без упоминания -> get_me вызывается всего 1 раз!
        for txt in ("просто болтаем", "еще одно сообщение"):
            msg = MagicMock()
            msg.from_user = types.SimpleNamespace(id=123, username="u")
            msg.text = txt
            msg.caption = None
            msg.chat = types.SimpleNamespace(id=-1001, type="supergroup")
            msg.reply_to_message = None
            msg.via_bot = None
            await messages_handler.handle_message(msg, bot)
        self.assertEqual(bot.get_me.await_count, 1)

        # Проверка message_thread_id в супергруппах с темами при send_from_cache
        topic_msg = MagicMock()
        topic_msg.from_user = types.SimpleNamespace(id=123, username="u")
        topic_msg.chat = types.SimpleNamespace(id=-1001, type="supergroup")
        topic_msg.message_thread_id = 77
        status_msg = MagicMock()
        status_msg.delete = AsyncMock()
        bot.send_video = AsyncMock()

        with patch.object(database, "get_user_forward_chats", new=AsyncMock(return_value=[-1002])), \
             patch.object(database, "update_video_file_id", new=AsyncMock()):
            await messages_handler.send_from_cache(
                topic_msg,
                bot,
                "https://www.tiktok.com/@u/video/1",
                {"title": "test", "file_id": "fid_1", "media_type": "video"},
                status_msg,
            )

        self.assertEqual(bot.send_video.await_count, 2)
        first_call = bot.send_video.call_args_list[0]
        second_call = bot.send_video.call_args_list[1]
        self.assertEqual(first_call.kwargs.get("message_thread_id"), 77)
        self.assertNotIn("message_thread_id", second_call.kwargs)


class DownloaderAndCascadeTests(unittest.IsolatedAsyncioTestCase):
    def test_youtube_and_instagram_opts_avoid_deno_and_use_filesize_approx(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            yt = YoutubeDownloader(tmpdir)
            yt_opts = yt.get_ydl_opts()
            self.assertNotIn("deno", yt_opts["js_runtimes"])
            self.assertIn("node", yt_opts["js_runtimes"])
            self.assertIn("filesize_approx", yt_opts["format"])
            self.assertIn("avc1", yt_opts["format"])

            ig = InstagramDownloader(tmpdir)
            ig_opts = ig.get_ydl_opts()
            self.assertIn("filesize_approx", ig_opts["format"])

    async def test_proxy_healthcheck_caches_dead_tunnel_and_base_retries_direct(self):
        reset_proxy_health_cache()
        with patch("downloaders.base.requests.get", side_effect=OSError("timed out")) as mock_get:
            self.assertFalse(check_proxy_tunnel_alive("socks5h://127.0.0.1:1080"))
            # Повторный вызов берётся из кэша без сетевого запроса
            self.assertFalse(check_proxy_tunnel_alive("socks5h://127.0.0.1:1080"))
            self.assertEqual(mock_get.call_count, 1)

        with tempfile.TemporaryDirectory() as tmpdir:
            yt = YoutubeDownloader(tmpdir)
            proxies_used = []

            async def fake_subproc(payload, progress_callback=None, worker_timeout=180):
                proxies_used.append(payload.get("proxy_url"))
                if payload.get("proxy_url"):
                    return {"success": False, "error": "SocksHTTPSConnection timed out"}
                return {"success": True, "media_type": "video", "file_path": "/tmp/yt.mp4", "title": "ok"}

            with patch.object(BaseDownloader, "proxy_url", new_callable=unittest.mock.PropertyMock, return_value="socks5h://127.0.0.1:1080"), \
                 patch.object(BaseDownloader, "_run_ytdlp_subprocess", side_effect=fake_subproc):
                res = await yt.download("https://youtu.be/o9ntjeKnPus")
            self.assertTrue(res["success"])
            self.assertEqual(proxies_used, ["socks5h://127.0.0.1:1080", None])

    async def test_tiktok_video_3_stage_cascade(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dl = TiktokVideoDownloader(tmpdir)

            # Кейс 1: yt-dlp (включая внутренний ретрай напрямую) и HTML-парсер упали -> срабатывает TikWM (шаг 3)
            with patch.object(BaseDownloader, "download", new=AsyncMock(return_value={"success": False, "error": "curl: (28) timed out"})), \
                 patch.object(TiktokVideoDownloader, "_sync_html_fallback", return_value={"success": False, "error": "html fail"}) as m_html, \
                 patch.object(TiktokVideoDownloader, "_sync_tikwm_fallback", return_value={"success": True, "media_type": "video", "file_path": "/tmp/b.mp4"}) as m_tikwm:
                res2 = await dl.download("https://www.tiktok.com/@u/video/2")
            self.assertTrue(res2["success"])
            m_html.assert_called_once()
            m_tikwm.assert_called_once()

            # Кейс 2: ошибка > 50 МБ -> каскад останавливается сразу
            with patch.object(BaseDownloader, "download", new=AsyncMock(return_value={"success": False, "error": "Файл превышает лимит 50 МБ"})), \
                 patch.object(TiktokVideoDownloader, "_sync_html_fallback") as m_html_skip:
                res3 = await dl.download("https://www.tiktok.com/@u/video/3")
            self.assertFalse(res3["success"])
            m_html_skip.assert_not_called()

    def test_tiktok_html_parser_picks_h264_and_respects_50mb(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dl = TiktokVideoDownloader(tmpdir)
            html_doc = '''<html><script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">
            {"__DEFAULT_SCOPE__": {"webapp.video-detail": {"itemInfo": {"itemStruct": {
                "desc": "hello",
                "author": {"nickname": "Tester"},
                "video": {
                    "playAddr": "https://cdn.example/default.mp4",
                    "bitrateInfo": [
                        {"CodecType": "h265_hvc1", "PlayAddr": {"DataSize": 1000000, "UrlList": ["https://cdn.example/hevc.mp4"]}},
                        {"CodecType": "h264", "PlayAddr": {"DataSize": 99000000, "UrlList": ["https://cdn.example/too_big.mp4"]}},
                        {"CodecType": "h264", "PlayAddr": {"DataSize": 2000000, "UrlList": ["https://cdn.example/good_h264.mp4"]}}
                    ]
                }
            }}}}}
            </script></html>'''
            item = dl._parse_item_struct(html_doc)
            self.assertIsNotNone(item)
            urls = dl._pick_video_urls(item["video"])
            self.assertEqual(urls[0], "https://cdn.example/good_h264.mp4")
            self.assertNotIn("https://cdn.example/too_big.mp4", urls)


    async def test_base_downloader_subprocess_progress_result_and_cookie_cleanup(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cookie_src = os.path.join(tmpdir, "src_cookies.txt")
            with open(cookie_src, "w", encoding="utf-8") as f:
                f.write("# Netscape HTTP Cookie File\n")

            class StubDownloader(BaseDownloader):
                def get_ydl_opts(self) -> dict:
                    return {
                        "outtmpl": f"{self.download_dir}/%(id)s.%(ext)s",
                        "cookiefile": cookie_src,
                    }

            dl = StubDownloader(tmpdir)
            progress_events = []

            async def cb(percent, speed, eta):
                progress_events.append((percent, speed, eta))

            stub_code = (
                "import json, sys; "
                "payload = json.loads(sys.stdin.read()); "
                "assert payload['opts']['source_address'] == '0.0.0.0'; "
                "assert payload['opts']['cookiefile'] != " + repr(cookie_src) + "; "
                "print('__PROGRESS__:' + json.dumps({'percent': 55.0, 'speed': '1MiB/s', 'eta': '00:02'}), flush=True); "
                "print('WARNING:stub warning', file=sys.stderr, flush=True); "
                "print('__RESULT__:' + json.dumps({'success': True, 'media_type': 'video', 'file_path': '/tmp/x.mp4', 'title': 'stub'}), flush=True)"
            )

            real_exec = asyncio.create_subprocess_exec

            async def fake_exec(*args, **kwargs):
                return await real_exec(sys.executable, "-c", stub_code, stdin=kwargs["stdin"], stdout=kwargs["stdout"], stderr=kwargs["stderr"], env=kwargs["env"])

            with patch.object(BaseDownloader, "proxy_url", new_callable=unittest.mock.PropertyMock, return_value=None), \
                 patch("downloaders.base.asyncio.create_subprocess_exec", side_effect=fake_exec):
                res = await dl.download("https://example.com/v/1", progress_callback=cb)

            self.assertTrue(res["success"])
            self.assertEqual(progress_events, [(55.0, "1MiB/s", "00:02")])
            leftover_cookies = [n for n in os.listdir(tmpdir) if n.startswith("cookies_")]
            self.assertEqual(leftover_cookies, [])


class WebServerAndUpdaterTests(unittest.IsolatedAsyncioTestCase):
    async def test_web_server_validates_json_and_url(self):
        bad_json_req = MagicMock()
        bad_json_req.json = AsyncMock(side_effect=ValueError("bad json"))
        with patch.object(web_server, "cleanup_old_web_files"):
            resp = await web_server.api_download(bad_json_req)
        self.assertEqual(resp.status, 400)

        bad_url_req = MagicMock()
        bad_url_req.json = AsyncMock(return_value={"url": "not-a-url"})
        with patch.object(web_server, "cleanup_old_web_files"):
            resp2 = await web_server.api_download(bad_url_req)
        self.assertEqual(resp2.status, 400)

    async def test_ytdlp_updater_skips_when_up_to_date(self):
        self.assertEqual(normalize_version_tuple("2026.12.06"), normalize_version_tuple("2026.12.6"))
        ver = get_installed_ytdlp_version()
        self.assertNotEqual(ver, "")
        with patch("utils.ytdlp_updater.fetch_latest_pypi_version", new=AsyncMock(return_value="2026.12.6")), \
             patch("utils.ytdlp_updater.get_installed_ytdlp_version", return_value="2026.12.06"):
            updated, msg = await check_and_update_ytdlp(force=False)
        self.assertFalse(updated)
        self.assertIn("2026.12.06", msg)


if __name__ == "__main__":
    unittest.main(verbosity=2)
