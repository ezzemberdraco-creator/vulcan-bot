"""
Бот: новые письма (Wiadomości) из eduVULCAN -> перевод PL->RU -> Telegram-группа/канал.

Режимы запуска:
  python bot.py              - работать постоянно (проверка каждые N минут)
  python bot.py --once       - одна проверка и выход
  python bot.py --find-chat  - показать ID чатов, где есть бот (для TELEGRAM_CHAT_ID)
  python bot.py --test       - отправить тестовое сообщение в Telegram
  python bot.py --dump       - показать, как выглядят данные писем (для отладки)
"""

import asyncio
import hashlib
import html
import json
import logging
import os
import re
import sys
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

import httpx
from dotenv import load_dotenv
from deep_translator import GoogleTranslator

load_dotenv()

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
INTERVAL_MIN = int(os.getenv("CHECK_INTERVAL_MINUTES", "5"))
FIRST_RUN_SEND = int(os.getenv("FIRST_RUN_SEND", "3"))
SESSION_FILE = os.getenv("SESSION_FILE", "debug_output/session.json")
SEEN_FILE = Path(os.getenv("SEEN_FILE", "seen.json"))
SEND_ORIGINAL = os.getenv("SEND_ORIGINAL", "1") == "1"

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
TG_LIMIT = 4000

# Чужие библиотеки пишут в журнал только предупреждения (журнал GitHub может быть публичным)
logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("vulcan-bot")
log.setLevel(logging.INFO)


# ---------- Вспомогательное ----------

def pick(obj, *names, default=None):
    """Достаёт поле по одному из возможных имён (поддерживает 'a.b' и dict/объекты)."""
    for name in names:
        cur = obj
        for part in name.split("."):
            if cur is None:
                break
            cur = cur.get(part) if isinstance(cur, dict) else getattr(cur, part, None)
        if cur not in (None, "", [], {}):
            return cur
    return default


def html_to_text(s: str) -> str:
    if not s:
        return ""
    s = str(s)
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = re.sub(r"(?i)</(p|div|li|tr|h\d)>", "\n", s)
    s = re.sub(r"(?i)<li[^>]*>", "• ", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s).replace("\xa0", " ")
    s = re.sub(r"[ \t]+\n", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def normalize(msg) -> dict:
    """Приводит письмо из библиотеки eduvulcan-api (класс Message) к единому виду."""
    sender = pick(msg, "sender_name", "raw.Sender.Name", "sender.name", "sender")
    if sender is not None and not isinstance(sender, str):
        sender = pick(sender, "name", "Name") or str(sender)

    date = pick(msg, "raw.SentAt.DateDisplay", "raw.DateSent.DateDisplay")
    time_ = pick(msg, "raw.SentAt.Time", "raw.DateSent.Time")
    if date and time_:
        date = f"{date} {str(time_)[:5]}"
    if date is None:
        d = pick(msg, "sent_at", "date")
        if isinstance(d, datetime):
            date = d.strftime("%d.%m.%Y %H:%M")
        elif d and not str(d).startswith("{"):
            date = str(d).replace("T", " ")[:16]

    subject = pick(msg, "subject", "raw.Subject") or "(без темы)"
    content = pick(msg, "content", "raw.Content") or ""
    attachments = pick(msg, "attachments", "raw.Attachments") or []
    mid = pick(msg, "global_key", "id", "raw.GlobalKey", "raw.Id")
    if mid is None:
        mid = hashlib.sha1(f"{subject}|{date}|{sender}".encode()).hexdigest()

    sort_key = pick(msg, "raw.SentAt.Timestamp", "raw.DateSent.Timestamp")
    if not isinstance(sort_key, (int, float)):
        raw_id = str(pick(msg, "id", "raw.Id", default=""))
        sort_key = int(raw_id) if raw_id.isdigit() else None
    return {
        "id": str(mid),
        "subject": html_to_text(subject),
        "content": html_to_text(content),
        "sender": str(sender or "неизвестно"),
        "date": str(date or ""),
        "attachments": attachments,
        "sort_key": sort_key,
        "withdrawn": bool(pick(msg, "withdrawn", default=False)),
    }


def load_seen() -> set:
    if SEEN_FILE.exists():
        try:
            return set(json.loads(SEEN_FILE.read_text(encoding="utf-8")))
        except Exception:
            log.warning("Не удалось прочитать %s, начинаю заново", SEEN_FILE)
    return set()


def save_seen(seen: set) -> None:
    SEEN_FILE.write_text(json.dumps(sorted(seen), ensure_ascii=False), encoding="utf-8")


# ---------- Перевод ----------

def _chunks(text: str, size: int = 4500):
    parts, cur = [], ""
    for para in text.split("\n"):
        while len(para) > size:
            parts.append(para[:size])
            para = para[size:]
        if len(cur) + len(para) + 1 > size:
            parts.append(cur)
            cur = para
        else:
            cur = f"{cur}\n{para}" if cur else para
    if cur:
        parts.append(cur)
    return parts


def _tr_google_api(text: str) -> str:
    """Перевод через открытый адрес Google Translate (работает и с серверов)."""
    r = httpx.get(
        "https://translate.googleapis.com/translate_a/single",
        params={"client": "gtx", "sl": "pl", "tl": "ru", "dt": "t", "q": text},
        timeout=20,
    )
    r.raise_for_status()
    data = r.json()
    out = "".join(part[0] for part in (data[0] or []) if part and part[0])
    if not out.strip():
        raise ValueError("пустой ответ")
    return out


def _tr_deep_google(text: str) -> str:
    return GoogleTranslator(source="pl", target="ru").translate(text) or ""


def _tr_mymemory(text: str) -> str:
    from deep_translator import MyMemoryTranslator
    tr = MyMemoryTranslator(source="pl-PL", target="ru-RU")
    return "\n".join(tr.translate(c) or c for c in _chunks(text, 450))


TRANSLATORS = [("google-api", _tr_google_api), ("google", _tr_deep_google), ("mymemory", _tr_mymemory)]
LAST_TRANSLATOR = {"name": None}


def translate_sync(text: str) -> str:
    if not text.strip():
        return text
    parts = []
    for chunk in _chunks(text, 1800):
        last_err = None
        for name, fn in TRANSLATORS:
            try:
                res = fn(chunk)
                if res and res.strip():
                    parts.append(res)
                    LAST_TRANSLATOR["name"] = name
                    break
            except Exception as e:  # пробуем следующий переводчик
                last_err = f"{name}: {type(e).__name__}"
        else:
            raise RuntimeError(f"все переводчики не сработали ({last_err})")
    return "\n".join(parts)


async def translate(text: str) -> str:
    try:
        return await asyncio.to_thread(translate_sync, text)
    except Exception as e:
        log.error("Ошибка перевода: %s", e)  # без текста письма
        return f"[перевод не удался, оригинал]\n{text}"


# ---------- Telegram ----------

def split_plain(text: str, size: int) -> list[str]:
    """Режет обычный (не HTML) текст на куски по абзацам/строкам."""
    lines = []
    piece = max(100, size - 300)  # оставляем место, чтобы короткие строки (тема) слипались с текстом
    for line in text.split("\n"):
        while len(line) > piece:
            cut = line.rfind(" ", 0, piece)
            cut = cut if cut > piece // 2 else piece
            lines.append(line[:cut])
            line = line[cut:].lstrip()
        lines.append(line)
    parts, cur = [], ""
    for line in lines:
        if cur and len(cur) + len(line) + 1 > size:
            parts.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        parts.append(cur)
    return parts or [""]


async def tg_send_one(http: httpx.AsyncClient, text: str, reply_to: int | None = None) -> int | None:
    payload = {
        "chat_id": CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_to:
        payload["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    r = await http.post(f"{TG_API}/sendMessage", json=payload)
    if r.status_code != 200:
        log.warning("HTML не принят (%s), отправляю без форматирования", r.text[:200])
        payload.pop("parse_mode")
        payload["text"] = html.unescape(re.sub(r"<[^>]+>", "", text))
        r = await http.post(f"{TG_API}/sendMessage", json=payload)
        if r.status_code != 200:
            log.error("Telegram ошибка: %s", r.text)
            return None
    await asyncio.sleep(1)
    return r.json()["result"]["message_id"]


async def tg_send(http: httpx.AsyncClient, text: str) -> None:
    """Простая отправка HTML-текста (для теста)."""
    await tg_send_one(http, text)


async def send_letter(http: httpx.AsyncClient, m: dict, subj_ru: str, body_ru: str, child: str | None) -> None:
    """
    Перевод + польский оригинал в ОДНОМ сообщении: оригинал лежит внизу
    в свёрнутом блоке, который раскрывается нажатием.
    Если письмо слишком длинное для одного сообщения Telegram (лимит 4096),
    перевод идёт частями, а оригинал - свёрнутыми блоками ответом на первое сообщение.
    """
    e = html.escape
    header = build_header(m, subj_ru, child)
    body = body_ru or ""
    footer = ""
    if m["attachments"]:
        footer = f"\n\n📎 Вложений: {len(m['attachments'])} (открыть в приложении eduVULCAN)"

    orig_plain = f"{m['subject']}\n\n{m['content']}".strip() if SEND_ORIGINAL else ""
    orig_title = "\n\n🇵🇱 <b>Оригинал на польском</b> (нажмите, чтобы развернуть):\n"

    # 1) Пытаемся уместить всё в одно сообщение
    body_html = e(body) if body else "<i>(письмо без текста)</i>"
    single = header + body_html + footer
    if orig_plain:
        single += orig_title + f"<blockquote expandable>{e(orig_plain)}</blockquote>"
    if len(single) <= TG_LIMIT:
        await tg_send_one(http, single)
        return

    # 2) Длинное письмо: перевод частями
    first_id = None
    budget_first = TG_LIMIT - len(header) - 50
    body_parts = split_plain(body, 3500) if body else [""]
    # первый кусок должен влезть вместе с шапкой
    if len(e(body_parts[0])) > budget_first:
        body_parts = split_plain(body, max(500, budget_first // 2))
    for i, part in enumerate(body_parts):
        text = (header if i == 0 else "") + (e(part) if part else "<i>(письмо без текста)</i>")
        if i == len(body_parts) - 1:
            text += footer
        if i > 0:
            text = f"<i>(продолжение {i + 1}/{len(body_parts)})</i>\n" + text
        mid = await tg_send_one(http, text, reply_to=first_id)
        first_id = first_id or mid

    # 3) Оригинал - свёрнутыми блоками ответом на первое сообщение
    if orig_plain:
        chunks = split_plain(orig_plain, 3000)
        for i, chunk in enumerate(chunks):
            title = "🇵🇱 <b>Оригинал на польском</b>"
            if len(chunks) > 1:
                title += f" ({i + 1}/{len(chunks)})"
            title += " (нажмите, чтобы развернуть):\n"
            await tg_send_one(http, title + f"<blockquote expandable>{e(chunk)}</blockquote>", reply_to=first_id)


def build_header(m: dict, subj_ru: str, child: str | None) -> str:
    e = html.escape
    lines = ["📩 <b>Новое письмо из eduVULCAN</b>"]
    if child:
        lines.append(f"👧 Ребёнок: {e(child)}")
    lines.append(f"👤 От: {e(m['sender'])}")
    if m["date"]:
        lines.append(f"📅 {e(m['date'])}")
    lines.append(f"📌 <b>{e(subj_ru)}</b>")
    lines.append("")
    return "\n".join(lines) + "\n"


# ---------- eduVULCAN ----------

@asynccontextmanager
async def vulcan_client():
    """Открывает клиент eduVULCAN и гарантированно закрывает его после работы."""
    from eduvulcan import EduVulcanClient, JsonFileStorage
    client = EduVulcanClient(storage=JsonFileStorage(SESSION_FILE))
    try:
        yield client
    finally:
        await client.close()


async def fetch_messages(client, pupil_id):
    from eduvulcan import MessageFolder
    res = await client.get_messages(pupil_id, folder=MessageFolder.RECEIVED)
    return list(res or [])


def order_oldest_first(items: list[dict]) -> list[dict]:
    keys = [m["sort_key"] for m in items]
    if keys and all(isinstance(k, (int, float)) for k in keys):
        return sorted(items, key=lambda m: m["sort_key"])
    return list(reversed(items))  # обычно API отдаёт новые первыми


async def check_once(client, http, seen: set) -> None:
    first_run = not SEEN_FILE.exists()
    students = await client.get_students()
    many = len(students) > 1
    for st in students:
        pid = st.pupil_id
        child = None
        if many:
            child = " ".join(x for x in (pick(st, "first_name"), pick(st, "last_name")) if x) or str(pid)
        try:
            raw = await fetch_messages(client, pid)
        except Exception as e:
            if "PREMIUM" in str(e).upper():
                log.error("Для писем нужен расширенный доступ eduVULCAN (платный). Ошибка: %s", e)
            else:
                log.error("Не удалось получить письма (ученик %s): %s", pid, e)
            continue

        msgs = order_oldest_first([normalize(m) for m in raw])
        new = [m for m in msgs if f"{pid}:{m['id']}" not in seen and not m["withdrawn"]]

        if first_run:
            to_send = new[-FIRST_RUN_SEND:] if FIRST_RUN_SEND > 0 else []
            for m in new:
                seen.add(f"{pid}:{m['id']}")
            log.info("Первый запуск: найдено %d писем, отправлю последние %d", len(new), len(to_send))
        else:
            to_send = new

        for m in to_send:
            subj_ru = await translate(m["subject"])
            body_ru = await translate(m["content"])
            await send_letter(http, m, subj_ru, body_ru, child)
            seen.add(f"{pid}:{m['id']}")
            save_seen(seen)
            log.info("Отправлено новое письмо")  # тему не пишем: журнал может быть публичным
    save_seen(seen)


# ---------- Режимы ----------

async def run_loop():
    seen = load_seen()
    async with httpx.AsyncClient(timeout=30) as http:
        while True:
            try:
                async with vulcan_client() as client:
                    await check_once(client, http, seen)
            except Exception as e:
                log.exception("Ошибка проверки: %s", e)
            await asyncio.sleep(INTERVAL_MIN * 60)


async def run_once():
    seen = load_seen()
    async with httpx.AsyncClient(timeout=30) as http, vulcan_client() as client:
        await check_once(client, http, seen)


async def find_chat():
    async with httpx.AsyncClient(timeout=30) as http:
        r = await http.get(f"{TG_API}/getUpdates")
        data = r.json()
    chats = {}
    for u in data.get("result", []):
        for key in ("message", "channel_post", "my_chat_member", "edited_message"):
            chat = (u.get(key) or {}).get("chat")
            if chat:
                chats[chat["id"]] = chat.get("title") or chat.get("username") or chat.get("first_name")
    if not chats:
        print("Чатов не найдено. Напиши любое сообщение в группу/канал, где есть бот, и запусти снова.")
    for cid, title in chats.items():
        print(f"{cid}  ->  {title}")


async def test_tg():
    sample = "Dzień dobry, jutro o 17:00 odbędzie się zebranie rodziców w sali 12."
    try:
        ru = await asyncio.to_thread(translate_sync, sample)
        tr_line = f"✅ Перевод работает (переводчик: {LAST_TRANSLATOR['name']}):\n🇵🇱 {sample}\n🇷🇺 {ru}"
    except Exception as e:
        tr_line = f"❌ Перевод не работает: {e}"
    print(tr_line.split("\n")[0])
    async with httpx.AsyncClient(timeout=30) as http:
        await tg_send(http, html.escape(
            "✅ Бот подключён. Сюда будут приходить письма из eduVULCAN на русском.\n\n" + tr_line))
    print("Отправлено. Проверь Telegram.")


async def dump():
    async with vulcan_client() as client:
        students = await client.get_students()
        for st in students:
            print("УЧЕНИК:", getattr(st, "__dict__", st))
            msgs = await fetch_messages(client, st.pupil_id)
            print(f"Писем: {len(msgs)}")
            if msgs:
                m = msgs[0]
                print("ПЕРВОЕ ПИСЬМО (сырые данные):", getattr(m, "__dict__", m))
                print("КАК БОТ ЕГО ПОНЯЛ:", normalize(m))


def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if arg not in ("--dump",) and not BOT_TOKEN:
        sys.exit("Нет TELEGRAM_BOT_TOKEN в файле .env")
    if arg in ("", "--once", "--test") and not CHAT_ID:
        sys.exit("Нет TELEGRAM_CHAT_ID в файле .env (узнай его: python bot.py --find-chat)")
    mode = {
        "": run_loop, "--once": run_once, "--find-chat": find_chat,
        "--test": test_tg, "--dump": dump,
    }.get(arg)
    if not mode:
        sys.exit(__doc__)
    asyncio.run(mode())


if __name__ == "__main__":
    main()
