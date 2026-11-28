"""«Вечная память» для облака: мозг (brain.db) сохраняется в бесплатный приватный
датасет Hugging Face и возвращается при старте. Так ИИ помнит выученное даже после
перезапуска сервера (на бесплатном Render диск временный).

Включается, только если заданы переменные окружения:
  HF_TOKEN       — токен Hugging Face (тип Write)
  EVOLVE_MEMORY  — (необязательно) ник/имя-датасета; по умолчанию <твой_ник>/evolve-memory

Локально (без HF_TOKEN) ничего не делает — обычная работа с файлом на диске.
"""
import os
import shutil
import sqlite3
import threading
import time

try:
    from huggingface_hub import HfApi, hf_hub_download
    HAVE_HF = True
except ImportError:
    HAVE_HF = False

TOKEN = os.environ.get("HF_TOKEN")
REPO_ENV = os.environ.get("EVOLVE_MEMORY", "").strip()
FILENAME = "brain.db"
_api = None
_repo = None
_lock = threading.Lock()


def enabled():
    return HAVE_HF and bool(TOKEN)


def _setup():
    global _api, _repo
    if _api is None:
        _api = HfApi(token=TOKEN)
        who = _api.whoami()["name"]
        _repo = REPO_ENV or f"{who}/evolve-memory"
        _api.create_repo(_repo, repo_type="dataset", private=True, exist_ok=True)
    return _repo


def restore(db_path):
    """Скачать сохранённую память перед стартом. True — что-то вернули."""
    if not enabled():
        return False
    try:
        repo = _setup()
        local = hf_hub_download(repo_id=repo, filename=FILENAME, repo_type="dataset", token=TOKEN)
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        shutil.copyfile(local, db_path)
        for ext in ("-wal", "-shm"):  # убрать несогласованные хвосты от прошлого запуска
            try:
                os.remove(db_path + ext)
            except OSError:
                pass
        print(f"[persist] память загружена из {repo}", flush=True)
        return True
    except Exception as e:
        print(f"[persist] нечего восстанавливать ({type(e).__name__})", flush=True)
        return False


def backup(db_path):
    """Сохранить текущий мозг в датасет (целостный снимок через VACUUM INTO)."""
    if not enabled() or not os.path.exists(db_path):
        return False
    with _lock:
        snap = db_path + ".snap"
        try:
            repo = _setup()
            if os.path.exists(snap):
                os.remove(snap)
            con = sqlite3.connect(db_path, timeout=60)
            con.execute("VACUUM INTO ?", (snap,))
            con.close()
            _api.upload_file(path_or_fileobj=snap, path_in_repo=FILENAME, repo_id=repo,
                             repo_type="dataset", commit_message="memory backup")
            print(f"[persist] память сохранена в {repo}", flush=True)
            return True
        except Exception as e:
            print(f"[persist] ошибка сохранения: {e}", flush=True)
            return False
        finally:
            try:
                os.remove(snap)
            except OSError:
                pass


def start_autobackup(db_path, minutes=20):
    """Фоновое сохранение раз в N минут (на случай засыпания сервера)."""
    if not enabled():
        return

    def loop():
        while True:
            time.sleep(minutes * 60)
            backup(db_path)

    threading.Thread(target=loop, daemon=True).start()
    print(f"[persist] автосохранение памяти каждые {minutes} мин включено", flush=True)
