import os
from .base import BaseDownloader

os.environ.setdefault("NODE_OPTIONS", "--max-old-space-size=64")


class YoutubeDownloader(BaseDownloader):
    def get_ydl_opts(self) -> dict:
        opts = {
            'outtmpl': f'{self.download_dir}/%(id)s.%(ext)s',
            'quiet': False,
            'merge_output_format': 'mp4',
            # Предпочитаем H.264 (avc1) + AAC (mp4a) для чистого remux без перекодирования
            # и учитываем filesize_approx, т.к. у DASH-форматов YouTube часто нет точного filesize
            'format': (
                'bestvideo[vcodec^=avc1][height<=1080][filesize<40M]+bestaudio[acodec^=mp4a][filesize<8M]/'
                'bestvideo[vcodec^=avc1][height<=1080][filesize_approx<40M]+bestaudio[acodec^=mp4a][filesize_approx<8M]/'
                'bestvideo[vcodec^=avc1][height<=720][filesize<40M]+bestaudio[acodec^=mp4a][filesize<8M]/'
                'bestvideo[vcodec^=avc1][height<=720][filesize_approx<40M]+bestaudio[acodec^=mp4a][filesize_approx<8M]/'
                'bestvideo[height<=720][filesize<40M]+bestaudio[filesize<8M]/'
                'bestvideo[height<=720][filesize_approx<40M]+bestaudio[filesize_approx<8M]/'
                'best[ext=mp4][filesize<48M]/'
                'best[ext=mp4][filesize_approx<48M]/'
                'best[height<=720][filesize<48M]/'
                'best[height<=480]/best'
            ),
            'js_runtimes': {'node': {}},
        }

        for cookie_path in ['/etc/secrets/cookies.txt', 'cookies.txt']:
            if os.path.exists(cookie_path) and os.path.getsize(cookie_path) > 0:
                opts['cookiefile'] = cookie_path
                break

        return opts
