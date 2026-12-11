import os
import logging
from dotenv import load_dotenv

load_dotenv()

# Logging configuration
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger("tiktok_bot")

BOT_TOKEN = os.getenv('BOT_TOKEN')
if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN не найден! Проверьте файл .env")

SERVER_URL = os.getenv('SERVER_URL', 'http://localhost:8080')
DOWNLOAD_DIR = os.getenv('DOWNLOAD_DIR', 'downloads_main')
DATABASE_DIR = os.getenv('DATABASE_DIR', '').strip()
_raw_db_name = os.getenv('DATABASE_NAME', 'bot_data.db')
if DATABASE_DIR and not os.path.isabs(_raw_db_name):
    os.makedirs(DATABASE_DIR, exist_ok=True)
    DATABASE_NAME = os.path.join(DATABASE_DIR, _raw_db_name)
else:
    DATABASE_NAME = _raw_db_name

DATABASE_URL = os.getenv('DATABASE_URL')
_raw_db_type = os.getenv('DB_TYPE', '').strip().lower()
if _raw_db_type:
    DB_TYPE = _raw_db_type
elif DATABASE_URL:
    DB_TYPE = 'postgresql'
else:
    DB_TYPE = 'sqlite'

PORT = int(os.getenv('PORT', 8080))
ADMIN_ID = int(os.getenv('ADMIN_ID', 0))
YTDLP_AUTO_UPDATE_HOURS = int(os.getenv('YTDLP_AUTO_UPDATE_HOURS', '24'))

# Ensure download directory exists
os.makedirs(DOWNLOAD_DIR, exist_ok=True)
