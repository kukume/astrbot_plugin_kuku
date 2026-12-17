"""插件运行数据统一保存到 AstrBot 的数据目录。"""

from pathlib import Path

from astrbot.core.utils.astrbot_path import get_astrbot_data_path

DATA_DIR = Path(get_astrbot_data_path()) / "plugin_data" / "astrbot_plugin_kuku"
TMP_DIR = DATA_DIR / "tmp"
CACHE_DIR = DATA_DIR / "cache"


def ensure_data_dirs() -> None:
    for path in (TMP_DIR, CACHE_DIR):
        path.mkdir(parents=True, exist_ok=True)
