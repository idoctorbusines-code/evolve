"""Общие пути и настройки Evolve AI."""
import os
import sys

if getattr(sys, "frozen", False):          # запущено как .exe (PyInstaller)
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DATA_DIR = os.environ.get("EVOLVE_DATA") or os.path.join(BASE_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "brain.db")
WEB_DIR = os.path.join(BASE_DIR, "web")
LOG_PATH = os.path.join(DATA_DIR, "server.log")

HOST = "127.0.0.1"
PORT = 8765
PORT2 = 80            # второй порт, чтобы домен открывался без :порта (http://evolve.local)
DOMAIN = "evolve.local"   # локальный «домен» ИИ (через файл hosts → 127.0.0.1)

DEFAULT_SETTINGS = {
    "bot_name": "Evolve",
    "learn_interval_min": "30",     # как часто сам учится (минуты)
    "internet_enabled": "1",        # 1 = можно ходить в интернет
    "wiki_lang": "ru",              # язык Википедии
    "min_confidence": "0.35",       # ниже этого порога ИИ говорит «не знаю»
    "topics_per_cycle": "8",        # сколько вопросов/тем изучать за цикл (учимся усерднее)
    "explore_random": "1",          # изучать случайные статьи, если очередь пустая
    "knowledge_version": "0",       # служебное: меняется после обучения
    "last_learn_at": "0",           # служебное: время последнего цикла
}
