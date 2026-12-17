"""
Телеграм-бот: база отзывов (скрин + текст + ссылка).

Токен берётся из переменной окружения BOT_TOKEN.
Запуск: python main.py
"""
import asyncio
import io
import logging
import os
import re
import shutil
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher

import aiohttp
import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    KeyboardButton,
    LinkPreviewOptions,
    Message,
    ReplyKeyboardMarkup,
)

try:
    import ya_reviews  # проверка по ссылкам (нужен playwright)
except ImportError:
    ya_reviews = None

TOKEN = os.getenv("BOT_TOKEN", "")
OCR_API_KEY = os.getenv("OCR_API_KEY", "")  # бесплатный ключ ocr.space (для «🔍 Проверить скрин»)

# ---------- где лежит база ----------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_data_dir = os.path.join(BASE_DIR, "data")
if os.getenv("DB_PATH"):
    DB_PATH = os.getenv("DB_PATH")
elif os.path.isdir(_data_dir):
    DB_PATH = os.path.join(_data_dir, "reviews.db")
    _old = os.path.join(BASE_DIR, "reviews.db")
    if os.path.exists(_old) and not os.path.exists(DB_PATH):
        shutil.copy2(_old, DB_PATH)
else:
    DB_PATH = os.path.join(BASE_DIR, "reviews.db")
os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)

URL_RE = re.compile(r"https?://\S+")
MATCH_THRESHOLD = 0.90   # насколько текст должен совпасть, чтобы считать отзыв найденным
ADD_TTL = 900            # режим добавления сам выключается через 15 минут
BATCH_WAIT = 2.0         # ждём 2.0 сек тишины после последнего сообщения в пачке

BTN_PASSED = "✅ Пройденные"
BTN_RESET = "🔄 Сбросить пройденные"
BTN_UNPASS = "↩️ Убрать из пройденных"
BTN_REPORT = "📊 Отчёт"
BTN_LINK = "🔗 Заменить ссылку"
BTN_SCAN = "🔍 Проверить скрин"
BTN_WEB = "🌐 Проверить по ссылкам"
OCR_MAX_BYTES = 1_000_000  # лимит бесплатного OCR.space
BTN_ADD = "➕ Добавить"
BTN_CANCEL = "❌ Отмена"

router = Router()
ADD: dict[int, dict] = {}              # user_id -> то, что уже прислали для нового отзыва
BULK_ADD: set[int] = set()             # user_id -> режим массовой заливки текстов без фото и ссылки
PENDING_TEXT: dict[tuple, str] = {}    # (chat_id, message_id) -> ненайденный текст
REPL: dict[int, dict] = {}             # user_id -> какую ссылку меняем
REPL_LISTS: dict[int, list] = {}       # user_id -> список ссылок, показанный кнопками
CHECK: dict[int, dict] = {}            # user_id -> режим «проверить скрин»
WEB: dict[int, dict] = {}              # user_id -> режим «проверить по ссылкам»
WEB_LOCK = asyncio.Lock()              # один браузер за раз
MSK = timezone(timedelta(hours=3))
PENDING_OVERWRITE: dict[int, dict] = {}  # токен -> {"rid": id старой записи, "data": новые данные}
_ow_counter = 0

USER_LOCKS: dict[int, asyncio.Lock] = {}
BATCH_BUFFERS: dict[int, dict] = {}


def get_user_lock(uid: int) -> asyncio.Lock:
    lock = USER_LOCKS.get(uid)
    if lock is None:
        lock = asyncio.Lock()
        USER_LOCKS[uid] = lock
    return lock


def kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_PASSED), KeyboardButton(text=BTN_REPORT)],
            [KeyboardButton(text=BTN_UNPASS), KeyboardButton(text=BTN_LINK)],
            [KeyboardButton(text=BTN_WEB)],
            [KeyboardButton(text=BTN_SCAN), KeyboardButton(text=BTN_RESET)],
            [KeyboardButton(text=BTN_ADD), KeyboardButton(text=BTN_CANCEL)],
        ],
        resize_keyboard=True,
    )


# ---------- вспомогательное ----------

def norm(s: str) -> str:
    s = (s or "").lower().replace("ё", "е")
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def similarity(a: str, b: str) -> float:
    if a == b:
        return 1.0
    sm = SequenceMatcher(None, a, b, autojunk=False)
    if sm.real_quick_ratio() < MATCH_THRESHOLD or sm.quick_ratio() < MATCH_THRESHOLD:
        return 0.0
    return sm.ratio()


def extract_link(message: Message):
    """Ссылка из сообщения: видимая или спрятанная под словом."""
    raw = message.text or message.caption or ""
    ents = list(message.entities or []) + list(message.caption_entities or [])
    for e in ents:
        if e.type == "text_link" and e.url:
            return e.url
        if e.type == "url":
            return e.extract_from(raw)
    m = URL_RE.search(raw)
    return m.group(0) if m else None


def valid_db(path: str) -> bool:
    try:
        con = sqlite3.connect(path)
        con.execute("SELECT COUNT(*) FROM reviews").fetchone()
        con.close()
        return True
    except Exception:
        return False


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """CREATE TABLE IF NOT EXISTS reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                text TEXT NOT NULL,
                text_norm TEXT NOT NULL,
                photo TEXT NOT NULL,
                link TEXT NOT NULL,
                created TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                passed INTEGER NOT NULL DEFAULT 0,
                passed_at TIMESTAMP,
                was_passed INTEGER NOT NULL DEFAULT 0
            )"""
        )
        cur = await db.execute("PRAGMA table_info(reviews)")
        cols = [r[1] for r in await cur.fetchall()]
        if "passed" not in cols:
            await db.execute("ALTER TABLE reviews ADD COLUMN passed INTEGER NOT NULL DEFAULT 0")
        if "passed_at" not in cols:
            await db.execute("ALTER TABLE reviews ADD COLUMN passed_at TIMESTAMP")
        if "was_passed" not in cols:
            await db.execute("ALTER TABLE reviews ADD COLUMN was_passed INTEGER NOT NULL DEFAULT 0")
            await db.execute("UPDATE reviews SET was_passed = 1 WHERE passed = 1")
        await db.commit()


async def passed_groups() -> list:
    """[(ссылка, сколько пройденных отзывов)] в порядке прохождения."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT link FROM reviews WHERE passed = 1 ORDER BY passed_at, id")
        rows = await cur.fetchall()
    groups: dict[str, int] = {}
    for (link,) in rows:
        groups[link] = groups.get(link, 0) + 1
    return list(groups.items())


def get_repl(uid: int):
    d = REPL.get(uid)
    if d and time.time() - d["_t"] > ADD_TTL:
        REPL.pop(uid, None)
        return None
    return d


def get_check(uid: int):
    d = CHECK.get(uid)
    if d and time.time() - d["_t"] > ADD_TTL:
        CHECK.pop(uid, None)
        return None
    return d


async def count_reviews() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COUNT(*) FROM reviews")
        (n,) = await cur.fetchone()
    return n


# ---------- режим добавления ----------

def get_add(uid: int):
    data = ADD.get(uid)
    if data and time.time() - data["_t"] > ADD_TTL:
        ADD.pop(uid, None)
        return None
    return data


def new_add(uid: int) -> dict:
    ADD[uid] = {"_t": time.time()}
    return ADD[uid]


def missing_fields(data: dict) -> list[str]:
    missing = []
    if "text" not in data:
        missing.append("текст")
    if "photo" not in data:
        missing.append("скрин")
    if "link" not in data:
        missing.append("ссылку")
    return missing


async def bulk_save_texts(message: Message, raw_block: str):
    """Заливка пачки текстов без скрина и ссылки."""
    blocks = [b.strip() for b in raw_block.split("\n\n") if b.strip()]
    if len(blocks) <= 1:
        blocks = [line.strip() for line in raw_block.splitlines() if line.strip()]
    if not blocks:
        await message.answer("Пустой список текстов.", reply_markup=kb())
        return

    added = 0
    skipped = 0
    async with aiosqlite.connect(DB_PATH) as db:
        for txt in blocks:
            tn = norm(txt)
            if not tn:
                continue
            cur = await db.execute("SELECT 1 FROM reviews WHERE text_norm = ?", (tn,))
            if await cur.fetchone():
                skipped += 1
                continue
            await db.execute(
                "INSERT INTO reviews (text, text_norm, photo, link) VALUES (?, ?, ?, ?)",
                (txt, tn, "no_photo", "no_link"),
            )
            added += 1
        await db.commit()

    await message.answer(
        f"✅ Залито текстов: {added} (пропущено дублей/пустых: {skipped}).\n"
        "Можешь прислать ещё или нажать «❌ Отмена».",
        reply_markup=kb(),
    )


async def save_review(message: Message, data: dict):
    global _ow_counter
    text, photo, link = data["text"], data["photo"], data["link"]
    tn = norm(text)
    if not tn:
        await message.answer("Текст пустой, не сохранил.", reply_markup=kb())
        return
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT id, text_norm, photo, link, passed, was_passed FROM reviews"
        )
        rows = await cur.fetchall()
        dup = None
        for rid, rtn, rphoto, rlink, rpassed, rwas in rows:
            score = similarity(tn, rtn)
            if score >= MATCH_THRESHOLD and (dup is None or score > dup[0]):
                dup = (score, rid, rphoto, rlink, rpassed, rwas)
        if dup is None:
            await db.execute(
                "INSERT INTO reviews (text, text_norm, photo, link) VALUES (?, ?, ?, ?)",
                (text, tn, photo, link),
            )
            await db.commit()
    if dup is None:
        await message.answer(f"✅ Сохранено в базу.\n«{text[:80]}»", reply_markup=kb())
        return

    _, rid, old_photo, old_link, passed, was_passed = dup
    note = (
        "⚠️ Такой отзыв уже есть в базе (был в пройденных)."
        if passed or was_passed
        else "⚠️ Такой отзыв уже есть в базе."
    )
    _ow_counter += 1
    token = _ow_counter
    if len(PENDING_OVERWRITE) > 100:
        PENDING_OVERWRITE.pop(next(iter(PENDING_OVERWRITE)))
    PENDING_OVERWRITE[token] = {"rid": rid, "data": {"text": text, "photo": photo, "link": link}}
    markup = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="♻️ Перезаписать", callback_data=f"ow:{token}"),
            InlineKeyboardButton(text="Оставить как было", callback_data=f"ow_no:{token}"),
        ]]
    )
    body = f"{note}\n🔗 Сейчас: {old_link}\n🔗 Новая: {link}\n\nПерезаписать скрин, текст и ссылку на новые?"
    if old_photo and old_photo != "no_photo":
        await message.answer_photo(old_photo, caption=body[:1024], reply_markup=markup)
    else:
        await message.answer(
            body, reply_markup=markup, link_preview_options=LinkPreviewOptions(is_disabled=True)
        )


@router.callback_query(F.data.startswith("ow:"))
async def overwrite_yes(call: CallbackQuery):
    token = int(call.data.split(":")[1])
    item = PENDING_OVERWRITE.pop(token, None)
    if not item:
        await call.answer("Устарело, пришли данные заново", show_alert=True)
        return
    d = item["data"]
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE reviews SET text = ?, text_norm = ?, photo = ?, link = ? WHERE id = ?",
            (d["text"], norm(d["text"]), d["photo"], d["link"], item["rid"]),
        )
        await db.commit()
    msg = "♻️ Перезаписано: скрин, текст и ссылка обновлены."
    try:
        if call.message.photo:
            await call.message.edit_caption(caption=msg)
        else:
            await call.message.edit_text(msg)
    except Exception:
        pass
    await call.answer("Перезаписано")


@router.callback_query(F.data.startswith("ow_no:"))
async def overwrite_no(call: CallbackQuery):
    token = int(call.data.split(":")[1])
    PENDING_OVERWRITE.pop(token, None)
    msg = "Оставил как было."
    try:
        if call.message.photo:
            await call.message.edit_caption(caption=msg)
        else:
            await call.message.edit_text(msg)
    except Exception:
        pass
    await call.answer()


async def apply_item_to_add(message: Message, uid: int, raw: str, link, photo_id):
    cur = get_add(uid)
    if cur and all(k in cur for k in ("photo", "text", "link")) and (photo_id or link):
        finished = dict(cur)
        ADD.pop(uid, None)
        await save_review(message, finished)
        cur = None

    data = cur if cur is not None else new_add(uid)
    if photo_id:
        data["photo"] = photo_id
    if link:
        data["link"] = link
    elif raw:
        data["text"] = raw

    data["_t"] = time.time()

    missing = missing_fields(data)
    if missing:
        await message.answer("Принял. Осталось: " + ", ".join(missing), reply_markup=kb())
        return

    finished = dict(data)
    ADD.pop(uid, None)
    await save_review(message, finished)


async def flush_batch(uid: int):
    try:
        await asyncio.sleep(BATCH_WAIT)
    except asyncio.CancelledError:
        return

    async with get_user_lock(uid):
        buf = BATCH_BUFFERS.pop(uid, None)
        if not buf or not buf["items"]:
            return
        last_msg = buf["last_msg"]
        photo_id = None
        link_val = None
        texts = []
        for raw, link, pid in buf["items"]:
            if pid:
                photo_id = pid
            if link:
                link_val = link
            elif raw:
                texts.append(raw)

        data = get_add(uid)
        if data and all(k in data for k in ("photo", "text", "link")) and (photo_id or link_val):
            finished = dict(data)
            ADD.pop(uid, None)
            await save_review(last_msg, finished)
            data = None

        if data is None:
            data = new_add(uid)

        if photo_id:
            data["photo"] = photo_id
        if link_val:
            data["link"] = link_val
        if texts:
            data["text"] = "\n".join(texts)
        data["_t"] = time.time()

        missing = missing_fields(data)
        if missing:
            await last_msg.answer("Принял. Осталось: " + ", ".join(missing), reply_markup=kb())
            return

        finished = dict(data)
        ADD.pop(uid, None)
        await save_review(last_msg, finished)


# ---------- поиск ----------

async def search(message: Message, raw: str):
    q = norm(raw)
    if not q:
        return

    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT id, text, text_norm, photo, link, passed, was_passed FROM reviews")
        rows = await cur.fetchall()

        best = None
        for rid, text, tn, photo, link, passed, was_passed in rows:
            score = similarity(q, tn)
            if score >= MATCH_THRESHOLD and (best is None or score > best[0]):
                best = (score, rid, text, photo, link, passed, was_passed)

        if best is None:
            markup = InlineKeyboardMarkup(
                inline_keyboard=[[
                    InlineKeyboardButton(text="➕ Добавить этот текст", callback_data="addtext")
                ]]
            )
            sent = await message.answer("Такого текста в базе нет.", reply_markup=markup)
            if len(PENDING_TEXT) > 200:
                PENDING_TEXT.pop(next(iter(PENDING_TEXT)))
            PENDING_TEXT[(sent.chat.id, sent.message_id)] = raw
            return

        score, rid, text, photo, link, passed, was_passed = best
        if not passed:
            await db.execute(
                "UPDATE reviews SET passed = 1, was_passed = 1, passed_at = CURRENT_TIMESTAMP "
                "WHERE id = ?",
                (rid,),
            )
            await db.commit()

    if passed:
        mark = "✅ Уже в пройденных"
    elif was_passed:
        mark = "⚠️ Был в пройденных раньше (до сброса). Отметил снова"
    else:
        mark = "✅ Отмечен как пройденный"
    pct = "" if score >= 0.999 else f"\nСовпадение: {int(score * 100)}%"
    snippet = text if len(text) <= 500 else text[:500] + "…"
    cap = f"{mark}\n🔗 {link}{pct}\n\n📝 {snippet}"[:1024]
    if photo and photo != "no_photo":
        await message.answer_photo(photo, caption=cap)
    else:
        await message.answer(cap, link_preview_options=LinkPreviewOptions(is_disabled=True))


@router.callback_query(F.data == "addtext")
async def add_text(call: CallbackQuery):
    text = PENDING_TEXT.pop((call.message.chat.id, call.message.message_id), None)
    if not text:
        await call.answer("Устарело, отправь текст заново", show_alert=True)
        return
    new_add(call.from_user.id)["text"] = text
    await call.message.edit_text("Текст принят. Теперь пришли скрин и ссылку.")
    await call.answer()


# ---------- кнопки и команды ----------

@router.message(CommandStart())
async def start(message: Message):
    ADD.pop(message.from_user.id, None)
    BULK_ADD.discard(message.from_user.id)
    await message.answer(
        "Привет! Как пользоваться:\n\n"
        "• Найти отзыв: отправь его текст — пришлю скрин и ссылку, отзыв попадёт в пройденные.\n"
        "• /bulk_add — массово залить тексты без скрина и ссылки.\n"
        "• Добавить: пришли ссылку или скрин (или нажми «➕ Добавить») — бот сразу перейдёт в режим ожидания остальных данных.\n"
        "• «✅ Пройденные» — список по ссылкам.\n"
        "• «📊 Отчёт» — ссылка и сколько отзывов пришло.\n"
        "• «🔗 Заменить ссылку» — поменять ссылку у отзывов.\n"
        "• «🔍 Проверить скрин» — пришли скрин страницы отзывов, найду твои и отмечу пройденными.\n"
        "• «🌐 Проверить по ссылкам» — кинь ссылки Яндекс Карт и дату, сам открою отзывы и отмечу твои пройденными.\n"
        "• «↩️ Убрать из пройденных» — убрать отдельные.\n"
        "• «🔄 Сбросить пройденные» — начать новый отчёт.",
        reply_markup=kb(),
    )


@router.message(Command("bulk_add"))
async def bulk_add_start(message: Message):
    uid = message.from_user.id
    ADD.pop(uid, None)
    REPL.pop(uid, None)
    CHECK.pop(uid, None)
    web_drop(uid)
    BULK_ADD.add(uid)
    await message.answer(
        "Режим массовой заливки текстов (без скрина и ссылки).\n"
        "Присылай тексты (каждый с новой строки или через пустую строку).\n"
        "Чтобы выйти — «❌ Отмена» или /cancel.",
        reply_markup=kb(),
    )


@router.message(Command("add"))
@router.message(F.text == BTN_ADD)
async def add_mode(message: Message):
    BULK_ADD.discard(message.from_user.id)
    web_drop(message.from_user.id)
    new_add(message.from_user.id)
    await message.answer("Режим добавления. Присылай скрин, ссылку и текст.", reply_markup=kb())


@router.message(Command("cancel"))
@router.message(F.text == BTN_CANCEL)
async def cancel(message: Message):
    ADD.pop(message.from_user.id, None)
    REPL.pop(message.from_user.id, None)
    CHECK.pop(message.from_user.id, None)
    web_drop(message.from_user.id)
    BULK_ADD.discard(message.from_user.id)
    buf = BATCH_BUFFERS.pop(message.from_user.id, None)
    if buf and buf.get("task") and not buf["task"].done():
        buf["task"].cancel()
    await message.answer("Отменено. Снова в режиме поиска.", reply_markup=kb())


@router.message(F.text == BTN_PASSED)
async def passed_list(message: Message):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT photo, link, text FROM reviews WHERE passed = 1 ORDER BY passed_at, id"
        )
        rows = await cur.fetchall()
    if not rows:
        await message.answer("Пройденных пока нет.")
        return

    groups: dict[str, list[tuple[str, str]]] = {}
    for photo, link, text in rows:
        groups.setdefault(link, []).append((photo, text))

    await message.answer(f"Пройденные: ссылок {len(groups)}, отзывов {len(rows)}")
    no_preview = LinkPreviewOptions(is_disabled=True)
    for num, (link, items) in enumerate(groups.items(), 1):
        await message.answer(f"{num}) {link}", link_preview_options=no_preview)
        photos = [p for p, _ in items if p and p != "no_photo"]
        texts_only = [t for p, t in items if not p or p == "no_photo"]
        for i in range(0, len(photos), 10):
            chunk = photos[i:i + 10]
            if len(chunk) == 1:
                await message.answer_photo(chunk[0], caption=link[:1024])
            else:
                await message.answer_media_group(
                    [InputMediaPhoto(media=p, caption=link[:1024]) for p in chunk]
                )
        for t in texts_only:
            await message.answer(f"📝 {t[:900]}", link_preview_options=no_preview)
        await asyncio.sleep(0.5)


@router.message(F.text == BTN_UNPASS)
async def unpass_list(message: Message):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT id, photo, link, text FROM reviews WHERE passed = 1 ORDER BY passed_at, id"
        )
        rows = await cur.fetchall()
    if not rows:
        await message.answer("Пройденных пока нет.")
        return
    await message.answer("Нажми «❌ Убрать» под отзывом, который нужно убрать из пройденных:")
    for rid, photo, link, text in rows:
        snippet = text if len(text) <= 150 else text[:150] + "…"
        markup = InlineKeyboardMarkup(
            inline_keyboard=[[
                InlineKeyboardButton(text="❌ Убрать", callback_data=f"unpass:{rid}")
            ]]
        )
        if photo and photo != "no_photo":
            await message.answer_photo(photo, caption=f"🔗 {link}\n\n{snippet}"[:1024], reply_markup=markup)
        else:
            await message.answer(
                f"🔗 {link}\n\n{snippet}",
                reply_markup=markup,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        await asyncio.sleep(0.3)


@router.callback_query(F.data.startswith("unpass:"))
async def unpass(call: CallbackQuery):
    rid = int(call.data.split(":")[1])
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE reviews SET passed = 0, was_passed = 0, passed_at = NULL WHERE id = ?", (rid,))
        await db.commit()
    try:
        if call.message.photo:
            await call.message.edit_caption(caption="↩️ Убрано из пройденных")
        else:
            await call.message.edit_text("↩️ Убрано из пройденных")
    except Exception:
        pass
    await call.answer("Убрано")


@router.message(F.text == BTN_RESET)
async def reset_ask(message: Message):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COUNT(*) FROM reviews WHERE passed = 1")
        (n,) = await cur.fetchone()
    if n == 0:
        await message.answer("Пройденных нет, сбрасывать нечего.")
        return
    markup = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="✅ Да, сбросить", callback_data="reset_yes"),
            InlineKeyboardButton(text="Отмена", callback_data="reset_no"),
        ]]
    )
    await message.answer(
        f"Сбросить пройденные ({n} шт.)? Сами отзывы останутся в базе.", reply_markup=markup
    )


@router.callback_query(F.data == "reset_yes")
async def reset_yes(call: CallbackQuery):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("UPDATE reviews SET passed = 0, passed_at = NULL WHERE passed = 1")
        n = cur.rowcount
        await db.commit()
    await call.message.edit_text(f"🔄 Сброшено пройденных: {n}. Можно начинать новый отчёт.")
    await call.answer()


@router.callback_query(F.data == "reset_no")
async def reset_no(call: CallbackQuery):
    await call.message.edit_text("Отменено, пройденные остались как были.")
    await call.answer()


def link_kind(link: str) -> str:
    """Карты — ссылки с /maps, всё остальное (отзывы о сайтах) — Браузер."""
    return "Карты" if re.search(r"yandex\.[a-z.]+/maps", link.lower()) else "Браузер"


@router.message(F.text == BTN_REPORT)
async def report(message: Message):
    groups = await passed_groups()
    if not groups:
        await message.answer("Пройденных пока нет, отчёт пустой.")
        return

    sections = [("Яндекс Карты", "Карты"), ("Яндекс Браузер", "Браузер")]
    lines = ["📊 Отчёт по пройденным (ссылка - сколько пришло):"]
    for title, kind in sections:
        items = [(link, n) for link, n in groups if link_kind(link) == kind]
        if not items:
            continue
        lines += ["", f"▫️ {title}"]
        lines += [f"{i}) {link} - {n}" for i, (link, n) in enumerate(items, 1)]
        lines.append(f"Итого {title}: ссылок {len(items)}, отзывов {sum(n for _, n in items)}")
    total = sum(n for _, n in groups)
    lines += ["", f"ВСЕГО: ссылок {len(groups)}, отзывов {total}"]

    no_preview = LinkPreviewOptions(is_disabled=True)
    chunk = ""
    for line in lines:
        if len(chunk) + len(line) + 1 > 3800:
            await message.answer(chunk, link_preview_options=no_preview)
            chunk = ""
        chunk += line + "\n"
    if chunk.strip():
        await message.answer(chunk, link_preview_options=no_preview)


@router.message(F.text == BTN_LINK)
async def replace_start(message: Message):
    uid = message.from_user.id
    ADD.pop(uid, None)
    REPL.pop(uid, None)
    BULK_ADD.discard(uid)
    web_drop(uid)
    groups = await passed_groups()
    if not groups:
        await message.answer("Пройденных пока нет. Ссылку можно менять у пройденных отзывов.")
        return
    groups = groups[:90]
    REPL_LISTS[uid] = [link for link, _ in groups]
    lines = [f"{i}) {link} - {n} шт." for i, (link, n) in enumerate(groups, 1)]
    buttons = [
        InlineKeyboardButton(text=str(i), callback_data=f"rl:{i - 1}")
        for i in range(1, len(groups) + 1)
    ]
    rows = [buttons[i:i + 5] for i in range(0, len(buttons), 5)]
    await message.answer(
        "Какую ссылку заменить? Нажми её номер:\n\n" + "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


@router.callback_query(F.data.startswith("rl:"))
async def replace_pick(call: CallbackQuery):
    uid = call.from_user.id
    idx = int(call.data.split(":")[1])
    links = REPL_LISTS.get(uid) or []
    if idx >= len(links):
        await call.answer("Список устарел, нажми «🔗 Заменить ссылку» заново", show_alert=True)
        return
    old = links[idx]
    REPL[uid] = {"old": old, "_t": time.time()}
    await call.message.answer(
        f"Пришли новую ссылку взамен:\n{old}",
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
    await call.answer()


# ---------- проверка скрина (бесплатный OCR.space) ----------

def pick_image(message: Message):
    if message.photo:
        p = message.photo[-1]  # самое крупное; сжатие сделает compress_image_to_limit
        return p.file_id, (p.file_size or 0)
    d = message.document
    if d and (d.mime_type or "").startswith("image/"):
        return d.file_id, (d.file_size or 0)
    return None, 0


def compress_image_to_limit(raw_bytes: bytes, max_bytes: int) -> bytes:
    if len(raw_bytes) <= max_bytes:
        return raw_bytes
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
        for scale in (0.85, 0.7, 0.55, 0.4):
            w = max(400, int(im.width * scale))
            h = max(400, int(im.height * scale))
            resized = im.resize((w, h), Image.Resampling.LANCZOS)
            for q in (80, 65, 50):
                out = io.BytesIO()
                resized.save(out, format="JPEG", quality=q, optimize=True)
                data = out.getvalue()
                if len(data) <= max_bytes:
                    return data
    except Exception:
        pass
    return raw_bytes


def sniff_mime(b: bytes) -> tuple[str, str]:
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", "screen.png"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp", "screen.webp"
    return "image/jpeg", "screen.jpg"


async def _ocr_request(payload: bytes, engine: str) -> str:
    mime, fname = sniff_mime(payload)
    form = aiohttp.FormData()
    form.add_field("file", payload, filename=fname, content_type=mime)
    form.add_field("language", "rus")
    form.add_field("OCREngine", engine)
    form.add_field("scale", "true")
    form.add_field("detectOrientation", "true")
    timeout = aiohttp.ClientTimeout(total=90)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(
            "https://api.ocr.space/parse/image", data=form, headers={"apikey": OCR_API_KEY}
        ) as resp:
            raw = await resp.text()
            try:
                data = await resp.json(content_type=None)
            except Exception:
                raise RuntimeError(f"OCR вернул не JSON (HTTP {resp.status}): {raw[:150]}")
    if not isinstance(data, dict):
        raise RuntimeError(f"OCR ответил: {str(data)[:150]}")
    if data.get("IsErroredOnProcessing"):
        err = data.get("ErrorMessage")
        raise RuntimeError(", ".join(err) if isinstance(err, list) else str(err))
    results = data.get("ParsedResults") or []
    return " ".join(r.get("ParsedText", "") for r in results)


async def ocr_space(image: bytes) -> str:
    payload = compress_image_to_limit(image, OCR_MAX_BYTES)
    last_err = None
    best = ""
    for engine in ("2", "1"):
        try:
            txt = await _ocr_request(payload, engine)
        except Exception as e:
            last_err = e
            continue
        if len(norm(txt)) > len(norm(best)):
            best = txt
        if len(norm(best)) >= 30:
            break
    if not best and last_err:
        raise last_err
    return best


def grams(s: str, n: int = 5, lead: bool = True, trail: bool = True) -> set:
    s = (" " if lead else "") + s + (" " if trail else "")
    if len(s) <= n:
        return {s}
    return {s[i:i + n] for i in range(len(s) - n + 1)}


HEAD_LEN = 110


def find_in_text(blob: str, rows: list):
    """Ищет отзывы базы на скрине. Возвращает (найденные, неоднозначные).

    Отзыв найден, если на скрине покрыта большая часть его текста, либо
    (для длинных, обрезанных «Ещё») его начало. Похожие отзывы с одинаковым
    началом разделяются так: сначала берём тот, чей текст покрыт лучше, и
    «съедаем» его кусок скрина, чтобы он не засчитался за соседей.
    Если различить похожие отзывы нельзя, они идут в неоднозначные и не отмечаются.
    """
    if len(blob) < 30:
        return [], []
    blob_grams = grams(blob)

    cands = []
    for rid, text, tn, passed, was_passed in rows:
        t = norm(text) or tn
        if len(t) < 20:
            continue
        g_full = grams(t)
        g_head = grams(t[:HEAD_LEN], trail=len(t) <= HEAD_LEN)
        full = len(g_full & blob_grams) / len(g_full)
        head = len(g_head & blob_grams) / len(g_head)
        if full >= 0.5 or head >= 0.75:
            cands.append({
                "row": (rid, text, passed, was_passed),
                "g_full": g_full,
                "g_head": g_head,
            })

    found = []
    ambiguous = []
    while cands:
        scored = []
        for c in cands:
            c["full"] = len(c["g_full"] & blob_grams) / len(c["g_full"])
            c["head"] = len(c["g_head"] & blob_grams) / len(c["g_head"])
            if c["full"] >= 0.60 or c["head"] >= 0.85:
                scored.append(c)
        if not scored:
            break
        best = max(scored, key=lambda c: (c["full"] >= 0.60, c["full"], c["head"]))

        if best["full"] >= 0.60:
            found.append(best["row"])
            blob_grams = blob_grams - best["g_full"]
            cands.remove(best)
            continue

        # прошёл только по началу: если есть «близнецы» с таким же началом, не угадать
        twins = [c for c in scored if c is not best and c["head"] >= 0.85]
        if twins:
            for c in [best] + twins:
                ambiguous.append(c["row"])
                cands.remove(c)
        else:
            found.append(best["row"])
            blob_grams = blob_grams - best["g_head"]
            cands.remove(best)
    return found, ambiguous


async def send_chunks(message: Message, lines: list):
    nop = LinkPreviewOptions(is_disabled=True)
    chunk = ""
    for line in lines:
        if len(chunk) + len(line) + 1 > 3800:
            await message.answer(chunk, link_preview_options=nop)
            chunk = ""
        chunk += line + "\n"
    if chunk.strip():
        await message.answer(chunk, link_preview_options=nop)


def snip(text: str, n: int = 70) -> str:
    return text if len(text) <= n else text[:n] + "…"


async def scan_screen(message: Message):
    # блокировка на пользователя: несколько скринов подряд идут по очереди
    async with get_user_lock(message.from_user.id):
        await _scan_screen(message)


async def _scan_screen(message: Message):
    file_id, size = pick_image(message)
    if not file_id:
        return
    if size > OCR_MAX_BYTES * 4:
        await message.answer(
            "Скрин слишком большой даже для сжатия. Пришли обычным фото или обрежь скрин."
        )
        return
    await message.answer("🔍 Читаю скрин…")
    try:
        buf = io.BytesIO()
        await message.bot.download(file_id, destination=buf)
        text = await ocr_space(buf.getvalue())
    except Exception as e:
        logging.exception("ocr")
        await message.answer(f"Не удалось распознать скрин: {e}")
        return

    blob = norm(text)
    if len(blob) < 30:
        logging.info("OCR short blob: %r", blob)
        await message.answer("Текст на скрине не прочитался. Пришли скрин покрупнее и чётче.")
        return

    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT id, text, text_norm, passed, was_passed FROM reviews")
        rows = await cur.fetchall()
        found, ambiguous = find_in_text(blob, rows)
        new = [f for f in found if not f[2] and not f[3]]
        for rid, *_ in new:
            await db.execute(
                "UPDATE reviews SET passed = 1, was_passed = 1, passed_at = CURRENT_TIMESTAMP "
                "WHERE id = ?",
                (rid,),
            )
        await db.commit()

    already = [f for f in found if f[2]]
    earlier = [f for f in found if not f[2] and f[3]]
    if not found and not ambiguous:
        logging.info("OCR no match; blob=%s", blob[:500])
        await message.answer(
            "Твоих отзывов на скрине не нашёл. Если текст мелкий, пришли скрин покрупнее."
        )
        return

    lines = ["🔍 Скрин обработан"]
    if new:
        lines += ["", f"✅ Отмечено пройденными: {len(new)}"]
        lines += [f"{i}) {snip(f[1])}" for i, f in enumerate(new, 1)]
    if already:
        lines += ["", f"↩️ Уже были в пройденных: {len(already)}"]
        lines += [f"{i}) {snip(f[1])}" for i, f in enumerate(already, 1)]
    if earlier:
        lines += ["", f"⏮ Были в прошлых отчётах, не отмечал: {len(earlier)}"]
        lines += [f"{i}) {snip(f[1])}" for i, f in enumerate(earlier, 1)]
    if ambiguous:
        lines += ["", f"❓ Есть похожие отзывы, не понял какой из них на скрине, не отмечал: {len(ambiguous)}"]
        lines += [f"{i}) {snip(f[1])}" for i, f in enumerate(ambiguous, 1)]
        lines += ["Пришли скрин, где виден конец отзыва (раскрой «Ещё»), или найди текстом."]
    await send_chunks(message, lines)


@router.message(F.text == BTN_SCAN)
async def scan_start(message: Message):
    uid = message.from_user.id
    if not OCR_API_KEY:
        await message.answer(
            "Нужен бесплатный ключ распознавания OCR.space:\n"
            "1) открой ocr.space/ocrapi/freekey и введи почту;\n"
            "2) подтверди письмо и скопируй ключ;\n"
            "3) в настройках бота на хостинге добавь переменную OCR_API_KEY со значением ключа "
            "и перезапусти бота."
        )
        return
    ADD.pop(uid, None)
    REPL.pop(uid, None)
    BULK_ADD.discard(uid)
    web_drop(uid)
    CHECK[uid] = {"_t": time.time()}
    await message.answer(
        "Присылай скрин со страницей отзывов, по одному (можно несколько подряд). "
        "Я найду твои отзывы и отмечу пройденными. Выйти: «❌ Отмена».",
        reply_markup=kb(),
    )


@router.message(lambda m: m.document is not None and (m.document.mime_type or "").startswith("image/"))
async def on_image_doc(message: Message):
    ck = get_check(message.from_user.id)
    if ck:
        ck["_t"] = time.time()
        await scan_screen(message)


@router.message(Command("count"))
async def count(message: Message):
    await message.answer(f"В базе записей: {await count_reviews()}")


@router.message(Command("backup"))
async def backup(message: Message):
    n = await count_reviews()
    await message.answer_document(
        FSInputFile(DB_PATH, filename="reviews.db"),
        caption=f"Копия базы, записей: {n}. Чтобы восстановить — отправь этот файл боту.",
    )


@router.message(lambda m: m.document is not None and (m.document.file_name or "").endswith(".db"))
async def restore(message: Message):
    tmp = DB_PATH + ".restore"
    await message.bot.download(message.document, destination=tmp)
    if not valid_db(tmp):
        os.remove(tmp)
        await message.answer("❌ Это не похоже на файл базы бота, не восстановил.")
        return
    os.replace(tmp, DB_PATH)
    await init_db()
    await message.answer(f"✅ База восстановлена, записей: {await count_reviews()}")


# ---------- проверка по ссылкам (Яндекс Карты) ----------

def today_msk() -> date:
    return datetime.now(MSK).date()


def web_drop(uid: int):
    wb = WEB.pop(uid, None)
    if wb and wb.get("task") and not wb["task"].done():
        wb["task"].cancel()


def get_web(uid: int):
    d = WEB.get(uid)
    if d and time.time() - d["_t"] > ADD_TTL:
        web_drop(uid)
        return None
    return d


def extract_all_links(message: Message) -> list[str]:
    raw = message.text or message.caption or ""
    ents = list(message.entities or []) + list(message.caption_entities or [])
    out = []
    for e in ents:
        if e.type == "text_link" and e.url:
            out.append(e.url)
        elif e.type == "url":
            out.append(e.extract_from(raw))
    out += URL_RE.findall(raw)
    seen, res = set(), []
    for u in out:
        u = u.strip().rstrip(".,;)")
        if u and u not in seen:
            seen.add(u)
            res.append(u)
    return res


def parse_user_date(raw: str):
    t = (raw or "").strip().lower()
    today = today_msk()
    if t == "сегодня":
        return today
    if t == "вчера":
        return today - timedelta(days=1)
    m = re.fullmatch(r"(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2,4}))?", t)
    if not m:
        return None
    d, mo = int(m.group(1)), int(m.group(2))
    y = int(m.group(3)) if m.group(3) else today.year
    if y < 100:
        y += 2000
    try:
        res = date(y, mo, d)
    except ValueError:
        return None
    if not m.group(3) and res > today:
        res = date(y - 1, mo, d)
    return res


@router.message(F.text == BTN_WEB)
async def web_start(message: Message):
    if ya_reviews is None:
        await message.answer(
            "Проверка по ссылкам недоступна: не установлен playwright. "
            "Добавь его в requirements.txt и обнови бота."
        )
        return
    uid = message.from_user.id
    ADD.pop(uid, None)
    REPL.pop(uid, None)
    CHECK.pop(uid, None)
    BULK_ADD.discard(uid)
    web_drop(uid)
    WEB[uid] = {"stage": "links", "links": [], "task": None, "_t": time.time()}
    await message.answer(
        "Скидывай ссылки на организации с Яндекс Карт: можно залпом, одним сообщением "
        "или несколькими. Потом спрошу, с какой даты проверять.\n"
        "Выйти: «❌ Отмена».",
        reply_markup=kb(),
    )


async def web_ask_date(message: Message, uid: int):
    try:
        await asyncio.sleep(2.5)  # ждём, пока закончится залп ссылок
    except asyncio.CancelledError:
        return
    wb = get_web(uid)
    if not wb or not wb["links"]:
        return
    wb["stage"] = "date"
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Сегодня", callback_data="wd:0"),
                InlineKeyboardButton(text="Со вчера", callback_data="wd:1"),
            ],
            [
                InlineKeyboardButton(text="За 3 дня", callback_data="wd:3"),
                InlineKeyboardButton(text="За 7 дней", callback_data="wd:7"),
            ],
            [InlineKeyboardButton(text="За 30 дней", callback_data="wd:30")],
        ]
    )
    await message.answer(
        f"Принял ссылок: {len(wb['links'])}.\n"
        "С какой даты проверять отзывы? Нажми кнопку или напиши дату, например 12.12",
        reply_markup=markup,
    )


async def web_on_message(message: Message, uid: int, wb: dict, raw: str):
    urls = extract_all_links(message)
    if urls:
        for u in urls:
            if u not in wb["links"]:
                wb["links"].append(u)
        wb["stage"] = "links"
        wb["_t"] = time.time()
        if wb.get("task") and not wb["task"].done():
            wb["task"].cancel()
        wb["task"] = asyncio.create_task(web_ask_date(message, uid))
        return
    if wb["stage"] == "date":
        d = parse_user_date(raw)
        if d:
            await run_web_check(message, uid, d)
            return
        await message.answer("Не понял дату. Нажми кнопку или напиши, например, 12.12 или 12.12.2026")
        return
    await message.answer("Жду ссылки на организации. Или нажми «❌ Отмена».")


@router.callback_query(F.data.startswith("wd:"))
async def web_pick_date(call: CallbackQuery):
    uid = call.from_user.id
    wb = get_web(uid)
    if not wb or wb["stage"] != "date":
        await call.answer("Устарело, нажми «🌐 Проверить по ссылкам» заново", show_alert=True)
        return
    days = int(call.data.split(":")[1])
    await call.answer()
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await run_web_check(call.message, uid, today_msk() - timedelta(days=days))


async def run_web_check(message: Message, uid: int, since: date):
    wb = WEB.pop(uid, None)
    if not wb:
        return
    if wb.get("task") and not wb["task"].done():
        wb["task"].cancel()
    if WEB_LOCK.locked():
        await message.answer("Сейчас идёт другая проверка, твоя начнётся после неё.")
    async with WEB_LOCK:
        try:
            await _run_web_check(message, wb["links"], since)
        except Exception as e:
            logging.exception("web check")
            await message.answer(f"Проверка прервалась: {e}")


async def send_debug(message: Message, dbg: dict):
    """Скриншот того, что увидел браузер (если он есть) — помогает понять, почему 0 отзывов."""
    if not dbg.get("screenshot"):
        return
    try:
        await message.answer_photo(
            BufferedInputFile(dbg["screenshot"], filename="page.jpg"),
            caption=(
                f"Что увидел браузер: {dbg.get('title', '')}\n{dbg.get('page_url', '')}\n"
                f"{dbg.get('body', '')}\n{dbg.get('classes', '')}"
            )[:1000],
        )
    except Exception:
        logging.exception("send_debug")


async def _run_web_check(message: Message, links: list, since: date):
    status = await message.answer(
        f"⏳ Проверяю ссылок: {len(links)}, отзывы с {since:%d.%m.%Y}. "
        "Это может занять несколько минут."
    )
    per_link, new_all, already_all, earlier_all, amb_all, failed = [], [], [], [], [], []
    for i, url in enumerate(links, 1):
        if link_kind(url) != "Карты":
            failed.append((url, "это не ссылка Яндекс Карт"))
            continue
        try:
            revs = await asyncio.wait_for(
                asyncio.to_thread(ya_reviews.fetch_reviews, url, since), timeout=180
            )
        except asyncio.TimeoutError:
            failed.append((url, "браузер завис (больше 3 минут), попробуй позже"))
            continue
        except Exception as e:
            logging.exception("fetch_reviews")
            await send_debug(message, dict(getattr(ya_reviews, "last_debug", {})))
            failed.append((url, str(e)[:120] or type(e).__name__))
            continue

        blob = norm(" ".join(r["text"] for r in revs if r["text"]))
        found, amb, new = [], [], []
        if blob:
            async with aiosqlite.connect(DB_PATH) as db:
                cur = await db.execute("SELECT id, text, text_norm, passed, was_passed FROM reviews")
                rows = await cur.fetchall()
                found, amb = find_in_text(blob, rows)
                new = [f for f in found if not f[2] and not f[3]]
                for rid, *_ in new:
                    await db.execute(
                        "UPDATE reviews SET passed = 1, was_passed = 1, "
                        "passed_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (rid,),
                    )
                await db.commit()
        dbg = dict(getattr(ya_reviews, "last_debug", {}))
        info = f"на странице найдено: {dbg.get('seen', '?')}"
        if dbg.get("oldest"):
            info += f", самый старый: {dbg['oldest']:%d.%m.%Y}"
        per_link.append((url, len(revs), len(found), info))
        if not dbg.get("seen"):
            await send_debug(message, dbg)
        new_all += new
        already_all += [f for f in found if f[2]]
        earlier_all += [f for f in found if not f[2] and f[3]]
        amb_all += amb
        try:
            await status.edit_text(f"⏳ Проверено {i} из {len(links)}…")
        except Exception:
            pass

    lines = [f"🌐 Проверка по ссылкам завершена (отзывы с {since:%d.%m.%Y})", ""]
    for n, (url, total, mine, info) in enumerate(per_link, 1):
        lines.append(f"{n}) {url}\n    отзывов с даты: {total}, твоих: {mine}\n    {info}")
    if new_all:
        lines += ["", f"✅ Отмечено пройденными: {len(new_all)}"]
        lines += [f"{i}) {snip(f[1])}" for i, f in enumerate(new_all, 1)]
    if already_all:
        lines += ["", f"↩️ Уже были в пройденных: {len(already_all)}"]
        lines += [f"{i}) {snip(f[1])}" for i, f in enumerate(already_all, 1)]
    if earlier_all:
        lines += ["", f"⏮ Были в прошлых отчётах, не отмечал: {len(earlier_all)}"]
        lines += [f"{i}) {snip(f[1])}" for i, f in enumerate(earlier_all, 1)]
    if amb_all:
        lines += ["", f"❓ Есть похожие отзывы, не понял какой из них, не отмечал: {len(amb_all)}"]
        lines += [f"{i}) {snip(f[1])}" for i, f in enumerate(amb_all, 1)]
    if failed:
        lines += ["", f"⚠️ Не удалось проверить: {len(failed)}"]
        lines += [f"{u}\n    {why}" for u, why in failed]
    if not per_link and not failed:
        lines.append("Ничего не проверено.")
    try:
        await status.delete()
    except Exception:
        pass
    await send_chunks(message, lines)


# ---------- все остальные сообщения ----------

@router.message(F.text | F.photo)
async def on_message(message: Message):
    uid = message.from_user.id
    raw = (message.text or message.caption or "").strip()
    if raw.startswith("/") and not message.photo:
        return
    if uid in BULK_ADD and raw:
        await bulk_save_texts(message, raw)
        return
    wb = get_web(uid)
    if wb:
        await web_on_message(message, uid, wb, raw)
        return
    link = extract_link(message)

    rp = get_repl(uid)
    if rp:
        if not link:
            await message.answer("Жду новую ссылку. Или нажми «❌ Отмена».")
            return
        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute(
                "UPDATE reviews SET link = ? WHERE link = ?", (link, rp["old"])
            )
            n = cur.rowcount
            await db.commit()
        REPL.pop(uid, None)
        await message.answer(
            f"🔗 Ссылка заменена в отзывах: {n}\nБыло: {rp['old']}\nСтало: {link}",
            reply_markup=kb(),
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        return

    ck = get_check(uid)
    if ck:
        if message.photo:
            ck["_t"] = time.time()
            await scan_screen(message)
        else:
            await message.answer("Жду скрин. Или нажми «❌ Отмена».")
        return

    photo_id = message.photo[-1].file_id if message.photo else None

    if (photo_id or link) and get_add(uid) is None:
        new_add(uid)

    if uid in BATCH_BUFFERS or get_add(uid) is not None or photo_id or link:
        buf = BATCH_BUFFERS.get(uid)
        if buf is None:
            buf = {"items": [], "last_msg": message, "task": None}
            BATCH_BUFFERS[uid] = buf
        buf["items"].append((raw, link, photo_id))
        buf["last_msg"] = message
        if buf["task"] is not None and not buf["task"].done():
            buf["task"].cancel()
        buf["task"] = asyncio.create_task(flush_batch(uid))
        return

    await search(message, raw)


async def main():
    if not TOKEN:
        raise SystemExit("Укажи токен в переменной окружения BOT_TOKEN (в настройках хостинга)")
    logging.basicConfig(level=logging.INFO)
    await init_db()
    bot = Bot(TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
