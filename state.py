"""
Хранение состояния бота между запусками GitHub Actions.

Доступ к eduVULCAN (debug_output/session.json) и список отправленных писем (seen.json)
хранятся в репозитории в ЗАШИФРОВАННОМ файле state.enc. Ключ шифрования — секрет STATE_KEY,
он есть только в настройках GitHub (Secrets) и никогда не попадает в репозиторий.

  python state.py unpack   - расшифровать state.enc в файлы
  python state.py pack     - зашифровать файлы обратно в state.enc (только если что-то изменилось)
"""

import base64
import json
import os
import sys
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

STATE_FILE = Path("state.enc")
FILES = [Path("debug_output/session.json"), Path("seen.json")]


def fernet() -> Fernet:
    secret = os.getenv("STATE_KEY", "")
    if len(secret) < 20:
        sys.exit("Секрет STATE_KEY не задан или короче 20 символов. См. инструкцию, шаг 4.")
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=b"vulcan-bot-state-v1", iterations=390_000)
    return Fernet(base64.urlsafe_b64encode(kdf.derive(secret.encode())))


def read_state(f: Fernet) -> dict:
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(f.decrypt(STATE_FILE.read_bytes()))
    except InvalidToken:
        sys.exit("Не удалось расшифровать state.enc: секрет STATE_KEY не совпадает с тем, что был при подключении.")


def unpack() -> None:
    f = fernet()
    if not STATE_FILE.exists():
        sys.exit("Нет файла state.enc. Сначала запустите действие «1 - Подключить eduVULCAN».")
    data = read_state(f)
    for name, b64 in data.items():
        p = Path(name)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(base64.b64decode(b64))
    print("Состояние восстановлено.")


def pack() -> None:
    f = fernet()
    new = {str(p): base64.b64encode(p.read_bytes()).decode() for p in FILES if p.exists()}
    if not new:
        print("Нечего сохранять.")
        return
    old = read_state(f)
    merged = {**old, **new}
    if merged == old:
        print("Состояние не изменилось.")
        return
    STATE_FILE.write_bytes(f.encrypt(json.dumps(merged, sort_keys=True).encode()))
    print("Состояние сохранено.")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    {"unpack": unpack, "pack": pack}.get(cmd, lambda: sys.exit(__doc__))()
