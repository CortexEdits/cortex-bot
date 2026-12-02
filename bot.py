import asyncio
import csv
import functools
import html
import io
import json
import logging
import os
import re
import shutil
import sys
import time
from collections import deque
from datetime import datetime, timedelta, timezone

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.exceptions import (
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ChatMemberUpdated,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    WebAppInfo,
)

# ===================== НАСТРОЙКИ =====================

# ВАЖНО: токен только из переменных окружения (в коде его хранить нельзя).
TOKEN = os.getenv("BOT_TOKEN")
if not TOKEN:
    raise SystemExit(
        "Не задан BOT_TOKEN. Добавьте токен бота в переменные окружения хостинга."
    )

# ID группы и исполнителей можно задать переменными окружения WORK_GROUP_ID и
# DEV_IDS (через запятую) — тогда их не нужно хранить в коде.
WORK_GROUP_ID = int(os.getenv("WORK_GROUP_ID", "-1004300868991"))  # закрытая группа с темами
_dev_env = os.getenv("DEV_IDS", "")
DEV_IDS = (
    [int(x) for x in _dev_env.replace(" ", "").split(",") if x]
    if _dev_env
    else [
        7492826311,
        5469728559,
        7274526703,
        6055045976,
    ]
)  # Первый ID — владелец (может передавать/возвращать любые заказы)
OWNER_ID = DEV_IDS[0]

# Админы по ID: переменная ADMIN_IDS (через запятую). Плюс те, кого бот привязал сам
# (см. is_admin) — только из числа исполнителей.
ENV_ADMIN_IDS = {
    int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x.isdigit()
}

REVIEWS_URL = "https://t.me/CortexEdits"
SUPPORT_USERNAME = "@sliy100"
SUPPORT_URL = "https://t.me/" + SUPPORT_USERNAME.lstrip("@")  # сюда клиент пишет отзыв
# Через сколько секунд без сообщений выданный заказ закрывается сам
DELIVERED_AUTO_DONE = 72 * 3600

# Тексты, которые удобно править
MSG_NOT_TAKEN = "Сначала возьми заказ — нажми «🙋 Взять заказ», потом пиши клиенту."
MSG_OTHER_DEV = "⚠️ Заказ закреплён за другим исполнителем."
CHANNEL_URL = "https://t.me/CortexEdits_off"  # наш канал с новостями и обновлениями
PRIVATE_CHANNEL_TEXT = "🔒 Приватный канал — в скором времени будет!"

# --- Мини-приложение ---
# WEBAPP_URL — публичный адрес приложения, обязательно https:// (например https://app.site.ru).
# Пока он не задан, бот работает как раньше, а кнопки «Открыть приложение» нет.
# На Bothost адрес берётся сам из переменной DOMAIN (опция «Использовать домен»).
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip().rstrip("/")
_domain = os.getenv("DOMAIN", "").strip().rstrip("/")
if not WEBAPP_URL and _domain:
    WEBAPP_URL = "https://" + _domain.split("://")[-1]
WEBAPP_HOST = os.getenv("WEBAPP_HOST", "0.0.0.0")
WEBAPP_PORT = int(os.getenv("PORT") or os.getenv("WEBAPP_PORT") or "3000")

# Требовать хотя бы 1 видео/фото в заявке (False — можно отправить только текст)
REQUIRE_MEDIA = True

# Кнопки, которые видит клиент под строкой ввода при загрузке исходников
BTN_DONE = "✅ Готово — отправить заказ"
BTN_CANCEL = "✖ Отменить"

# Кнопки панели исполнителя — она выезжает снизу, там же, где пишутся сообщения,
# и открывается в теме каждого заказа тому, кто его взял
P_PREVIEW = "🎬 Отправить превью"
P_PREVIEW2 = "🎬 Другое превью"
P_PAID = "💰 Оплата получена"
P_FINAL = "📦 Отправить файл клиенту"
P_SEND = "✅ Отправить клиенту"
P_CANCEL = "✖ Отменить загрузку"
P_XFER = "🔁 Передать"
P_INFO = "ℹ️ О заказе"
P_APP = "📱 Приложение"
P_CLOSE = "❌ Закрыть заказ"
P_DONE = "✅ Завершить заказ"
P_FINAL2 = "📦 Отправить ещё файл"
P_REQCHK = "💳 Проверить реквизиты"
PANEL_LABELS = {
    P_PREVIEW, P_PREVIEW2, P_PAID, P_FINAL, P_SEND, P_CANCEL, P_XFER, P_INFO, P_APP, P_CLOSE,
    P_DONE, P_FINAL2, P_REQCHK,
}

MSG_NO_REQUISITES = (
    "💳 Сначала сохрани реквизиты в приложении: Команда → Реквизиты."
    " Они уйдут клиенту вместе с превью."
)

# Сколько секунд ждать, собирая дополнительные файлы клиента уже после создания заказа
FOLLOWUP_DELAY = 5.0
# Через сколько секунд после последнего файла обновлять счётчик в карточке загрузки
SESSION_COUNT_DELAY = 1.0
# Лимит Telegram на размер одного альбома
ALBUM_SIZE = 10
# Сколько прошлых заказов показывать в «Мои заказы»
MAX_HISTORY = 5

# Служебные темы в рабочей группе (бот создаёт их сам при запуске)
HISTORY_TOPIC_NAME = "📜 История заказов"
NOTES_TOPIC_NAME = "📝 Заметки"
SETTINGS_TOPIC_NAME = "⚙️ Настройки"

# --- Защита ---
MAX_DRAFT_ITEMS = 80  # максимум сообщений в одной заявке
MAX_FOLLOWUP_ITEMS = 60  # максимум файлов за одну пачку после создания заказа
DRAFT_TTL = 6 * 3600  # через сколько секунд забытая заявка удаляется из памяти
MAX_REQUISITES_LEN = 800  # максимальная длина реквизитов
# Типы файлов, которые бот не принимает от клиентов (исполняемые/опасные)
BLOCKED_EXT = (
    ".exe", ".msi", ".msix", ".appx", ".bat", ".cmd", ".com", ".scr", ".pif", ".js", ".jse",
    ".vbs", ".vbe", ".vb", ".wsf", ".wsh", ".wsc", ".ps1", ".ps1xml", ".psm1", ".jar",
    ".jnlp", ".apk", ".xapk", ".lnk", ".url", ".scf", ".inf", ".dll", ".sh", ".bash",
    ".reg", ".hta", ".cpl", ".chm", ".gadget", ".html", ".htm", ".docm", ".xlsm", ".pptm",
    ".iso", ".img", ".dmg", ".pkg", ".app", ".deb", ".rpm", ".run", ".bin", ".command",
    ".py", ".pyw", ".svg", ".xhtml", ".mht", ".mhtml", ".ws", ".msc", ".xll", ".xlam", ".dotm",
    ".xltm", ".potm", ".ppam", ".ppkg", ".vhd", ".vhdx", ".diagcab", ".appref-ms",
    ".settingcontent-ms", ".library-ms", ".scpt", ".workflow", ".desktop", ".ipa",
)
# То же по типу файла — на случай, если расширение подменили
BLOCKED_MIME = {
    "application/x-msdownload", "application/x-msdos-program", "application/x-dosexec",
    "application/vnd.microsoft.portable-executable", "application/x-executable",
    "application/x-sh", "application/x-bat", "application/java-archive",
    "application/vnd.android.package-archive", "application/x-apple-diskimage",
    "application/x-msi", "text/html", "application/xhtml+xml", "image/svg+xml",
}
# Анти-флуд: (сколько событий, за сколько секунд), затем блок на BLOCK_SECONDS
MSG_LIMIT = (30, 10)
CB_LIMIT = (12, 5)
BLOCK_SECONDS = 60
ORDER_COOLDOWN = 60  # пауза между созданием заказов одним клиентом (защита от спама темами)
MAX_CANCELS_PER_DAY = 5  # после стольких отмен за сутки новый заказ — только завтра

# Файл, где хранятся заказы (чтобы они не терялись при перезапуске бота)
# На Bothost при обновлении сохраняется только папка /app/data — кладём заказы туда.
DATA_DIR = os.getenv("DATA_DIR") or ("/app/data" if os.path.isdir("/app/data") else "")
STATE_FILE = os.getenv("STATE_FILE") or os.path.join(DATA_DIR, "bot_state.json")

TZ = timezone(timedelta(hours=3))  # время в «Моих заказах» — по Москве

TOTAL_STEPS = 5
STEP_NAMES = {
    1: "Заявка отправлена",
    2: "Заказ взят в работу",
    3: "Превью готово",
    4: "Оплата получена",
    5: "Эдит отправлен",
}

# Короткие названия шагов для исполнителей
SHORT_STEPS = {1: "Новый заказ", 2: "В работе", 3: "Ждём оплату", 4: "Оплачен", 5: "Файл отправлен"}

VIDEO_FILES = {
    "50": "videos/example_50.mp4",
    "100": "videos/example_100.mp4",
    "150": "videos/example_150.mp4",
}

# ===================== ДАННЫЕ =====================

orders = {}  # {order_no: dict} — все заказы (активные и прошлые)
user_active = {}  # {user_id: order_no} — активный заказ клиента (один на клиента)
thread_order = {}  # {thread_id: order_no} — активные заказы по темам
counters = {"order": 0}

drafts = {}  # {user_id: {"price", "messages", "summary_id"}} — заявка собирается
dev_sessions = {}  # {thread_id: {"kind", "dev_id", "order_no", "messages", "prompt_id"}}
dev_names = {}  # {dev_id: имя} — кэш для кнопки «Передать заказ»
last_order_ts = {}  # {user_id: monotonic} — когда клиент в последний раз создал заказ
last_hint = {}  # когда клиенту в последний раз показывали подсказку
last_paid_ping = {}  # {(тип, order_no): monotonic} — защита от спама «Я оплатил» / «Как оплатить»
dev_requisites = {}  # {dev_id: текст реквизитов} — сохраняются между заказами
admin_ids = set()  # ID админов (привязываются по юзернейму ADMIN_USERNAME)
banned = set()  # забаненные пользователи
known_users = set()  # все, кто запускал бота (для рассылки)
extra_devs = []  # исполнители, добавленные админом из бота
bot_flags = {"accepting": True}  # приём заказов (админ может поставить на паузу)
settings_wait = {}  # {user_id: {"kind": ...}} — ждём ответ в настройках
broadcast_pending = {}  # {admin_id: текст} — рассылка ждёт подтверждения
bg_tasks = set()  # фоновые задачи (чтобы их не собрал сборщик мусора)
bot_info = {"username": None, "settings_migrated": False, "old_intro": None}
service_topics = {}  # {"history": thread_id, "notes": thread_id} — служебные темы
req_pending = {}  # {user_id: текст} — реквизиты прошли проверку и ждут «Сохранить»
panel_locks = {}  # {order_no: Lock} — чтобы панель заказа не дублировалась
news_items = []  # новости и акции для мини-приложения (новые — первыми)
order_locks = {}  # {order_no: Lock} — действия над одним заказом идут по очереди
submitting = set()  # клиенты, чей заказ прямо сейчас создаётся
promos = {}  # {КОД: {"percent", "max_uses", "used", "users"}} — промокоды (создаёт админ в приложении)

router = Router()
_create_lock = None


def order_lock(no):
    lock = order_locks.get(no)
    if lock is None:
        lock = order_locks[no] = asyncio.Lock()
    return lock


async def run_hook(hook):
    """Ответ на нажатие кнопки. Если Telegram его уже не принимает (кнопка ждала
    своей очереди слишком долго), само действие всё равно должно завершиться."""
    if hook:
        try:
            await hook()
        except Exception:
            logging.warning("Не удалось ответить на нажатие кнопки", exc_info=True)


def locked(action):
    """Действия над одним заказом выполняются строго по очереди — и из чата, и из
    приложения. Без этого клиент мог бы отменить заказ, пока исполнителю ещё
    отправляется превью с реквизитами. Проверки внутри действия идут уже под замком."""

    @functools.wraps(action)
    async def wrapper(bot, order, *args, **kwargs):
        async with order_lock(order["no"]):
            return await action(bot, order, *args, **kwargs)

    return wrapper


def get_create_lock():
    global _create_lock
    if _create_lock is None:
        _create_lock = asyncio.Lock()
    return _create_lock


# ===================== СОХРАНЕНИЕ СОСТОЯНИЯ =====================


def now_ts() -> float:
    return time.time()


def fmt_ts(ts) -> str:
    try:
        return datetime.fromtimestamp(ts, TZ).strftime("%d.%m %H:%M")
    except Exception:
        return "—"


def rebuild_indexes():
    user_active.clear()
    thread_order.clear()
    for no, order in orders.items():
        if order["status"] == "active":
            user_active[order["user_id"]] = no
            thread_order[order["thread_id"]] = no


def save_state(durable: bool = False) -> bool:
    """Пишет состояние в файл (доступен только владельцу). durable=True — ещё и ждёт,
    пока данные точно лягут на диск (для реквизитов). False — записать не удалось."""
    data = {
        "counter": counters["order"],
        "orders": {str(no): order for no, order in orders.items()},
        "requisites": {str(k): v for k, v in dev_requisites.items()},
        "service_topics": service_topics,
        "admins": sorted(admin_ids),
        "banned": sorted(banned),
        "users": sorted(known_users),
        "devs": list(extra_devs),
        "accepting": bool(bot_flags.get("accepting", True)),
        "news": news_items,
        "promos": promos,
    }
    tmp_path = STATE_FILE + ".tmp"
    try:
        # файл сразу создаётся с правами 600 — реквизиты не лежат «открытыми» даже миг
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
            f.flush()
            if durable:
                os.fsync(f.fileno())
        os.replace(tmp_path, STATE_FILE)
        try:
            os.chmod(STATE_FILE, 0o600)
        except OSError:
            pass
        return True
    except OSError:
        logging.exception("Не удалось сохранить состояние в %s", STATE_FILE)
        return False


def requisites_on_disk(uid: int):
    """Что лежит в файле состояния для этого исполнителя (для проверки сохранения)."""
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return (json.load(f).get("requisites") or {}).get(str(uid))
    except Exception:
        return None


def move_old_state():
    """Первый запуск с папкой данных: переносим туда прежний bot_state.json."""
    old = "bot_state.json"
    if os.path.abspath(old) == os.path.abspath(STATE_FILE):
        return
    try:
        os.makedirs(os.path.dirname(os.path.abspath(STATE_FILE)), exist_ok=True)
        if os.path.isfile(old) and not os.path.exists(STATE_FILE):
            shutil.copy2(old, STATE_FILE)
            logging.info("Старые заказы перенесены в %s", STATE_FILE)
    except OSError:
        logging.exception("Не удалось перенести %s", old)


def load_state():
    """Загружает заказы. Возвращает номера заказов, перенесённых из старого формата."""
    migrated = []
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return migrated
    except Exception:
        logging.exception("Не удалось прочитать %s", STATE_FILE)
        # Не даём новому пустому состоянию затереть старый файл
        try:
            os.replace(STATE_FILE, f"{STATE_FILE}.corrupt-{int(time.time())}")
        except OSError:
            pass
        return migrated

    counters["order"] = int(data.get("counter", 0))
    admin_ids.update(int(x) for x in data.get("admins") or [])
    banned.update(int(x) for x in data.get("banned") or [])
    known_users.update(int(x) for x in data.get("users") or [])
    bot_flags["accepting"] = bool(data.get("accepting", True))
    news_items[:] = data.get("news") or []
    promos.clear()
    promos.update(data.get("promos") or {})
    for d in data.get("devs") or []:
        d = int(d)
        if d not in extra_devs:
            extra_devs.append(d)
        if d not in DEV_IDS:
            DEV_IDS.append(d)
    for k, v in (data.get("service_topics") or {}).items():
        try:
            service_topics[str(k)] = int(v)
        except (TypeError, ValueError):
            pass
    # Старая тема «Реквизиты» становится темой «Настройки»
    if "requisites" in service_topics and "settings" not in service_topics:
        service_topics["settings"] = service_topics.pop("requisites")
        bot_info["old_intro"] = service_topics.pop("requisites_intro", None)
        bot_info["settings_migrated"] = True
    for k, v in (data.get("requisites") or {}).items():
        try:
            dev_requisites[int(k)] = str(v)
        except (TypeError, ValueError):
            pass
    for no, order in data.get("orders", {}).items():
        orders[int(no)] = order
        counters["order"] = max(counters["order"], int(no))

    # Перенос заказов из старой версии бота (user_to_thread / assigned_dev)
    if "orders" not in data and "user_to_thread" in data:
        assigned = data.get("assigned_dev", {})
        for user_id, thread_id in data["user_to_thread"].items():
            counters["order"] += 1
            no = counters["order"]
            dev_id = assigned.get(str(thread_id))
            orders[no] = {
                "no": no,
                "user_id": int(user_id),
                "client_name": "Клиент",
                "client_username": None,
                "thread_id": int(thread_id),
                "price": "—",
                "stage": 2 if dev_id else 1,
                "dev_id": int(dev_id) if dev_id else None,
                "dev_name": None,
                "status": "active",
                "created": now_ts(),
                "updated": now_ts(),
                "topic_msg_id": None,
                "status_msg_id": None,
            }
            migrated.append(no)

    rebuild_indexes()
    logging.info("Загружено заказов: %d", len(orders))
    return migrated


# ===================== ВСПОМОГАТЕЛЬНОЕ =====================

esc = html.escape


def mention(user_id, name) -> str:
    return f'<a href="tg://user?id={user_id}">{esc(str(name))}</a>'


def progress_bar(stage: int) -> str:
    return "▰" * stage + "▱" * (TOTAL_STEPS - stage)


def btn(text, cb=None, url=None, style=None):
    """Inline-кнопка. style: primary (синяя) / success (зелёная) / danger (красная)."""
    kwargs = {"text": text}
    if cb:
        kwargs["callback_data"] = cb
    if url:
        kwargs["url"] = url
    if style:
        kwargs["style"] = style
    try:
        return InlineKeyboardButton(**kwargs)
    except Exception:
        kwargs.pop("style", None)
        return InlineKeyboardButton(**kwargs)


def kbtn(text, style=None):
    """Кнопка обычной клавиатуры (под строкой ввода)."""
    kwargs = {"text": text}
    if style:
        kwargs["style"] = style
    try:
        return KeyboardButton(**kwargs)
    except Exception:
        kwargs.pop("style", None)
        return KeyboardButton(**kwargs)


def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def tg_call(method, *args, **kwargs):
    """Вызов Telegram API с повтором при flood control и сетевых сбоях."""
    for attempt in range(1, 6):
        try:
            return await method(*args, **kwargs)
        except TelegramRetryAfter as e:
            logging.warning("Flood control, жду %s сек.", e.retry_after)
            await asyncio.sleep(e.retry_after + 1)
        except (TelegramNetworkError, TelegramServerError):
            if attempt == 5:
                raise
            await asyncio.sleep(2 * attempt)
    return await method(*args, **kwargs)


def run_bg(coro):
    """Фоновая задача; ссылка хранится, чтобы её не собрал сборщик мусора."""
    task = asyncio.create_task(coro)
    bg_tasks.add(task)
    task.add_done_callback(bg_tasks.discard)
    return task


async def react_ok(bot: Bot, message):
    """Ставит 👍 на принятый файл. Не получилось (старая версия Telegram/aiogram) — не страшно."""
    try:
        from aiogram.types import ReactionTypeEmoji

        await bot.set_message_reaction(
            chat_id=message.chat.id,
            message_id=message.message_id,
            reaction=[ReactionTypeEmoji(emoji="👍")],
        )
    except Exception:
        pass


async def safe_delete(message):
    try:
        await message.delete()
    except Exception:
        pass


async def temp_notice(bot: Bot, thread_id: int, text: str, markup=None, ttl: float = 10):
    """Короткая подсказка в теме заказа, которая сама исчезает — чат не засоряется.
    Обычная (inline) клавиатура на ней не трогает панель под строкой ввода."""
    try:
        sent = await tg_call(
            bot.send_message,
            chat_id=WORK_GROUP_ID,
            message_thread_id=thread_id,
            text=text[:4096],
            reply_markup=markup,
            parse_mode="HTML",
            disable_notification=True,
        )
    except Exception:
        logging.exception("Не удалось отправить подсказку в тему %s", thread_id)
        return None

    async def _later():
        await asyncio.sleep(ttl)
        try:
            await bot.delete_message(WORK_GROUP_ID, sent.message_id)
        except Exception:
            pass

    run_bg(_later())
    return sent


class Batcher:
    """Копит сообщения и отдаёт их одной пачкой после паузы.

    Каждое новое сообщение сбрасывает таймер. Пачки одного ключа
    обрабатываются строго по очереди (через Lock), поэтому ничего не
    перемешивается и не теряется.
    """

    def __init__(self, flush_cb):
        self.flush_cb = flush_cb
        self.buffers = {}
        self.timers = {}
        self.locks = {}

    def busy(self, key) -> bool:
        lock = self.locks.get(key)
        return key in self.buffers or bool(lock and lock.locked())

    def add(self, key, message, delay: float, bot):
        self.buffers.setdefault(key, []).append(message)
        old = self.timers.pop(key, None)
        if old:
            old.cancel()
        self.timers[key] = asyncio.create_task(self._run(key, delay, bot))

    def drop(self, key):
        self.buffers.pop(key, None)
        task = self.timers.pop(key, None)
        if task:
            task.cancel()

    async def _run(self, key, delay: float, bot):
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        # С этого момента таймер уже не отменяется новыми сообщениями —
        # они попадут в новый буфер и уйдут следующей пачкой.
        if self.timers.get(key) is asyncio.current_task():
            self.timers.pop(key, None)

        lock = self.locks.setdefault(key, asyncio.Lock())
        async with lock:
            messages = self.buffers.pop(key, [])
            if not messages:
                return
            try:
                await self.flush_cb(bot, key, messages)
            except Exception:
                logging.exception("Ошибка при отправке пачки (key=%s)", key)


async def send_album(bot: Bot, chat_id: int, thread_id, items: list):
    """Отправляет альбом. Telegram не принимает альбом из 1 файла — шлём обычным сообщением."""
    extra = {"message_thread_id": thread_id} if thread_id else {}

    if len(items) == 1:
        item = items[0]
        if isinstance(item, InputMediaPhoto):
            await tg_call(bot.send_photo, chat_id=chat_id, photo=item.media, **extra)
        elif isinstance(item, InputMediaVideo):
            await tg_call(bot.send_video, chat_id=chat_id, video=item.media, **extra)
        else:
            await tg_call(
                bot.send_document, chat_id=chat_id, document=item.media, **extra
            )
        return

    await tg_call(bot.send_media_group, chat_id=chat_id, media=items, **extra)


async def send_batch(
    bot: Bot,
    chat_id: int,
    messages: list,
    thread_id=None,
    captions_title: str = "",
):
    """Отправляет собранные сообщения: фото/видео — альбомами по 10, документы —
    отдельными альбомами, всё остальное (текст, голосовые, кружки) — копированием.
    """
    visual = []  # фото и видео (можно в одном альбоме)
    docs = []  # файлы-документы (только в своём альбоме)
    others = []  # текст, голосовые, стикеры и т.д.
    captions = []  # подписи к медиа (в альбоме они бы потерялись)

    for m in messages:
        if m.photo:
            visual.append(InputMediaPhoto(media=m.photo[-1].file_id))
        elif m.video:
            visual.append(InputMediaVideo(media=m.video.file_id))
        elif m.document and not m.animation:
            docs.append(InputMediaDocument(media=m.document.file_id))
        else:
            others.append(m)
            continue
        if m.caption:
            captions.append(m.caption)

    extra = {"message_thread_id": thread_id} if thread_id else {}
    failed = 0

    for group in (visual, docs):
        for i in range(0, len(group), ALBUM_SIZE):
            chunk = group[i : i + ALBUM_SIZE]
            try:
                await send_album(bot, chat_id, thread_id, chunk)
            except Exception:
                failed += len(chunk)
                logging.exception(
                    "Не удалось отправить альбом из %d файлов", len(chunk)
                )
            await asyncio.sleep(0.5)

    if captions:
        text = "\n\n".join(captions)
        if captions_title:
            text = f"{captions_title}\n{text}"
        try:
            await tg_call(bot.send_message, chat_id=chat_id, text=text[:4096], **extra)
        except Exception:
            logging.exception("Не удалось отправить подписи к файлам")

    for m in others:
        try:
            if captions_title and getattr(m, "text", None):  # текст клиента — с подписью
                await send_client_text(bot, chat_id, thread_id, m)
            else:
                await tg_call(m.copy_to, chat_id=chat_id, **extra)
        except Exception:
            failed += 1
            logging.exception("Не удалось скопировать сообщение %s", m.message_id)

    if failed:
        try:
            await tg_call(
                bot.send_message,
                chat_id=chat_id,
                text=f"⚠️ Не удалось доставить файлов: {failed}.",
                **extra,
            )
        except Exception:
            logging.exception("Не удалось отправить предупреждение об ошибке")


async def send_client_text(bot: Bot, chat_id: int, thread_id, message):
    """Текст клиента показываем команде с подписью «Клиент». Копия без подписи выглядела
    бы как уведомление самого бота — клиент мог бы написать «Оплата получена»."""
    extra = {"message_thread_id": thread_id} if thread_id else {}
    text = message.text or ""
    hidden = [
        e.url for e in (getattr(message, "entities", None) or [])
        if getattr(e, "type", None) == "text_link" and getattr(e, "url", None)
    ]
    if hidden:
        text += "\n\nСсылки в тексте:\n" + "\n".join(dict.fromkeys(hidden))
    if len(text.encode("utf-16-le")) // 2 <= 4000:
        await tg_call(
            bot.send_message, chat_id=chat_id,
            text=f"💬 <b>Клиент:</b>\n<blockquote>{esc(text)}</blockquote>",
            parse_mode="HTML", **extra,
        )
        return
    await tg_call(bot.send_message, chat_id=chat_id, text="💬 <b>Клиент</b> ⬇️", parse_mode="HTML", **extra)
    await tg_call(message.copy_to, chat_id=chat_id, **extra)


_INVISIBLE_RE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")


def is_blocked_file(m) -> bool:
    """Опасные файлы (exe, bat, apk и т.п.) от клиентов не принимаем. Проверяем
    расширение (без учёта регистра, хвостовых точек/пробелов и невидимых символов,
    которыми маскируют имя) и тип файла."""
    for kind in ("document", "audio", "video", "animation"):
        d = getattr(m, kind, None)
        if not d:
            continue
        name = getattr(d, "file_name", None) or ""
        name = _INVISIBLE_RE.sub("", name).strip().rstrip(" .").lower()
        if name.endswith(BLOCKED_EXT) or (getattr(d, "mime_type", None) or "").lower() in BLOCKED_MIME:
            return True
    return False


def valid_price(price: str) -> bool:
    return price in VIDEO_FILES


def is_file_message(m) -> bool:
    return bool(m.photo or m.video or m.document)


def is_collectable(m) -> bool:
    """Что принимаем в загрузку: файлы, а ещё аудио, голосовые и кружки."""
    return bool(
        m.photo or m.video or m.document or m.animation
        or getattr(m, "audio", None) or getattr(m, "voice", None)
        or getattr(m, "video_note", None)
    )


def is_uploadable(m) -> bool:
    """Что считается файлом при загрузке превью/готового заказа разработчиком."""
    return bool(m.photo or m.video or m.document or m.animation)


async def get_dev_name(bot: Bot, dev_id: int) -> str:
    if dev_id in dev_names:
        return dev_names[dev_id]
    try:
        member = await bot.get_chat_member(WORK_GROUP_ID, dev_id)
        name = member.user.full_name
    except Exception:
        name = f"ID {dev_id}"
    dev_names[dev_id] = name
    return name


# ===================== ПРИЛОЖЕНИЕ, ПРОМОКОДЫ, ПОДПИСКА =====================

# Подписка на канал перед заказом. Чтобы проверка работала, бот должен быть АДМИНОМ канала.
# Если бот не админ, проверить подписку нельзя — тогда заказ не блокируется.
# REQUIRE_SUBSCRIPTION=0 в переменных окружения отключает проверку совсем.
REQUIRE_SUBSCRIPTION = os.getenv("REQUIRE_SUBSCRIPTION", "1") != "0"
CHANNEL_CHAT = os.getenv("CHANNEL_CHAT") or "@" + CHANNEL_URL.rstrip("/").split("/")[-1]
_sub_ok = {}  # {user_id: до какого момента считаем подписанным}
PROMO_RE = re.compile(r"^[A-Z0-9_-]{3,20}$")


def app_url(go: str = "") -> str:
    return f"{WEBAPP_URL}?go={go}" if go else WEBAPP_URL


def app_btn(text, go: str = "", style=None):
    """Кнопка, которая открывает мини-приложение (go: order / orders / req)."""
    kwargs = {"text": text, "web_app": WebAppInfo(url=app_url(go))}
    if style:
        kwargs["style"] = style
    try:
        return InlineKeyboardButton(**kwargs)
    except Exception:
        kwargs.pop("style", None)
        return InlineKeyboardButton(**kwargs)


PAY_READY = -1  # реквизиты клиенту доступны в приложении (сообщения в чате больше нет)


def order_app_btn(style="primary"):
    """Главная кнопка «Заказать эдит»: приложение, а без WEBAPP_URL — старый выбор тарифа."""
    if WEBAPP_URL:
        return app_btn("🎬 Заказать эдит", "order", style=style)
    return btn("🎬 Заказать эдит", "menu_order", style=style)


MINIAPP_SHORT = os.getenv("MINIAPP_SHORT", "").strip().strip("/")  # короткое имя из BotFather /newapp
MINIAPP_DIRECT = os.getenv("MINIAPP_DIRECT", "1") != "0"  # 0 — открывать через чат с ботом


def job_link(order):
    """Ссылка, которая открывает заказ в приложении сразу, без захода в бота."""
    username = bot_info.get("username")
    if not (WEBAPP_URL and username) or order["status"] != "active":
        return None
    if not MINIAPP_DIRECT:
        return f"https://t.me/{username}?start=job_{order['no']}"
    base = f"https://t.me/{username}/{MINIAPP_SHORT}" if MINIAPP_SHORT else f"https://t.me/{username}"
    return f"{base}?startapp=job_{order['no']}"


def card_kb(order):
    """Кнопка под карточкой заказа в рабочей теме: открыть заказ в приложении.
    В группах кнопки web_app запрещены, поэтому ссылка ведёт в бота, а он открывает приложение."""
    link = job_link(order)
    if not link:
        return None
    return kb([[btn("📱 Открыть в приложении", url=link)]])


def pay_amount(order):
    return order.get("pay_amount") or order["price"]


def discounted(price, percent: int) -> int:
    return max(1, (int(price) * (100 - int(percent)) + 50) // 100)


def promo_check(code, user_id: int):
    """(промокод или None, ошибка или None). Пустой код — не ошибка."""
    code = str(code or "").strip().upper()
    if not code:
        return None, None
    promo = promos.get(code)
    if not promo:
        return None, "Такого промокода нет"
    if promo.get("max_uses") and promo.get("used", 0) >= promo["max_uses"]:
        return None, "Промокод уже закончился"
    if user_id in promo.get("users", []):
        return None, "Ты уже использовал(а) этот промокод"
    return {"code": code, "percent": int(promo["percent"])}, None


async def is_subscribed(bot: Bot, user_id: int) -> bool:
    if not REQUIRE_SUBSCRIPTION or is_dev_id(user_id):
        return True
    if _sub_ok.get(user_id, 0) > time.monotonic():
        return True
    try:
        member = await bot.get_chat_member(CHANNEL_CHAT, user_id)
    except Exception:
        logging.warning("Не удалось проверить подписку на %s — сделай бота админом канала", CHANNEL_CHAT)
        return True
    if member.status in ("left", "kicked") or getattr(member, "is_member", True) is False:
        return False
    if len(_sub_ok) > 5000:
        _sub_ok.clear()
    _sub_ok[user_id] = time.monotonic() + 600
    return True


def preview_info(messages):
    """Какой файл из превью показать клиенту в приложении (видео или картинка)."""
    for m in messages:
        if m.video:
            f, kind, mime = m.video, "video", m.video.mime_type or "video/mp4"
        elif m.animation:
            f, kind, mime = m.animation, "video", m.animation.mime_type or "video/mp4"
        elif m.photo:
            f, kind, mime = m.photo[-1], "photo", "image/jpeg"
        elif m.document and (m.document.mime_type or "").startswith(("video/", "image/")) \
                and m.document.mime_type != "image/svg+xml":
            f, kind, mime = m.document, "video" if m.document.mime_type.startswith("video/") else "photo", m.document.mime_type
        else:
            continue
        return {"kind": kind, "file_id": f.file_id, "size": f.file_size or 0, "mime": mime}
    return None


# ===================== ТЕКСТЫ И КЛАВИАТУРЫ: КЛИЕНТ =====================


def main_menu_text(user_id: int) -> str:
    text = (
        "🖤 <b>CORTEX EDITS</b>\n"
        "<i>Эдиты для твоей техники</i>\n\n"
        "🚲 BMX · 🛴 Самокаты · 🏍 Мото"
    )
    order_no = user_active.get(user_id)
    if order_no:
        order = orders[order_no]
        text += (
            f"\n\n🖤 <b>Заказ №{order['no']}</b>\n"
            f"{progress_bar(order['stage'])} {order['stage']}/{TOTAL_STEPS}"
            f" · {STEP_NAMES[order['stage']]}"
        )
    return text


def main_menu_kb(user_id: int):
    orders_label = "📦 Заказы" + (" • 1" if user_id in user_active else "")
    rows = [
        [order_app_btn()],
        [
            app_btn(orders_label, "orders") if WEBAPP_URL else btn(orders_label, "menu_orders"),
            btn("🛠 Поддержка", "menu_profile"),
        ],
        [btn("⭐ Отзывы и работы", url=REVIEWS_URL)],
        [btn("🔒 Приватный канал", "menu_private")],
    ]
    if is_dev_id(user_id):
        rows.append([btn("⚙️ Настройки", "menu_settings")])
    return kb(rows)


def prices_kb():
    return kb([
        [btn("🖤 Эдит за 50 ₽", "price_50", style="success")],
        [btn("🖤 Эдит за 100 ₽", "price_100", style="success")],
        [btn("🖤 Эдит за 150 ₽", "price_150", style="success")],
        [btn("🏠 Главное меню", "menu_home")],
    ])


def back_to_menu_kb():
    return kb([[btn("🏠 Главное меню", "menu_home")]])


def upload_reply_kb():
    return ReplyKeyboardMarkup(
        keyboard=[[kbtn(BTN_DONE, "success")], [kbtn(BTN_CANCEL, "danger")]],
        resize_keyboard=True,
        input_field_placeholder="Кидай видео, фото и пожелания…",
    )


def build_client_text(order) -> str:
    stage = order["stage"]
    descriptions = {
        1: "Заявка у нас 🖤\nСкоро возьмём в работу. Уточнения — сюда.",
        2: "Делаем эдит 🖤\nВопросы — сюда.",
        3: (
            "Превью готово 🖤\nПосмотри и оплати в приложении 👇"
            if WEBAPP_URL
            else "Превью выше 👆\nНравится — оплати и нажми «Я оплатил(а)»."
        ),
        4: "Оплата получена ✅\nГотовим файл.",
        5: "Готово 🖤\nВсё ок — жми «Завершить». Правки — просто напиши.",
    }
    return (
        f"🖤 <b>Заказ №{order['no']}</b> · {esc(str(pay_amount(order)))} ₽\n"
        f"{progress_bar(stage)} {stage}/{TOTAL_STEPS} · {STEP_NAMES[stage]}\n\n"
        f"<blockquote>{descriptions[stage]}</blockquote>"
    )


def client_status_kb(order):
    no, stage = order["no"], order["stage"]
    rows = []
    if WEBAPP_URL and order["status"] == "active":
        if stage == 3:
            rows.append([app_btn("💳 Оплатить", "orders", style="success")])
        else:
            rows.append([app_btn("📱 Статус", "orders")])
    elif order["status"] == "active" and stage == 3 and not order.get("pay_msg_id"):
        rows.append([btn("💳 Как оплатить?", f"c_req_{no}", style="success")])
    if order["status"] == "active" and stage == 5:
        rows.append([btn("✅ Завершить заказ", f"c_done_{no}", style="success")])
    if stage == 1:
        rows.append([btn("📢 Наш канал", url=CHANNEL_URL, style="primary")])
    if order["status"] == "active" and stage <= 3:
        rows.append([btn("❌ Отменить", f"c_cancel_{no}", style="danger")])
    return kb(rows)


def orders_screen(user_id: int):
    lines = ["📦 <b>Мои заказы</b>\n"]
    active_order = orders.get(user_active.get(user_id))
    rows = []

    if active_order:
        o = active_order
        lines.append(
            f"🟢 <b>Заказ №{o['no']}</b> · {esc(str(o['price']))} ₽\n"
            f"{progress_bar(o['stage'])}  Шаг {o['stage']} из {TOTAL_STEPS}"
            f" · {STEP_NAMES[o['stage']]}\n"
            f"🕒 {fmt_ts(o['created'])}"
        )
        if o["stage"] <= 3:
            rows.append([btn("❌ Отменить заказ", f"c_cancel_{o['no']}", style="danger")])
        elif o["stage"] == 5:
            rows.append([btn("✅ Завершить заказ", f"c_done_{o['no']}", style="success")])
    else:
        lines.append("Активных заказов нет.")
        rows.append([btn("🎬 Заказать эдит", "menu_order", style="primary")])

    history = sorted(
        (
            o
            for o in orders.values()
            if o["user_id"] == user_id and o["status"] != "active"
            and not o.get("hidden_client")
        ),
        key=lambda o: o["created"],
        reverse=True,
    )[:MAX_HISTORY]

    lines.append("\n🗂 <b>История</b>")
    if history:
        for o in history:
            mark = "✅" if o["status"] == "done" else "✖"
            lines.append(
                f"{mark} №{o['no']} · {esc(str(o['price']))} ₽ · {fmt_ts(o['updated'])}"
            )
    else:
        lines.append("<i>Пока пусто — самое время сделать первый эдит 🖤</i>")

    rows.append([btn("🏠 Главное меню", "menu_home")])
    return "\n".join(lines), kb(rows)


def is_status_message(user_id: int, message_id: int) -> bool:
    """Это сообщение — статус заказа (шаги 1–5)? Такие сообщения не удаляем."""
    return any(
        o["user_id"] == user_id and o.get("status_msg_id") == message_id
        for o in orders.values()
    )


async def leave_screen(callback: CallbackQuery):
    """Закрывает экран, с которого ушёл клиент. Сообщение со статусом заказа
    не удаляется — из него только убирается нажатая кнопка (чтобы не плодить
    дубли экранов)."""
    msg = callback.message
    if is_status_message(callback.from_user.id, msg.message_id):
        markup = getattr(msg, "reply_markup", None)
        if markup:
            rows = [
                [b for b in row if b.callback_data != callback.data]
                for row in markup.inline_keyboard
            ]
            rows = [row for row in rows if row]
            try:
                await msg.edit_reply_markup(reply_markup=kb(rows))
            except Exception:
                pass
        return
    try:
        await msg.delete()
    except Exception:
        pass


async def remove_reply_kb(bot: Bot, chat_id: int):
    """Убирает клавиатуру «Готово / Отменить» из-под строки ввода."""
    try:
        m = await bot.send_message(chat_id, "🏠", reply_markup=ReplyKeyboardRemove())
        await bot.delete_message(chat_id, m.message_id)
    except Exception:
        pass


async def show_main_menu(bot: Bot, chat_id: int):
    # В личке chat_id совпадает с id пользователя
    text = main_menu_text(chat_id)
    markup = main_menu_kb(chat_id)
    try:
        await bot.send_photo(
            chat_id=chat_id,
            photo=FSInputFile("menu.jpg"),
            caption=text,
            reply_markup=markup,
            parse_mode="HTML",
        )
    except Exception:
        await bot.send_message(
            chat_id=chat_id, text=text, reply_markup=markup, parse_mode="HTML"
        )


# ===================== НАСТРОЙКИ И АДМИН-ПАНЕЛЬ =====================
# Панель открывается в личке с ботом и выезжает снизу, как кнопки «Готово / Отменить».
# Обычным исполнителям доступны реквизиты, их заказы и статистика, админу — ещё и
# управление ботом (по юзернейму ADMIN_USERNAME, дальше админ привязывается по ID).

ADMIN_USERNAME = "vovkalolk"

S_REQ = "💳 Реквизиты"
S_MY = "📋 Мои заказы"
S_STAT = "📊 Моя статистика"
S_ADMIN = "🛡 Админ-панель"
S_CLOSE = "✖ Закрыть панель"
A_STAT = "📊 Статистика"
A_ACTIVE = "🗂 Все активные"
A_PAUSE = "⏸ Пауза приёма"
A_OPEN = "▶️ Открыть приём"
A_CAST = "📢 Рассылка"
A_DEVS = "👥 Исполнители"
A_BANS = "🚫 Баны"
A_CSV = "📥 Экспорт CSV"
A_BACK = "⬅️ Назад"
CANCEL_INPUT = "✖ Отмена"

DEV_LABELS = {S_REQ, S_MY, S_STAT, S_ADMIN, S_CLOSE}
ADMIN_LABELS = {A_STAT, A_ACTIVE, A_PAUSE, A_OPEN, A_CAST, A_DEVS, A_BANS, A_CSV, A_BACK}
MAX_BROADCAST_LEN = 1000


def is_admin(user) -> bool:
    """Админ — только по ID (ADMIN_IDS или уже привязан).

    Первый вход по юзернейму ADMIN_USERNAME привязывает ID, но ТОЛЬКО если человек уже
    в списке исполнителей: иначе любой, кто займёт освободившийся ник, стал бы админом
    навсегда (админ видит всех клиентов, делает рассылки и банит)."""
    if user is None:
        return False
    if user.id in admin_ids or user.id in ENV_ADMIN_IDS:
        return True
    if user.username and user.username.lower() == ADMIN_USERNAME.lower():
        if user.id in DEV_IDS:
            admin_ids.add(user.id)
            save_state()
            logging.info("Админ привязан: %s", user.id)
            return True
        logging.warning("Отказ: @%s пытается стать админом, но ID %s не исполнитель", user.username, user.id)
    return False


def is_dev_id(uid: int) -> bool:
    return uid in DEV_IDS or uid in admin_ids


def is_owner(uid: int) -> bool:
    return uid == OWNER_ID or uid in admin_ids


def is_staff(user) -> bool:
    return user is not None and (is_dev_id(user.id) or is_admin(user))


def accepting_orders() -> bool:
    return bool(bot_flags.get("accepting", True))


def topic_link(thread_id: int) -> str:
    cid = str(WORK_GROUP_ID)
    internal = cid[4:] if cid.startswith("-100") else cid.lstrip("-")
    return f"https://t.me/c/{internal}/{thread_id}"


def price_int(order) -> int:
    try:
        return int(order.get("pay_amount") or order.get("price") or 0)
    except (TypeError, ValueError):
        return 0


def settings_reply_kb(user):
    row2 = [kbtn(S_STAT)]
    if is_admin(user):
        row2.append(kbtn(S_ADMIN, "primary"))
    return ReplyKeyboardMarkup(
        keyboard=[[kbtn(S_REQ), kbtn(S_MY)], row2, [kbtn(S_CLOSE, "danger")]],
        resize_keyboard=True,
        input_field_placeholder="⚙️ Настройки",
    )


def admin_reply_kb():
    toggle = A_PAUSE if accepting_orders() else A_OPEN
    return ReplyKeyboardMarkup(
        keyboard=[
            [kbtn(A_STAT), kbtn(A_ACTIVE)],
            [kbtn(toggle), kbtn(A_CAST)],
            [kbtn(A_DEVS), kbtn(A_BANS)],
            [kbtn(A_CSV), kbtn(A_BACK)],
        ],
        resize_keyboard=True,
        input_field_placeholder="🛡 Админ-панель",
    )


def cancel_input_kb():
    return ReplyKeyboardMarkup(
        keyboard=[[kbtn(CANCEL_INPUT, "danger")]],
        resize_keyboard=True,
        input_field_placeholder="Пришли ответ или нажми «Отмена»",
    )


async def send_settings_panel(bot: Bot, user, note: str = ""):
    text = "⚙️ <b>Настройки</b>"
    if is_admin(user):
        text += "  ·  🛡 админ"
    text += "\n<i>Панель открыта внизу 👇</i>"
    if note:
        text = f"{note}\n\n{text}"
    await bot.send_message(
        user.id, text, reply_markup=settings_reply_kb(user), parse_mode="HTML"
    )


async def send_admin_panel(bot: Bot, uid: int):
    state = "🟢 приём заказов открыт" if accepting_orders() else "⏸ приём заказов на паузе"
    await bot.send_message(
        uid,
        f"🛡 <b>Админ-панель</b>\n<i>{state}</i>",
        reply_markup=admin_reply_kb(),
        parse_mode="HTML",
    )


# ---------- реквизиты: проверка ----------
# Номер карты проверяется по алгоритму Луна (ловит опечатки), телефон — по формату
# СБП (+7 / 8 и 10 цифр), счёт — 20 цифр. Без хотя бы одного из них реквизиты не принимаются.
PHONE_RE = re.compile(
    r"(?<!\d)(?:\+7|8|7)[\s\-]*\(?\d{3}\)?[\s\-]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}(?!\d)"
)
CARD_RE = re.compile(r"(?<!\d)\d(?:[ \-]?\d){12,18}(?!\d)")
ACCOUNT_RE = re.compile(r"(?<!\d)\d{20}(?!\d)")
BANK_WORDS = (
    "банк", "bank", "сбер", "тинькофф", "т-банк", "т банк", "тбанк", "tinkoff",
    "альфа", "втб", "райф", "газпром", "озон", "ozon", "юмани", "yoomoney", "яндекс",
    "мтс", "почта", "россельхоз", "открытие", "совком", "псб", "промсвяз", "мкб",
    "уралсиб", "ак барс", "хоум", "вайлдберриз", "дом.рф",
)


def luhn_ok(num: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(num)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def fmt_card(digits: str) -> str:
    return " ".join(digits[i : i + 4] for i in range(0, len(digits), 4))


def fmt_phone(digits: str) -> str:
    return f"+7 {digits[1:4]} {digits[4:7]}-{digits[7:9]}-{digits[9:11]}"


def check_requisites(text):
    """Проверка реквизитов. Возвращает (ошибки, предупреждения, найденное)."""
    errors, warnings, found = [], [], []
    text = (text or "").strip()
    if len(text) < 10:
        return ["Слишком коротко — укажи номер карты или телефон для СБП."], [], []
    if len(text) > MAX_REQUISITES_LEN:
        return [f"Слишком длинно — до {MAX_REQUISITES_LEN} символов."], [], []

    for m in PHONE_RE.finditer(text):
        digits = re.sub(r"\D", "", m.group())
        if digits[0] == "8":
            digits = "7" + digits[1:]
        found.append(f"📱 СБП / телефон: <code>{fmt_phone(digits)}</code>")
    rest = PHONE_RE.sub(lambda m: " " * len(m.group()), text)

    for m in ACCOUNT_RE.finditer(rest):
        found.append(f"🏦 Счёт: <code>{m.group()}</code>")
    rest = ACCOUNT_RE.sub(lambda m: " " * len(m.group()), rest)

    for m in CARD_RE.finditer(rest):
        digits = re.sub(r"\D", "", m.group())
        if luhn_ok(digits):
            found.append(f"💳 Карта: <code>{fmt_card(digits)}</code>")
        else:
            errors.append(
                f"Номер карты …{digits[-4:]} не проходит проверку — похоже на опечатку в цифрах."
            )

    if not found and not errors:
        errors.append(
            "Не нашёл номер карты, телефон для СБП или счёт (20 цифр)."
            " Цифры пиши подряд или группами."
        )
    if not errors:
        low = text.lower()
        if not re.search(r"[A-Za-zА-Яа-яЁё]{2,}", text):
            warnings.append("Добавь имя получателя и банк — клиенты охотнее платят, когда видят, кому.")
        elif not any(w in low for w in BANK_WORDS):
            warnings.append("Не вижу название банка — клиенту будет проще, если его указать.")
    return errors, warnings, found


_LABEL_WORDS_RE = re.compile(r"(?i)\b(карта|карты|сбп|номер|телефон|тел|счёт|счет)\b[\s:.\-–—]*")


def requisites_lines(text) -> list:
    """Реквизиты для клиента: каждый номер — отдельная строка в <code> (копируется одним
    нажатием), имя и банк — обычным текстом. Если номеров не нашли — всё в <code>."""
    text = (text or "").strip()
    cards, phones, accounts = [], [], []
    rest = text
    for m in PHONE_RE.finditer(rest):
        d = re.sub(r"\D", "", m.group())
        d = "7" + d[1:] if d[0] == "8" else d
        phones.append(fmt_phone(d))
    rest = PHONE_RE.sub(" ", rest)
    for m in ACCOUNT_RE.finditer(rest):
        accounts.append(m.group())
    rest = ACCOUNT_RE.sub(" ", rest)
    for m in CARD_RE.finditer(rest):
        d = re.sub(r"\D", "", m.group())
        if luhn_ok(d):
            cards.append(fmt_card(d))
    rest = CARD_RE.sub(" ", rest)
    lines = []
    for v in dict.fromkeys(cards):
        lines.append(f"💳 Карта: <code>{v}</code>")
    for v in dict.fromkeys(phones):
        lines.append(f"📱 СБП: <code>{v}</code>")
    for v in dict.fromkeys(accounts):
        lines.append(f"🏦 Счёт: <code>{v}</code>")
    if not lines:
        return [f"<code>{esc(text)}</code>"]
    rest = _LABEL_WORDS_RE.sub(" ", rest)
    rest = re.sub(r"\s+", " ", rest)
    rest = re.sub(r"(?:\s*[·|,;]\s*){2,}", " · ", rest).strip(" \t\n·|,;:–—-")
    if rest:
        lines.append(f"👤 {esc(rest)}")
    return lines


def requisites_problem(dev_id):
    """None, если у исполнителя есть нормальные реквизиты; иначе — что не так."""
    text = dev_requisites.get(dev_id)
    if not text:
        return MSG_NO_REQUISITES
    errors, _, _ = check_requisites(text)
    if errors:
        return (
            "💳 Сохранённые реквизиты не прошли проверку: "
            + " ".join(errors)
            + " Обнови их в приложении: Команда → Реквизиты."
        )
    return None


def requisites_link_kb():
    if WEBAPP_URL:
        return kb([[app_btn("💳 Добавить реквизиты", "req", style="primary")]])
    username = bot_info.get("username")
    if not username:
        return None
    return kb([[
        btn("💳 Добавить реквизиты", url=f"https://t.me/{username}?start=requisites", style="primary")
    ]])


async def show_requisites(bot: Bot, uid: int):
    """Реквизиты теперь меняются только в мини-приложении."""
    text = (
        "💳 <b>Реквизиты — в приложении</b>\n"
        "<i>Открой «Команда» → «Реквизиты», сохрани их там — бот сам отправит клиенту "
        "вместе с превью.</i>"
    )
    markup = kb([[app_btn("💳 Открыть реквизиты", "req", style="primary")]]) if WEBAPP_URL else None
    await bot.send_message(uid, text, reply_markup=markup, parse_mode="HTML")


# ---------- заказы и статистика исполнителя ----------
async def show_my_orders(bot: Bot, uid: int):
    active = [o for o in orders.values() if o["status"] == "active"]
    mine = [o for o in active if o.get("dev_id") == uid]
    free = [o for o in active if o.get("dev_id") is None]

    def line(o):
        return (
            f"▪️ <a href=\"{topic_link(o['thread_id'])}\">№{o['no']}</a>"
            f" · {esc(str(o['price']))} ₽ · {SHORT_STEPS[o['stage']]}"
        )

    lines = ["📋 <b>Мои заказы</b>\n"]
    lines += [line(o) for o in mine[:15]] or ["<i>Активных нет</i>"]
    lines.append("\n🟢 <b>Свободные</b>")
    lines += [line(o) for o in free[:15]] or ["<i>Свободных нет</i>"]
    await bot.send_message(
        uid, "\n".join(lines), parse_mode="HTML", disable_web_page_preview=True
    )


async def show_my_stats(bot: Bot, uid: int):
    now = now_ts()
    done = [o for o in orders.values() if o.get("dev_id") == uid and o["status"] == "done"]
    week = [o for o in done if now - o.get("updated", 0) <= 7 * 86400]
    work = [
        o for o in orders.values() if o["status"] == "active" and o.get("dev_id") == uid
    ]
    text = (
        "📊 <b>Моя статистика</b>\n\n"
        f"✅ Выдано всего: <b>{len(done)}</b> · {sum(price_int(o) for o in done)} ₽\n"
        f"🗓 За 7 дней: <b>{len(week)}</b> · {sum(price_int(o) for o in week)} ₽\n"
        f"🔧 Сейчас в работе: <b>{len(work)}</b>"
    )
    await bot.send_message(uid, text, parse_mode="HTML")


# ---------- админ: статистика, список, экспорт ----------
async def show_admin_stats(bot: Bot, uid: int):
    now = now_ts()
    allo = list(orders.values())
    done = [o for o in allo if o["status"] == "done"]
    cancelled = [o for o in allo if o["status"] == "cancelled"]
    active = [o for o in allo if o["status"] == "active"]

    def new_since(days):
        return len([o for o in allo if now - o.get("created", 0) <= days * 86400])

    top = {}
    for o in done:
        name = o.get("dev_name") or "—"
        top[name] = top.get(name, 0) + 1
    top_lines = [
        f"▪️ {esc(n)} — {c}" for n, c in sorted(top.items(), key=lambda x: -x[1])[:5]
    ] or ["<i>пока нет</i>"]
    text = (
        "📊 <b>Статистика</b>\n\n"
        f"📦 Всего заказов: <b>{len(allo)}</b>\n"
        f"🟢 Активных: <b>{len(active)}</b> · ✅ выдано: <b>{len(done)}</b>"
        f" · ✖ отменено: <b>{len(cancelled)}</b>\n"
        f"💰 Выручка (выдано): <b>{sum(price_int(o) for o in done)} ₽</b>\n\n"
        f"🆕 Новых: сутки <b>{new_since(1)}</b> · неделя <b>{new_since(7)}</b>"
        f" · месяц <b>{new_since(30)}</b>\n"
        f"👥 Клиентов в заказах: <b>{len({o['user_id'] for o in allo})}</b>"
        f" · запускали бота: <b>{len(known_users)}</b>\n"
        f"🚫 В бане: <b>{len(banned)}</b>\n\n"
        "🏆 <b>Топ исполнителей</b>\n" + "\n".join(top_lines)
    )
    await bot.send_message(uid, text, parse_mode="HTML")


async def show_admin_active(bot: Bot, uid: int):
    active = sorted(
        (o for o in orders.values() if o["status"] == "active"), key=lambda o: o["created"]
    )
    lines = [f"🗂 <b>Активные заказы ({len(active)})</b>\n"]
    for o in active[:25]:
        dev = esc(o.get("dev_name") or "свободен")
        lines.append(
            f"▪️ <a href=\"{topic_link(o['thread_id'])}\">№{o['no']}</a>"
            f" · {esc(str(o['price']))} ₽ · {SHORT_STEPS[o['stage']]} · {dev}"
        )
    if not active:
        lines.append("<i>Активных заказов нет</i>")
    elif len(active) > 25:
        lines.append(f"… и ещё {len(active) - 25}")
    await bot.send_message(
        uid, "\n".join(lines), parse_mode="HTML", disable_web_page_preview=True
    )


def csv_safe(value) -> str:
    """Защита от формул в Excel: значения, начинающиеся с = + - @, экранируем."""
    text = "" if value is None else str(value)
    risky = ("=", "+", "-", "@", "\t", "\r", "\n", "＝", "＋", "－", "＠")
    return "'" + text if text.startswith(risky) else text


STATUS_NAMES = {"active": "Активен", "done": "Выдан", "cancelled": "Отменён"}


def orders_csv_bytes() -> bytes:
    """Таблица заказов для Excel: разделитель «;» и UTF-8 с меткой — открывается
    по столбцам и без «кракозябр»."""
    buf = io.StringIO()
    # все ячейки в кавычках: даже Excel с другим разделителем не разрежет текст клиента
    writer = csv.writer(buf, delimiter=";", quoting=csv.QUOTE_ALL)
    writer.writerow([
        "№", "Создан", "Обновлён", "Статус", "Шаг", "Тариф, ₽", "ID клиента", "Юзернейм",
        "Имя клиента", "ID исполнителя", "Исполнитель", "Тип эдита", "Формат", "Длина",
        "Пожелания", "Ссылка", "Оценка", "Отзыв",
    ])

    def date(ts):
        try:
            return datetime.fromtimestamp(ts, TZ).strftime("%d.%m.%Y %H:%M")
        except Exception:
            return ""

    for o in sorted(orders.values(), key=lambda x: x["no"]):
        app = o.get("app") or {}
        review = o.get("review") or {}
        kind = ""
        if app:
            kind = app.get("topic") if app.get("edit_type") == "other" else "Про технику"
        writer.writerow([
            o["no"], date(o.get("created")), date(o.get("updated")),
            STATUS_NAMES.get(o["status"], o["status"]), SHORT_STEPS.get(o["stage"], o["stage"]),
            csv_safe(o.get("price")), o["user_id"], csv_safe(o.get("client_username")),
            csv_safe(o.get("client_name")), o.get("dev_id") or "", csv_safe(o.get("dev_name")),
            csv_safe(kind), app.get("format", ""), app.get("length", ""),
            csv_safe(app.get("wishes")), csv_safe(app.get("ref_link")),
            review.get("stars", ""), csv_safe(review.get("comment")),
        ])
    return buf.getvalue().encode("utf-8-sig")


async def send_orders_csv(bot: Bot, uid: int):
    await bot.send_document(
        uid,
        BufferedInputFile(orders_csv_bytes(), filename="orders.csv"),
        caption=f"📥 Заказов: {len(orders)}",
    )


# ---------- админ: исполнители ----------
async def show_devs(bot: Bot, uid: int):
    lines = [f"👥 <b>Исполнители ({len(DEV_IDS)})</b>\n"]
    rows = []
    for d in DEV_IDS:
        name = await get_dev_name(bot, d)
        crown = " 👑" if d == OWNER_ID else ""
        lines.append(f"▪️ {esc(name)}{crown} · <code>{d}</code>")
        if d in extra_devs:
            rows.append([btn(f"➖ {name}", f"adm_devrm_{d}", style="danger")])
    admins = sorted(admin_ids | ENV_ADMIN_IDS)
    lines.append(
        "\n🛡 <b>Админы:</b> " + (", ".join(f"<code>{a}</code>" for a in admins) or "—")
    )
    rows.append([btn("➕ Добавить исполнителя", "adm_devadd", style="success")])
    await bot.send_message(uid, "\n".join(lines), reply_markup=kb(rows), parse_mode="HTML")


# ---------- админ: баны ----------
async def show_bans(bot: Bot, uid: int):
    rows = [[btn(f"🔓 Разбанить {b}", f"adm_unban_{b}")] for b in sorted(banned)[:20]]
    rows.append([btn("➕ Забанить по ID", "adm_banadd", style="danger")])
    text = f"🚫 <b>Баны ({len(banned)})</b>\n<i>Забаненные не могут пользоваться ботом.</i>"
    await bot.send_message(uid, text, reply_markup=kb(rows), parse_mode="HTML")


# ---------- рассылка ----------
async def run_broadcast(bot: Bot, admin_id: int, text: str):
    ok = fail = 0
    for uid in [u for u in list(known_users) if u not in banned and u != admin_id]:
        try:
            await bot.send_message(uid, text, disable_web_page_preview=True)
            ok += 1
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
            try:
                await bot.send_message(uid, text, disable_web_page_preview=True)
                ok += 1
            except Exception:
                fail += 1
        except Exception:
            fail += 1
        await asyncio.sleep(0.06)
    try:
        await bot.send_message(
            admin_id, f"📢 Рассылка завершена\n✅ Доставлено: {ok}\n⚠️ Не доставлено: {fail}"
        )
    except Exception:
        pass


# ---------- обработчики ----------
def settings_filter(m: Message) -> bool:
    user = m.from_user
    if user is None or not m.text:
        return False
    if m.text in ADMIN_LABELS:
        return is_admin(user)
    if m.text in DEV_LABELS:
        return is_staff(user)
    return False


@router.message(Command("settings"), F.chat.type == "private")
async def cmd_settings(message: Message, bot: Bot):
    if is_staff(message.from_user):
        settings_wait.pop(message.from_user.id, None)
        await send_settings_panel(bot, message.from_user)


@router.callback_query(F.data == "menu_settings")
async def cb_menu_settings(callback: CallbackQuery, bot: Bot):
    if not is_staff(callback.from_user):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.answer()
    settings_wait.pop(callback.from_user.id, None)
    await send_settings_panel(bot, callback.from_user)


@router.message(F.chat.type == "private", settings_filter)
async def settings_buttons(message: Message, bot: Bot):
    user, text, uid = message.from_user, message.text, message.from_user.id
    settings_wait.pop(uid, None)  # переход по меню отменяет незаконченный ввод
    req_pending.pop(uid, None)

    if text == S_REQ:
        await show_requisites(bot, uid)
    elif text == S_MY:
        await show_my_orders(bot, uid)
    elif text == S_STAT:
        await show_my_stats(bot, uid)
    elif text == S_ADMIN:
        await send_admin_panel(bot, uid)
    elif text == S_CLOSE:
        await bot.send_message(uid, "Панель закрыта. Открыть снова — /settings", reply_markup=ReplyKeyboardRemove())
    elif text == A_BACK:
        await send_settings_panel(bot, user)
    elif text == A_STAT:
        await show_admin_stats(bot, uid)
    elif text == A_ACTIVE:
        await show_admin_active(bot, uid)
    elif text in (A_PAUSE, A_OPEN):
        bot_flags["accepting"] = text == A_OPEN
        save_state()
        await send_admin_panel(bot, uid)
    elif text == A_CAST:
        settings_wait[uid] = {"kind": "cast"}
        await message.answer(
            f"📢 Пришли текст рассылки (до {MAX_BROADCAST_LEN} символов).\n"
            f"Получат все, кто запускал бота: <b>{len(known_users - banned)}</b>.",
            reply_markup=cancel_input_kb(),
            parse_mode="HTML",
        )
    elif text == A_DEVS:
        await show_devs(bot, uid)
    elif text == A_BANS:
        await show_bans(bot, uid)
    elif text == A_CSV:
        await send_orders_csv(bot, uid)


@router.message(
    F.chat.type == "private",
    lambda m: m.from_user is not None
    and m.from_user.id in settings_wait
    and not (m.text or "").startswith("/"),
)
async def settings_input(message: Message, bot: Bot):
    user = message.from_user
    uid = user.id
    wait = settings_wait.get(uid)
    text = (message.text or "").strip()
    if not is_staff(user):  # доступ могли отобрать, пока шёл ввод
        settings_wait.pop(uid, None)
        req_pending.pop(uid, None)
        return

    if text == CANCEL_INPUT:
        settings_wait.pop(uid, None)
        req_pending.pop(uid, None)
        await send_settings_panel(bot, user, note="↩️ Отменено")
        return
    if not text:
        await message.answer("Пришли ответ текстом или нажми «Отмена».")
        return

    kind = wait["kind"]
    if kind == "req":
        errors, warnings, found = check_requisites(text)
        if errors:
            await message.answer(
                "⚠️ <b>Не сохранил — проверь реквизиты:</b>\n"
                + "\n".join(f"▪️ {e}" for e in errors)
                + "\n\n<i>Пришли исправленный вариант или нажми «Отмена».</i>",
                parse_mode="HTML",
            )
            return
        req_pending[uid] = text
        lines = ["💳 <b>Так увидит клиент</b>", ""]
        lines += requisites_lines(text)
        lines += [""]
        lines += [f"⚠️ {w}" for w in warnings]
        lines += ["<i>Нажми на номер — он копируется отдельно.</i>", "Сохранить?"]
        await message.answer(
            "\n".join(lines),
            reply_markup=kb([[
                btn("✅ Сохранить", "set_req_ok", style="success"),
                btn("✏️ Ввести заново", "set_req_redo"),
            ]]),
            parse_mode="HTML",
        )
        return

    if not is_admin(user):  # дальше — только админские режимы
        settings_wait.pop(uid, None)
        return

    if kind == "cast":
        if len(text) > MAX_BROADCAST_LEN:
            await message.answer(f"Слишком длинно — до {MAX_BROADCAST_LEN} символов.")
            return
        settings_wait.pop(uid, None)
        broadcast_pending[uid] = text
        count = len(known_users - banned - {uid})
        await message.answer(
            f"📢 <b>Предпросмотр</b>\n\n{esc(text)}\n\nОтправить <b>{count}</b> получателям?",
            reply_markup=kb([[
                btn(f"✅ Отправить ({count})", "adm_castgo", style="success"),
                btn("✖ Отмена", "adm_castno", style="danger"),
            ]]),
            parse_mode="HTML",
        )
        return

    if kind in ("adddev", "ban"):
        if not text.isdigit() or not (5 <= len(text) <= 15):
            await message.answer("Нужен числовой ID (например 123456789). Попробуй ещё раз.")
            return
        target = int(text)
        settings_wait.pop(uid, None)
        if kind == "adddev":
            if target in DEV_IDS:
                note = "Он уже исполнитель"
            else:
                DEV_IDS.append(target)
                extra_devs.append(target)
                save_state()
                note = f"✅ Исполнитель <code>{target}</code> добавлен"
            await send_admin_panel(bot, uid)
            await message.answer(note, parse_mode="HTML")
            await show_devs(bot, uid)
        else:
            if is_dev_id(target) or target == uid:
                note = "⛔ Исполнителей и админа банить нельзя"
            else:
                banned.add(target)
                save_state()
                note = f"🚫 <code>{target}</code> забанен"
            await send_admin_panel(bot, uid)
            await message.answer(note, parse_mode="HTML")
            await show_bans(bot, uid)


# --- кнопки под сообщениями настроек ---
async def ask_requisites(bot: Bot, uid: int):
    settings_wait.pop(uid, None)
    req_pending.pop(uid, None)
    await show_requisites(bot, uid)


@router.callback_query(F.data == "set_req_edit")
async def cb_req_edit(callback: CallbackQuery, bot: Bot):
    if not is_staff(callback.from_user):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.answer()
    await ask_requisites(bot, callback.from_user.id)


@router.callback_query(F.data == "set_req_ok")
async def cb_req_ok(callback: CallbackQuery, bot: Bot):
    if not is_staff(callback.from_user):
        await callback.answer("Нет доступа", show_alert=True)
        return
    uid = callback.from_user.id
    text = req_pending.pop(uid, None)
    if not text:
        await callback.answer("Это устарело — пришли реквизиты заново", show_alert=True)
        return
    settings_wait.pop(uid, None)
    dev_requisites[uid] = text
    # Сохраняем и сразу перечитываем файл: убеждаемся, что реквизиты правда на диске
    saved_ok = save_state(durable=True) and requisites_on_disk(uid) == text
    await callback.answer(
        "Сохранено ✅" if saved_ok else "⚠️ Сохранено только в памяти",
        show_alert=not saved_ok,
    )
    await safe_delete(callback.message)
    note = (
        "✅ Реквизиты сохранены"
        if saved_ok
        else "⚠️ <b>Реквизиты работают, но на диск не записались</b> — после перезапуска бота"
        " пропадут. Проверь, что у бота есть право писать в файл состояния и что диск не временный."
    )
    await send_settings_panel(bot, callback.from_user, note=note)
    await show_requisites(bot, uid)


@router.callback_query(F.data == "set_req_redo")
async def cb_req_redo(callback: CallbackQuery, bot: Bot):
    if not is_staff(callback.from_user):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.answer()
    await safe_delete(callback.message)
    await ask_requisites(bot, callback.from_user.id)


@router.callback_query(F.data == "set_req_del")
async def cb_req_del(callback: CallbackQuery, bot: Bot):
    if not is_staff(callback.from_user):
        await callback.answer("Нет доступа", show_alert=True)
        return
    dev_requisites.pop(callback.from_user.id, None)
    save_state()
    await callback.answer("Реквизиты удалены")
    try:
        await callback.message.delete()
    except Exception:
        pass
    await show_requisites(bot, callback.from_user.id)


async def admin_cb_guard(callback: CallbackQuery) -> bool:
    if not is_admin(callback.from_user):
        await callback.answer("Нет доступа", show_alert=True)
        return False
    return True


@router.callback_query(F.data == "adm_castgo")
async def cb_cast_go(callback: CallbackQuery, bot: Bot):
    if not await admin_cb_guard(callback):
        return
    text = broadcast_pending.pop(callback.from_user.id, None)
    if not text:
        await callback.answer("Рассылка устарела", show_alert=True)
        return
    await callback.answer("Запускаю…")
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    task = asyncio.create_task(run_broadcast(bot, callback.from_user.id, text))
    bg_tasks.add(task)
    task.add_done_callback(bg_tasks.discard)


@router.callback_query(F.data == "adm_castno")
async def cb_cast_no(callback: CallbackQuery):
    if not await admin_cb_guard(callback):
        return
    broadcast_pending.pop(callback.from_user.id, None)
    await callback.answer("Отменено")
    try:
        await callback.message.delete()
    except Exception:
        pass


@router.callback_query(F.data == "adm_devadd")
async def cb_dev_add(callback: CallbackQuery, bot: Bot):
    if not await admin_cb_guard(callback):
        return
    await callback.answer()
    settings_wait[callback.from_user.id] = {"kind": "adddev"}
    await bot.send_message(
        callback.from_user.id,
        "👥 Пришли <b>числовой ID</b> нового исполнителя.\n"
        "<i>Узнать ID можно у бота @userinfobot.</i>",
        reply_markup=cancel_input_kb(),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("adm_devrm_"))
async def cb_dev_rm(callback: CallbackQuery, bot: Bot):
    if not await admin_cb_guard(callback):
        return
    target = int(callback.data.split("_")[2])
    if target == OWNER_ID or target not in extra_devs:
        await callback.answer("Этого исполнителя убрать нельзя", show_alert=True)
        return
    busy = [o for o in orders.values() if o["status"] == "active" and o.get("dev_id") == target]
    if busy:
        await callback.answer(
            f"У него активных заказов: {len(busy)}. Сначала передай их.", show_alert=True
        )
        return
    extra_devs.remove(target)
    if target in DEV_IDS:
        DEV_IDS.remove(target)
    dev_names.pop(target, None)
    dev_requisites.pop(target, None)  # чужие реквизиты не храним
    save_state()
    await callback.answer("Исполнитель убран")
    try:
        await callback.message.delete()
    except Exception:
        pass
    await show_devs(bot, callback.from_user.id)


@router.callback_query(F.data == "adm_banadd")
async def cb_ban_add(callback: CallbackQuery, bot: Bot):
    if not await admin_cb_guard(callback):
        return
    await callback.answer()
    settings_wait[callback.from_user.id] = {"kind": "ban"}
    await bot.send_message(
        callback.from_user.id,
        "🚫 Пришли <b>числовой ID</b> пользователя, которого нужно забанить.\n"
        "<i>ID клиента есть в карточке заказа и в истории.</i>",
        reply_markup=cancel_input_kb(),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("adm_unban_"))
async def cb_unban(callback: CallbackQuery, bot: Bot):
    if not await admin_cb_guard(callback):
        return
    target = int(callback.data.split("_")[2])
    banned.discard(target)
    save_state()
    await callback.answer("Разбанен")
    try:
        await callback.message.delete()
    except Exception:
        pass
    await show_bans(bot, callback.from_user.id)



# ===================== КЛИЕНТ: МЕНЮ И ОФОРМЛЕНИЕ =====================


@router.message(Command("start"), F.chat.type == "private")
async def cmd_start(message: Message, bot: Bot):
    is_admin(message.from_user)  # привязывает админа при первом входе
    parts = (message.text or "").split(maxsplit=1)
    payload = parts[1].strip() if len(parts) > 1 else ""
    if payload in ("settings", "requisites") and is_staff(message.from_user):
        await send_settings_panel(bot, message.from_user)
        if payload == "requisites":
            await show_requisites(bot, message.from_user.id)
        return
    if payload.startswith("job_") and payload[4:].isdigit() and is_staff(message.from_user):
        no = int(payload[4:])
        if no in orders and WEBAPP_URL:
            await message.answer(
                f"🖤 <b>Заказ №{no}</b>",
                reply_markup=kb([[app_btn("📱 Открыть заказ", f"job_{no}", style="primary")]]),
                parse_mode="HTML",
            )
            return
    if drafts.pop(message.chat.id, None) is not None:
        await remove_reply_kb(bot, message.chat.id)
    await show_main_menu(bot, message.chat.id)


@router.callback_query(F.data == "menu_home")
async def cb_menu_home(callback: CallbackQuery, bot: Bot):
    await callback.answer()
    await show_main_menu(bot, callback.message.chat.id)
    await leave_screen(callback)


@router.callback_query(F.data == "menu_private")
async def cb_menu_private(callback: CallbackQuery):
    await callback.answer(PRIVATE_CHANNEL_TEXT, show_alert=True)


@router.callback_query(F.data == "menu_profile")
async def cb_menu_profile(callback: CallbackQuery, bot: Bot):
    await callback.answer()
    text = (
        "🛠 <b>Поддержка</b>\n"
        f"👉 {esc(SUPPORT_USERNAME)}"
    )
    await bot.send_message(
        callback.from_user.id, text, reply_markup=back_to_menu_kb(), parse_mode="HTML"
    )
    await leave_screen(callback)


@router.callback_query(F.data == "menu_orders")
async def cb_menu_orders(callback: CallbackQuery, bot: Bot):
    await callback.answer()
    if WEBAPP_URL:  # заказы живут в приложении
        await bot.send_message(
            callback.from_user.id,
            "📦 <b>Заказы — в приложении</b>",
            reply_markup=kb([[app_btn("📦 Открыть заказы", "orders", style="primary")]]),
            parse_mode="HTML",
        )
        await leave_screen(callback)
        return
    text, markup = orders_screen(callback.from_user.id)
    await bot.send_message(
        callback.from_user.id, text, reply_markup=markup, parse_mode="HTML"
    )
    await leave_screen(callback)


async def show_has_active_order(bot: Bot, user_id: int):
    order = orders[user_active[user_id]]
    await bot.send_message(
        user_id,
        f"🖤 <b>Заказ №{order['no']} уже в работе</b>\n"
        "<i>Новый — когда этот будет готов или отменён.</i>",
        reply_markup=kb([
            [app_btn("📦 Открыть заказ", "orders", style="primary")]
            if WEBAPP_URL
            else [btn("📦 Мои заказы", "menu_orders", style="primary")],
            [btn("🏠 Главное меню", "menu_home")],
        ]),
        parse_mode="HTML",
    )


async def send_orders_closed(bot: Bot, user_id: int):
    await bot.send_message(
        user_id,
        "⏸ <b>Приём заказов закрыт</b>\n"
        "<i>Открытие — в канале 👇</i>",
        reply_markup=kb([
            [btn("📢 Наш канал", url=CHANNEL_URL, style="primary")],
            [btn("🏠 Главное меню", "menu_home")],
        ]),
        parse_mode="HTML",
    )


# Выбор тарифа
@router.callback_query(F.data == "menu_order")
async def cb_menu_order(callback: CallbackQuery, bot: Bot):
    await callback.answer()
    user_id = callback.from_user.id

    if user_id in user_active:
        await show_has_active_order(bot, user_id)
        await leave_screen(callback)
        return

    if not accepting_orders() and not is_dev_id(user_id):
        await send_orders_closed(bot, user_id)
        await leave_screen(callback)
        return

    if WEBAPP_URL:
        await bot.send_message(
            user_id,
            "🎬 <b>Заказ — в приложении</b>\n<i>Исходники потом скинешь сюда.</i>",
            reply_markup=kb([
                [app_btn("🎬 Заказать эдит", "order", style="primary")],
                [btn("🏠 Главное меню", "menu_home")],
            ]),
            parse_mode="HTML",
        )
        await leave_screen(callback)
        return

    caption = (
        f"💰 <b>Выбери тариф</b> 👇"
    )
    try:
        await bot.send_photo(
            chat_id=user_id,
            photo=FSInputFile("prices_banner.jpg"),
            caption=caption,
            reply_markup=prices_kb(),
            parse_mode="HTML",
        )
    except Exception:
        await bot.send_message(
            chat_id=user_id,
            text=caption,
            reply_markup=prices_kb(),
            parse_mode="HTML",
        )
    await leave_screen(callback)


def tariff_kb(price: str):
    return kb([
        [btn("📥 Скинуть исходники", f"src_{price}", style="success")],
        [btn("🎥 Пример тарифа", f"how_{price}", style="primary")],
        [btn("⬅️ Назад", "menu_order")],
    ])


# Экран тарифа
@router.callback_query(F.data.startswith("price_"))
async def cb_select_price(callback: CallbackQuery, bot: Bot):
    price = callback.data.split("_")[1]
    if not valid_price(price):
        await callback.answer("Эта кнопка устарела. Нажми /start", show_alert=True)
        return
    await callback.answer()
    text = (
        f"🖤 <b>Эдит за {esc(price)} ₽</b>\n\n"
        "<blockquote>1 · исходники\n"
        "2 · превью\n"
        "3 · оплата и файл</blockquote>"
    )
    await bot.send_message(
        callback.from_user.id, text, reply_markup=tariff_kb(price), parse_mode="HTML"
    )
    await leave_screen(callback)


# Как правильно снимать — с видео-примером
@router.callback_query(F.data.startswith("how_"))
async def cb_how_to_shoot(callback: CallbackQuery, bot: Bot):
    price = callback.data.split("_")[1]
    if not valid_price(price):
        await callback.answer("Эта кнопка устарела. Нажми /start", show_alert=True)
        return
    await callback.answer()
    caption = (
        f"🎥 <b>Пример · {esc(price)} ₽</b>"
    )
    markup = kb([
        [btn("📥 Скинуть исходники", f"src_{price}", style="success")],
        [btn("⬅️ Назад", f"price_{price}")],
    ])
    video_path = VIDEO_FILES.get(price)
    try:
        await bot.send_video(
            chat_id=callback.from_user.id,
            video=FSInputFile(video_path),
            caption=caption,
            reply_markup=markup,
            parse_mode="HTML",
        )
    except Exception:
        await bot.send_message(
            callback.from_user.id,
            f"{caption}\n\n<i>Видео скоро появится</i>",
            reply_markup=markup,
            parse_mode="HTML",
        )
    await leave_screen(callback)


# Начало загрузки исходников
@router.callback_query(F.data.startswith("src_"))
async def cb_start_upload(callback: CallbackQuery, bot: Bot):
    user_id = callback.from_user.id
    price = callback.data.split("_")[1]
    if not valid_price(price):
        await callback.answer("Эта кнопка устарела. Нажми /start", show_alert=True)
        return
    await callback.answer()

    if user_id in user_active:
        await show_has_active_order(bot, user_id)
        await leave_screen(callback)
        return
    if not accepting_orders() and not is_dev_id(user_id):
        await send_orders_closed(bot, user_id)
        await leave_screen(callback)
        return

    draft = drafts.get(user_id)
    if draft:
        draft["price"] = price  # уже загруженное не теряем
    else:
        drafts[user_id] = {
            "price": price,
            "messages": [],
            "summary_id": None,
            "ts": time.time(),
        }

    text = (
        "📥 <b>Кидай исходники</b>\n"
        "Видео, фото, музыка, пожелания. Потом «Готово».\n\n"
        "<i>Видео лучше файлом</i>"
    )
    await bot.send_message(
        user_id, text, reply_markup=upload_reply_kb(), parse_mode="HTML"
    )
    await leave_screen(callback)


def app_lines(app) -> list:
    """Что клиент выбрал в мини-приложении — обычным текстом, по строке на пункт."""
    if not app:
        return []
    if app.get("edit_type") == "other":
        kind = f"Другой эдит: {app.get('topic') or '—'}"
    else:
        kind = "Эдит про технику"
    lines = [f"🎯 {kind}"]
    if app.get("format") or app.get("length"):  # старые заказы
        lines.append(f"📐 {app.get('format')} · {app.get('length')}")
    if app.get("wishes"):
        lines.append(f"📝 {app['wishes']}")
    if app.get("ref_link"):
        lines.append(f"🔗 {app['ref_link']}")
    if app.get("promo"):
        if app.get("discount"):
            lines.append(
                f"🎟 Промокод {app['promo']} (−{app['discount']}%) · к оплате {app['pay_amount']} ₽"
            )
        else:
            lines.append(f"🎟 Промокод {app['promo']}")
    return lines


async def start_app_draft(bot: Bot, user_id: int, price: str, app: dict):
    """Клиент оформил заявку в мини-приложении: ждём от него исходники в чате."""
    previous = drafts.get(user_id)
    brief = "\n".join(esc(line) for line in app_lines(app))
    # сначала пишем клиенту: если не получилось, заявку не заводим
    await bot.send_message(
        user_id,
        f"🖤 <b>Заявка</b> · {esc(price)} ₽\n\n"
        f"<blockquote>{brief}</blockquote>\n"
        "📥 <b>Кидай исходники сюда</b>\n"
        "Потом «Готово».\n\n"
        "<i>Видео лучше файлом</i>",
        reply_markup=upload_reply_kb(),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    settings_wait.pop(user_id, None)  # иначе файлы попали бы в ввод настроек
    drafts[user_id] = {
        "price": price,
        "messages": previous["messages"] if previous else [],
        "summary_id": previous["summary_id"] if previous else None,
        "ts": time.time(),
        "app": app,
    }


def analyze_draft(messages):
    media = texts = 0
    wishes = []
    for m in messages:
        if (
            m.photo
            or m.video
            or m.document
            or m.audio
            or m.voice
            or m.video_note
            or m.animation
        ):
            media += 1
        if m.text:
            texts += 1
            wishes.append(m.text)
        elif m.caption:
            wishes.append(m.caption)
    return media, texts, wishes


def format_wishes(wishes) -> str:
    if not wishes:
        return "▪️ <i>Без особых пожеланий</i>"
    out = []
    for w in wishes[:6]:
        w = " ".join(w.split())
        if len(w) > 200:
            w = w[:200] + "…"
        out.append(f"▪️ {esc(w)}")
    if len(wishes) > 6:
        out.append(f"… и ещё {len(wishes) - 6}")
    return "\n".join(out)


# Кнопка «Готово» (из клавиатуры под строкой ввода)
@router.message(F.chat.type == "private", F.text == BTN_DONE)
async def draft_done(message: Message, bot: Bot):
    user_id = message.from_user.id
    draft = drafts.get(user_id)

    if not draft:
        await remove_reply_kb(bot, user_id)
        await message.answer(
            "Нет активной заявки.",
            reply_markup=kb([[order_app_btn()]]),
        )
        return

    messages = draft["messages"]
    if not messages:
        await message.answer(
            f"Пока пусто. Скинь файлы и снова жми «{BTN_DONE}»."
        )
        return

    media_count, text_count, wishes = analyze_draft(messages)
    if REQUIRE_MEDIA and media_count == 0:
        await message.answer(
            "Нужно хотя бы одно видео или фото. Добавь и жми «Готово»."
        )
        return

    if draft.get("summary_id"):
        try:
            await bot.delete_message(user_id, draft["summary_id"])
        except Exception:
            pass

    text = (
        "🖤 <b>Проверь заявку</b>\n\n"
        f"🎞 Файлов: <b>{media_count}</b> · 💰 <b>{esc(str(draft['price']))} ₽</b>\n\n"
        + (
            "<blockquote>"
            + "\n".join(esc(line) for line in app_lines(draft["app"]))
            + "</blockquote>\n\n"
            if draft.get("app")
            else ""
        )
        + (
            ""
            if draft.get("app") and not wishes
            else f"📝 {format_wishes(wishes)}\n\n"
        )
        + "<i>Не хватает чего-то? Докинь и снова «Готово».</i>"
    )
    sent = await message.answer(
        text,
        reply_markup=kb([[btn("🚀 Отправить заказ", "draft_send", style="success")]]),
        parse_mode="HTML",
    )
    draft["summary_id"] = sent.message_id


# Кнопка «Отменить» (из клавиатуры под строкой ввода)
@router.message(F.chat.type == "private", F.text == BTN_CANCEL)
async def draft_cancel(message: Message, bot: Bot):
    await cancel_draft(bot, message.from_user.id)


async def cancel_draft(bot: Bot, user_id: int):
    """Отмена заявки (кнопкой в боте или в приложении)."""
    draft = drafts.pop(user_id, None)
    if draft and draft.get("summary_id"):
        try:
            await bot.delete_message(user_id, draft["summary_id"])
        except Exception:
            pass

    await remove_reply_kb(bot, user_id)
    await bot.send_message(
        user_id,
        "✖ <b>Заявка отменена</b>",
        reply_markup=kb([[order_app_btn()]]),
        parse_mode="HTML",
    )


# Пока идёт загрузка, всё, что шлёт клиент, копится в заявке
@router.message(
    F.chat.type == "private",
    lambda m: m.from_user is not None and m.from_user.id in drafts,
)
async def draft_collect(message: Message):
    draft = drafts[message.from_user.id]
    if is_blocked_file(message):
        await message.reply(
            "⛔ Такие файлы бот не принимает (безопасность). Пришли видео, фото"
            " или архив с материалами."
        )
        return
    if len(draft["messages"]) >= MAX_DRAFT_ITEMS:
        if not draft.get("limit_warned"):
            draft["limit_warned"] = True
            await message.reply(
                f"📎 Достигнут лимит ({MAX_DRAFT_ITEMS} сообщений). Нажми"
                f" «{BTN_DONE}» — остальное можно дослать после создания заказа."
            )
        return
    draft["ts"] = time.time()
    draft["messages"].append(message)


def cancels_today(user_id: int) -> int:
    since = now_ts() - 86400
    return sum(
        1 for o in orders.values()
        if o["user_id"] == user_id and o.get("cancelled_by") == "client" and o.get("updated", 0) > since
    )


def take_draft(user_id: int):
    """Проверяет заявку и забирает её на отправку. Возвращает (заявка, None) или
    (None, ошибка). Без await — двойное нажатие не создаст два заказа."""
    if user_id in user_active:
        return None, "У тебя уже есть активный заказ"
    if user_id in submitting:
        return None, "Заказ уже отправляется"
    if not accepting_orders() and not is_dev_id(user_id):
        return None, "Приём заказов временно закрыт"
    draft = drafts.get(user_id)
    if not draft:
        return None, "Заявка уже отправлена или устарела"
    if not draft["messages"]:
        return None, "Сначала скинь исходники в чат с ботом"
    if REQUIRE_MEDIA and analyze_draft(draft["messages"])[0] == 0:
        return None, "Добавь в чат хотя бы одно видео или фото"
    if not is_dev_id(user_id) and cancels_today(user_id) >= MAX_CANCELS_PER_DAY:
        return None, "Слишком много отменённых заказов за сутки — попробуй завтра"
    wait = ORDER_COOLDOWN - (time.monotonic() - last_order_ts.get(user_id, -1e9))
    if wait > 0:
        return None, f"Подожди {int(wait) + 1} сек. и нажми ещё раз"
    drafts.pop(user_id)
    last_order_ts[user_id] = time.monotonic()
    submitting.add(user_id)
    return draft, None


async def deliver_draft(bot: Bot, user, draft):
    """Создаёт заказ из забранной заявки и отправляет материалы команде.
    Возвращает заказ или None (тогда заявка возвращается клиенту)."""
    user_id = user.id
    try:
        await remove_reply_kb(bot, user_id)
        try:
            order = await create_order(bot, user, draft["price"], draft.get("app"))
        except Exception:
            logging.exception("Ошибка создания заказа для %s", user_id)
            last_order_ts.pop(user_id, None)
            drafts.setdefault(user_id, draft)
            try:
                await bot.send_message(
                    user_id,
                    "⚠️ Не получилось отправить заказ. Ничего не потеряно — нажми"
                    f" «{BTN_DONE}» ещё раз чуть позже.",
                    reply_markup=upload_reply_kb(),
                )
            except Exception:
                logging.exception("Не удалось написать клиенту %s", user_id)
            return None
    finally:
        submitting.discard(user_id)

    async with order_lock(order["no"]):  # пока материалы не ушли, заказ не трогают
        await send_batch(
            bot,
            WORK_GROUP_ID,
            draft["messages"],
            thread_id=order["thread_id"],
            captions_title="💬 Комментарий клиента:",
        )
        await send_panel(bot, order, note="📥 <b>Новый заказ</b>")
        await log_history(bot, order, "создан")
        await safe_push_client_status(bot, order)
    return order


# Подтверждение: создаём заказ и отправляем материалы
@router.callback_query(F.data == "draft_send")
async def cb_draft_send(callback: CallbackQuery, bot: Bot):
    draft, error = take_draft(callback.from_user.id)
    if error:
        await callback.answer(error, show_alert=True)
        return
    await callback.answer("Отправляю…")
    try:
        await callback.message.edit_text("⏳ Отправляю заказ команде…", reply_markup=None)
    except Exception:
        pass
    if await deliver_draft(bot, callback.from_user, draft):
        try:
            await callback.message.delete()
        except Exception:
            pass


# ===================== ЗАКАЗЫ: СОЗДАНИЕ И КАРТОЧКИ =====================


def next_step_text(order) -> str:
    """Что делать сейчас — подсказка под статусом в панели."""
    stage = order["stage"]
    if order["status"] != "active":
        return "🗑 Тему можно удалить"
    if order["dev_id"] is None:
        return "👉 Возьми заказ"
    if stage <= 2:
        return "👉 Сделай превью и нажми «🎬 Отправить превью»"
    if stage == 3:
        return "👉 Жди оплату. Деньги пришли — нажми «💰 Оплата получена»"
    if stage == 4:
        return "👉 Нажми «📦 Отправить файл клиенту»"
    return "💬 Чат с клиентом открыт. Всё готово — «✅ Завершить заказ»"


def build_topic_text(order) -> str:
    """Карточка заказа: только информация, кнопки — в нижнем сообщении-пульте."""
    stage = order["stage"]
    uid = order["user_id"]
    username = (
        f" @{esc(order['client_username'])}"
        if order.get("client_username")
        else " · <i>нет @юзернейма</i>"
    )
    lines = [
        f"<b>№{order['no']}</b> · {esc(str(order['price']))} ₽",
        f"👤 {mention(uid, order['client_name'])}{username} · <code>{uid}</code>",
        f"{progress_bar(stage)} {stage}/{TOTAL_STEPS} · {SHORT_STEPS[stage]}",
    ]
    if order["status"] == "done":
        lines.append("✅ Выдан")
    elif order["status"] == "cancelled":
        lines.append("✖ Отменён")
    elif order["dev_id"]:
        name = order.get("dev_name") or f"ID {order['dev_id']}"
        lines.append(f"👨‍💻 {mention(order['dev_id'], name)}")
    else:
        lines.append("🟢 Свободен")
    if order.get("app"):
        brief = "\n".join(esc(line) for line in app_lines(order["app"]))
        lines.append(f"<blockquote>{brief}</blockquote>")
    return "\n".join(lines)


def topic_kb(order):
    """Inline-кнопки. Нужны только там, где панели под строкой ввода ещё нет:
    свободный заказ («Взять»), завершённый («Удалить тему») и запасная панель /panel."""
    no, stage = order["no"], order["stage"]
    if order["status"] != "active":
        return kb([[btn("🗑 Удалить тему", f"d_close_{no}", style="danger")]])

    if order["dev_id"] is None:
        return kb([
            [btn("🙋 Взять заказ", f"d_take_{no}", style="success")],
            [btn("❌ Закрыть", f"d_close_{no}", style="danger")],
        ])

    rows = []
    if stage <= 2:
        rows.append([btn("🎬 Отправить превью", f"d_preview_{no}", style="primary")])
    elif stage == 3:
        rows.append([btn("💰 Оплата получена", f"d_paid_{no}", style="success")])
        rows.append([btn("🎬 Другое превью", f"d_preview_{no}")])
    elif stage == 4:
        rows.append([btn("📦 Отправить файл клиенту", f"d_final_{no}", style="success")])
    else:
        rows.append([btn("✅ Завершить заказ", f"d_done_{no}", style="success")])
        rows.append([btn("📦 Отправить ещё файл", f"d_final_{no}")])
    rows.append([
        btn("🔁 Передать", f"d_xfer_{no}"),
        btn("❌ Закрыть", f"d_close_{no}", style="danger"),
    ])
    return kb(rows)


async def refresh_topic_card(bot: Bot, order):
    """Обновляет карточку заказа в теме (или создаёт заново, если её нет)."""
    text = build_topic_text(order)
    markup = card_kb(order)  # остальные кнопки живут в нижнем сообщении-пульте
    msg_id = order.get("topic_msg_id")
    if msg_id:
        try:
            await bot.edit_message_text(
                chat_id=WORK_GROUP_ID,
                message_id=msg_id,
                text=text,
                reply_markup=markup,
                parse_mode="HTML",
            )
            return
        except Exception as e:
            if "not modified" in str(e).lower():
                return
            logging.warning("Не удалось отредактировать карточку: %s", e)
    sent = await tg_call(
        bot.send_message,
        chat_id=WORK_GROUP_ID,
        message_thread_id=order["thread_id"],
        text=text,
        reply_markup=markup,
        parse_mode="HTML",
    )
    order["topic_msg_id"] = sent.message_id
    save_state()


async def ensure_service_topic(bot: Bot, key: str, name: str, force: bool = False):
    """Возвращает id служебной темы; если её нет — создаёт."""
    if service_topics.get(key) and not force:
        return service_topics[key]
    topic = await tg_call(bot.create_forum_topic, chat_id=WORK_GROUP_ID, name=name)
    service_topics[key] = topic.message_thread_id
    save_state()
    return service_topics[key]


MAX_HISTORY_LINES = 10


def history_text(order) -> str:
    icon = {"active": "🟢", "done": "✅", "cancelled": "✖"}.get(order["status"], "🟢")
    username = (
        f" @{esc(order['client_username'])}"
        if order.get("client_username")
        else " · <i>нет @юзернейма</i>"
    )
    lines = [
        f"{icon} <b>№{order['no']}</b> · {esc(str(order['price']))} ₽ · "
        f"{progress_bar(order['stage'])} {order['stage']}/{TOTAL_STEPS}",
        f"👤 {mention(order['user_id'], order['client_name'])}{username} · "
        f"<code>{order['user_id']}</code>",
    ]
    if order.get("dev_id"):
        lines.append(f"👨‍💻 {esc(order.get('dev_name') or order['dev_id'])}")
    lines.append("")
    for ts, label in order.get("hist", [])[-MAX_HISTORY_LINES:]:
        lines.append(f"<code>{fmt_ts(ts)}</code> {label}")
    return "\n".join(lines)


async def log_history(bot: Bot, order, event: str):
    """Одно сообщение на заказ в теме «История заказов»: при новых событиях оно
    редактируется, а не плодит новые. Ошибки не мешают работе."""
    try:
        order.setdefault("hist", []).append([now_ts(), event])
        text = history_text(order)
        msg_id = order.get("hist_msg_id")
        if msg_id:
            try:
                await tg_call(
                    bot.edit_message_text,
                    chat_id=WORK_GROUP_ID,
                    message_id=msg_id,
                    text=text,
                    parse_mode="HTML",
                )
                save_state()
                return
            except Exception as e:
                if "not modified" in str(e).lower():
                    return
                # сообщение удалено или тема пропала — отправим заново
        for attempt in (1, 2):
            thread = await ensure_service_topic(
                bot, "history", HISTORY_TOPIC_NAME, force=attempt == 2
            )
            try:
                sent = await tg_call(
                    bot.send_message,
                    chat_id=WORK_GROUP_ID,
                    message_thread_id=thread,
                    text=text,
                    parse_mode="HTML",
                    disable_notification=True,
                )
                order["hist_msg_id"] = sent.message_id
                save_state()
                return
            except Exception as e:
                if attempt == 2 or "thread" not in str(e).lower():
                    raise
    except Exception:
        logging.exception("Не удалось записать историю заказа №%s", order.get("no"))


# ---------- панель исполнителя под строкой ввода ----------
# Когда заказ взят, в его теме у исполнителя выезжает панель кнопок — там же, где
# пишутся сообщения. Она личная (selective): видит только тот, за кем закреплён заказ.
# Нажатие кнопки приходит в тему обычным сообщением — бот его обрабатывает и удаляет.


def panel_rows(order, upload=None):
    """Кнопки панели: [[(текст, стиль), ...], ...]. upload — идёт загрузка файлов."""
    if upload:
        return [[(P_SEND, "success")], [(P_CANCEL, "danger")]]
    stage = order["stage"]
    if stage <= 2:
        rows = [[(P_PREVIEW, "primary")]]
    elif stage == 3:
        rows = [[(P_PAID, "success")], [(P_REQCHK, None), (P_PREVIEW2, None)]]
    elif stage == 4:
        rows = [[(P_FINAL, "success")]]
    else:
        rows = [[(P_DONE, "success")], [(P_FINAL2, None)]]
    rows.append([(P_APP, "primary")] if WEBAPP_URL else [])
    rows.append([(P_XFER, None), (P_INFO, None)])
    rows.append([(P_CLOSE, "danger")])
    rows = [r for r in rows if r]
    return rows


def panel_kb(order, upload=None):
    rows = [[kbtn(t, st) for t, st in row] for row in panel_rows(order, upload)]
    if upload:
        hint = "Пришли файлы и нажми «✅ Отправить клиенту»"
    else:
        hint = f"№{order['no']} · текст отсюда уйдёт клиенту"
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        selective=True,
        input_field_placeholder=hint[:64],
    )


def available_labels(order):
    """Какие кнопки сейчас должны быть на панели (с учётом идущей загрузки)."""
    session = dev_sessions.get(order["thread_id"])
    upload = session["kind"] if session else None
    return {t for row in panel_rows(order, upload) for t, _ in row}


def panel_lock(no):
    lock = panel_locks.get(no)
    if lock is None:
        lock = panel_locks[no] = asyncio.Lock()
    return lock


async def send_panel(bot: Bot, order, note: str = "", upload=None, count: int = 0):
    """Показывает панель заказа внизу темы и возвращает id сообщения.

    • взят — исполнителю открывается панель под строкой ввода;
    • свободен / завершён — обычные кнопки «Взять» / «Удалить тему»;
    • если панель была у другого (передача, очередь, выдача) — она у него закрывается.
    Новое сообщение отправляется ДО удаления старого: клавиатура не пропадает."""
    async with panel_lock(order["no"]):
        return await _send_panel(bot, order, note, upload, count)


async def _send_panel(bot: Bot, order, note: str, upload, count: int):
    thread_id = order["thread_id"]
    active = order["status"] == "active"
    dev_id = order.get("dev_id") if active else None
    if not dev_id:
        upload = None
    holder = order.get("kb_dev")

    # 1) Панель осталась у прежнего исполнителя — убираем (событие пишем туда же)
    note_used = False
    if holder and holder != dev_id:
        text = note or "🔓 Панель закрыта"
        if f"user?id={holder}" not in text:
            text += f" · {mention(holder, await get_dev_name(bot, holder))}"
        try:
            await tg_call(
                bot.send_message,
                chat_id=WORK_GROUP_ID,
                message_thread_id=thread_id,
                text=text[:4096],
                reply_markup=ReplyKeyboardRemove(selective=True),
                parse_mode="HTML",
            )
            note_used = bool(note)
        except Exception:
            logging.exception("Не удалось убрать панель (заказ №%s)", order["no"])

    # 2) Основное сообщение с панелью
    stage = order["stage"]
    lines = []
    if note and not note_used:
        lines.append(note)
    if upload:
        lines.append(session_text(upload, count))
        markup = panel_kb(order, upload)
    else:
        lines.append(f"{progress_bar(stage)} {stage}/{TOTAL_STEPS} · {SHORT_STEPS[stage]}")
        lines.append(next_step_text(order))
        markup = panel_kb(order) if dev_id else topic_kb(order)
    if dev_id and not any(f"user?id={dev_id}" in line for line in lines):
        lines.append(f"👨‍💻 {mention(dev_id, order.get('dev_name') or f'ID {dev_id}')}")

    try:
        sent = await tg_call(
            bot.send_message,
            chat_id=WORK_GROUP_ID,
            message_thread_id=thread_id,
            text="\n".join(lines)[:4096],
            reply_markup=markup,
            parse_mode="HTML",
        )
    except Exception:
        logging.exception("Не удалось отправить панель (заказ №%s)", order["no"])
        return None

    old = order.get("panel_msg_id")
    order["panel_msg_id"] = sent.message_id
    order["panel_v"] = 2
    order["kb_dev"] = dev_id  # у кого сейчас открыта панель (None — ни у кого)
    save_state()
    if old:
        try:
            await bot.delete_message(WORK_GROUP_ID, old)
        except Exception:
            pass
    return sent.message_id


async def refresh_panel(bot: Bot, order, note: str = ""):
    """Переотправляет панель с учётом идущей загрузки (если клавиатура пропала/устарела)."""
    session = dev_sessions.get(order["thread_id"])
    upload = None
    if session and session["dev_id"] == order.get("dev_id"):
        upload = session["kind"]
    mid = await send_panel(
        bot, order, note=note, upload=upload,
        count=len(session["messages"]) if upload else 0,
    )
    if upload and mid:
        session["prompt_id"] = mid


async def create_order(bot: Bot, user, price, app=None) -> dict:
    """Создаёт заказ: тема в группе + карточка с кнопкой «Взять заказ»."""
    async with get_create_lock():
        no = counters["order"] + 1
        topic_name = f"[{price}₽] Заказ №{no} | {user.full_name}"
        forum_topic = await tg_call(
            bot.create_forum_topic, chat_id=WORK_GROUP_ID, name=topic_name[:120]
        )
        thread_id = forum_topic.message_thread_id

        order = {
            "no": no,
            "user_id": user.id,
            "client_name": user.full_name or "Без имени",
            "client_username": user.username,
            "thread_id": thread_id,
            "price": price,
            "stage": 1,
            "dev_id": None,
            "dev_name": None,
            "status": "active",
            "created": now_ts(),
            "updated": now_ts(),
            "topic_msg_id": None,
            "status_msg_id": None,
        }
        promo = None
        if app:
            app = dict(app)
            promo, _ = promo_check(app.pop("promo", ""), user.id)
            if promo:
                order["promo"], order["discount"] = promo["code"], promo["percent"]
                order["pay_amount"] = discounted(price, promo["percent"])
                app.update(promo=promo["code"], discount=promo["percent"], pay_amount=order["pay_amount"])
            order["app"] = app
        try:
            await refresh_topic_card(bot, order)
        except Exception:
            # Не оставляем пустую тему без кнопки
            try:
                await bot.delete_forum_topic(
                    chat_id=WORK_GROUP_ID, message_thread_id=thread_id
                )
            except Exception:
                pass
            raise

        counters["order"] = no
        orders[no] = order
        if promo:
            used = promos[promo["code"]]
            used["used"] = used.get("used", 0) + 1
            used.setdefault("users", []).append(user.id)
        user_active[user.id] = no
        thread_order[thread_id] = no
        save_state()
        return order


async def push_client_status(bot: Bot, order, media=None):
    """Показывает клиенту статус заказа: новое сообщение появляется, старое
    удаляется. media — список сообщений разработчика (превью / готовый заказ),
    они прикрепляются к статусу."""
    user_id = order["user_id"]
    old_id = order.get("status_msg_id")
    text = build_client_text(order)
    markup = client_status_kb(order)
    new_id = None

    if media:
        if len(media) == 1:
            # Один файл — статус идёт подписью прямо к нему
            res = await tg_call(
                media[0].copy_to,
                chat_id=user_id,
                caption=text,
                parse_mode="HTML",
                reply_markup=markup,
            )
            new_id = res.message_id
        else:
            await send_batch(bot, user_id, media)

    if new_id is None:
        sent = await tg_call(
            bot.send_message,
            chat_id=user_id,
            text=text,
            reply_markup=markup,
            parse_mode="HTML",
        )
        new_id = sent.message_id

    order["status_msg_id"] = new_id
    save_state()

    # Сообщение с реквизитами нужно только на шаге 3
    if order["stage"] != 3 and order.get("pay_msg_id"):
        try:
            await bot.delete_message(chat_id=user_id, message_id=order["pay_msg_id"])
        except Exception:
            pass
        order["pay_msg_id"] = None
        save_state()

    if old_id:
        try:
            await bot.delete_message(chat_id=user_id, message_id=old_id)
        except Exception:
            pass


async def safe_push_client_status(bot: Bot, order, media=None) -> bool:
    try:
        await push_client_status(bot, order, media)
        return True
    except Exception:
        logging.exception("Не удалось обновить статус клиента (заказ №%s)", order["no"])
        try:
            await bot.send_message(
                chat_id=WORK_GROUP_ID,
                message_thread_id=order["thread_id"],
                text=(
                    "⚠️ Не получилось написать клиенту (возможно, он заблокировал"
                    " бота)."
                ),
            )
        except Exception:
            pass
        return False


def touch_order(order):
    """Сообщения после выдачи файла продлевают заказ (иначе он закроется сам)."""
    if order["stage"] == 5 and order["status"] == "active":
        order["updated"] = now_ts()
        save_state()


def mark_message(order, who: str):
    """Кто писал по заказу последним — в приложении видно, что клиент ждёт ответа."""
    if order.get("last_from") != who:
        order["last_from"] = who
        save_state()


def finish_order(order, status: str):
    """Закрывает заказ (done / cancelled): убирает его из активных."""
    order["status"] = status
    order["updated"] = now_ts()
    user_active.pop(order["user_id"], None)
    thread_order.pop(order["thread_id"], None)
    dev_sessions.pop(order["thread_id"], None)
    batcher.drop(order["user_id"])
    session_batcher.drop(order["thread_id"])
    save_state()


# ===================== КЛИЕНТ: СООБЩЕНИЯ ПО АКТИВНОМУ ЗАКАЗУ =====================


async def flush_client_followup(bot: Bot, user_id: int, messages: list):
    """Файлы, которые клиент досылает уже после создания заказа, уходят альбомами."""
    order = orders.get(user_active.get(user_id))
    if not order:
        return
    await send_batch(
        bot,
        WORK_GROUP_ID,
        messages,
        thread_id=order["thread_id"],
        captions_title="💬 Комментарий клиента:",
    )
    touch_order(order)
    mark_message(order, "client")
    sent = await bot.send_message(user_id, "✅ Файлы переданы команде.")

    async def _later():
        await asyncio.sleep(6)
        await safe_delete_msg(bot, user_id, sent.message_id)

    run_bg(_later())


batcher = Batcher(flush_client_followup)


# Все остальные сообщения клиента в личке
@router.message(F.chat.type == "private")
async def client_message(message: Message, bot: Bot):
    user_id = message.from_user.id
    order = orders.get(user_active.get(user_id))

    if message.text and message.text.startswith("/"):
        return  # команды в чат с исполнителем не пересылаем

    # Клиент мог сменить имя или поставить юзернейм уже после создания заказа
    if order is not None:
        u = message.from_user
        if order.get("client_username") != u.username or order.get("client_name") != u.full_name:
            order["client_username"] = u.username
            order["client_name"] = u.full_name
            save_state()
            try:
                await refresh_topic_card(bot, order)
            except Exception:
                logging.exception("Не удалось обновить карточку заказа №%s", order["no"])

    if order is None:
        now = time.monotonic()
        if now - last_hint.get(user_id, 0) > 30:
            last_hint[user_id] = now
            await message.answer(
                "Активного заказа нет.",
                reply_markup=kb([[order_app_btn()]]),
            )
        return

    if is_blocked_file(message):
        await message.reply("⛔ Такие файлы бот не принимает (безопасность).")
        return

    # Обычный текст пересылаем сразу, файлы собираем в альбомы
    if not is_file_message(message) and not batcher.busy(user_id):
        try:
            if message.text:
                await send_client_text(bot, WORK_GROUP_ID, order["thread_id"], message)
            else:
                await tg_call(
                    message.copy_to,
                    chat_id=WORK_GROUP_ID,
                    message_thread_id=order["thread_id"],
                )
            touch_order(order)
            mark_message(order, "client")
        except Exception:
            logging.exception("Не удалось переслать сообщение клиента %s", user_id)
        return

    if len(batcher.buffers.get(user_id, [])) >= MAX_FOLLOWUP_ITEMS:
        return
    batcher.add(user_id, message, FOLLOWUP_DELAY, bot)


# ===================== КЛИЕНТ: ОТМЕНА И ОПЛАТА =====================


def get_client_order(callback: CallbackQuery, no: int):
    order = orders.get(no)
    if (
        not order
        or order["user_id"] != callback.from_user.id
        or order["status"] != "active"
    ):
        return None
    return order


@router.callback_query(F.data.startswith("c_cancel_"))
async def c_cancel_ask(callback: CallbackQuery):
    order = get_client_order(callback, int(callback.data.split("_")[2]))
    if not order:
        await callback.answer("Этот заказ уже закрыт", show_alert=True)
        return
    error = client_cancel_error(order)
    if error:
        await callback.answer(error, show_alert=True)
        return
    try:
        await callback.message.edit_reply_markup(
            reply_markup=kb([[
                btn("✅ Да, отменить", f"c_cancelyes_{order['no']}", style="danger"),
                btn("↩️ Нет", f"c_cancelno_{order['no']}"),
            ]])
        )
    except Exception:
        pass
    await callback.answer("Точно отменить заказ?")


@router.callback_query(F.data.startswith("c_cancelno_"))
async def c_cancel_no(callback: CallbackQuery):
    order = get_client_order(callback, int(callback.data.split("_")[2]))
    if order:
        if is_status_message(callback.from_user.id, callback.message.message_id):
            markup = client_status_kb(order)
        else:
            _, markup = orders_screen(callback.from_user.id)
        try:
            await callback.message.edit_reply_markup(reply_markup=markup)
        except Exception:
            pass
    await callback.answer("Действие отменено.")


@router.callback_query(F.data.startswith("c_cancelyes_"))
async def c_cancel_yes(callback: CallbackQuery, bot: Bot):
    order = get_client_order(callback, int(callback.data.split("_")[2]))
    if not order:
        await callback.answer("Этот заказ уже закрыт", show_alert=True)
        return
    error = await act_client_cancel(
        bot, order, callback.message.message_id,
        on_ok=lambda: callback.answer("Заказ отменён"),
    )
    if error:
        await callback.answer(error, show_alert=True)


def client_cancel_error(order):
    if order["status"] != "active":
        return "Этот заказ уже закрыт"
    if order["stage"] >= 4:
        return "После оплаты заказ отменить нельзя — напиши исполнителю в этом чате."
    if order.get("paid_claim"):
        return (
            "Ты уже отметил(а) оплату. Напиши исполнителю в этом чате — он проверит"
            " перевод и поможет с отменой."
        )
    return None


@locked
async def act_client_cancel(bot: Bot, order, screen_msg_id=None, on_ok=None):
    error = client_cancel_error(order)
    if error:
        return error
    order["cancelled_by"] = "client"
    finish_order(order, "cancelled")
    await run_hook(on_ok)
    await after_client_cancel(bot, order, screen_msg_id)
    return None


async def after_client_cancel(bot: Bot, order, screen_msg_id=None):
    """Всё, что происходит после отмены клиентом (кнопкой в боте или в приложении)."""
    user_id = order["user_id"]
    await log_history(bot, order, "отменён клиентом")

    for msg_id in {order.get("status_msg_id"), order.get("pay_msg_id"), screen_msg_id}:
        if msg_id:
            await safe_delete_msg(bot, user_id, msg_id)
    try:
        await bot.send_message(
            user_id,
            f"✖ <b>Заказ №{order['no']} отменён</b>\nЖдём тебя снова 🖤",
            reply_markup=kb([[order_app_btn()]]),
            parse_mode="HTML",
        )
    except Exception:
        logging.exception("Не удалось сообщить клиенту об отмене (заказ №%s)", order["no"])
    try:
        await bot.delete_forum_topic(
            chat_id=WORK_GROUP_ID, message_thread_id=order["thread_id"]
        )
    except Exception:
        pass


def ping_allowed(kind: str, no: int, seconds: int = 60) -> bool:
    """Защита от спама кнопками клиента."""
    now = time.monotonic()
    if now - last_paid_ping.get((kind, no), 0) < seconds:
        return False
    last_paid_ping[(kind, no)] = now
    return True


def who_text(order) -> str:
    if order["dev_id"]:
        return mention(order["dev_id"], order.get("dev_name") or "исполнитель")
    return "Команда"


@router.callback_query(F.data.startswith("c_req_"))
async def c_request_requisites(callback: CallbackQuery, bot: Bot):
    """Клиент просит реквизиты (если они ещё не пришли)."""
    order = get_client_order(callback, int(callback.data.split("_")[2]))
    if not order or order["stage"] != 3:
        await callback.answer("Сейчас оплата не требуется", show_alert=True)
        return
    text, alert = await act_client_requisites(bot, order)
    await callback.answer(text, show_alert=alert)


@locked
async def act_client_requisites(bot: Bot, order):
    """Клиент просит реквизиты. Возвращает (что ему ответить, показать ли окном)."""
    if order["status"] != "active" or order["stage"] != 3:
        return "Сейчас оплата не требуется", True
    if order.get("pay_msg_id"):
        return "Реквизиты уже в приложении 💳", True
    if not ping_allowed("req", order["no"]):
        return "Исполнитель уже получил запрос — реквизиты скоро придут.", False
    saved = dev_requisites.get(order["dev_id"]) if order["dev_id"] else None
    if saved and not requisites_problem(order["dev_id"]):
        if await send_requisites(bot, order, saved):
            await refresh_topic_card(bot, order)
            await send_panel(bot, order, note="💳 Клиент запросил реквизиты — отправлены")
            return "Реквизиты в приложении 💳", False
    await send_panel(
        bot,
        order,
        note=f"💳 {who_text(order)}, клиент просит реквизиты",
    )
    if order["dev_id"]:
        await temp_notice(
            bot,
            order["thread_id"],
            requisites_problem(order["dev_id"]) or MSG_NO_REQUISITES,
            markup=requisites_link_kb(),
            ttl=60,
        )
    return "✅ Попросил исполнителя прислать реквизиты — они придут сюда.", True


@router.callback_query(F.data.startswith("c_paid_"))
async def c_paid(callback: CallbackQuery, bot: Bot):
    order = get_client_order(callback, int(callback.data.split("_")[2]))
    if not order or order["stage"] != 3:
        await callback.answer("Сейчас оплата не требуется", show_alert=True)
        return
    ok, text = await act_client_paid(bot, order)
    await callback.answer(text, show_alert=True)


@locked
async def act_client_paid(bot: Bot, order):
    """Клиент нажал «Я оплатил(а)». Деньги подтверждает только исполнитель."""
    if order["status"] != "active" or order["stage"] != 3 or not order.get("pay_msg_id"):
        return False, "Сейчас оплата не требуется"
    if not ping_allowed("paid", order["no"]):
        return True, "Исполнитель уже получил сообщение — он проверит оплату."
    await notify_client_paid(bot, order)
    return True, "✅ Передал исполнителю — он проверит оплату и вернётся к тебе."


async def notify_client_paid(bot: Bot, order):
    order["paid_claim"] = now_ts()
    save_state()
    await send_panel(
        bot,
        order,
        note=f"💳 <b>Клиент оплатил(а)</b> · {who_text(order)}, проверь поступление",
    )
    # Кнопка на сообщении с реквизитами превращается в «ждём проверку»
    pay_id = order.get("pay_msg_id")
    if pay_id:
        try:
            await bot.edit_message_reply_markup(
                chat_id=order["user_id"],
                message_id=pay_id,
                reply_markup=kb([[btn("⏳ Исполнитель проверяет оплату", f"c_wait_{order['no']}")]]),
            )
        except Exception:
            pass


@router.callback_query(F.data.startswith("c_done_"))
async def c_done(callback: CallbackQuery):
    order = get_client_order(callback, int(callback.data.split("_")[2]))
    if not order or order["stage"] != 5:
        await callback.answer("Заказ уже закрыт", show_alert=True)
        return
    await callback.answer()
    try:
        await callback.message.edit_reply_markup(
            reply_markup=kb([[
                btn("✅ Да, завершить", f"c_doneyes_{order['no']}", style="success"),
                btn("↩️ Нет", f"c_doneno_{order['no']}"),
            ]])
        )
    except Exception:
        pass


@router.callback_query(F.data.startswith("c_doneno_"))
async def c_done_no(callback: CallbackQuery):
    order = get_client_order(callback, int(callback.data.split("_")[2]))
    await callback.answer()
    if not order:
        return
    try:
        if callback.message.message_id == order.get("status_msg_id"):
            await callback.message.edit_reply_markup(reply_markup=client_status_kb(order))
        else:
            text, markup = orders_screen(callback.from_user.id)
            await callback.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    except Exception:
        pass


@router.callback_query(F.data.startswith("c_doneyes_"))
async def c_done_yes(callback: CallbackQuery, bot: Bot):
    order = get_client_order(callback, int(callback.data.split("_")[2]))
    if not order or order["stage"] != 5:
        await callback.answer("Заказ уже закрыт", show_alert=True)
        return
    async def confirmed():
        await callback.answer("Заказ завершён ✅")
        if callback.message.message_id != order.get("status_msg_id"):
            await safe_delete(callback.message)  # окно «Мои заказы» не нужно

    error = await act_client_done(bot, order, on_ok=confirmed)
    if error:
        await callback.answer(error, show_alert=True)


@locked
async def act_client_done(bot: Bot, order, on_ok=None):
    if order["status"] != "active" or order["stage"] != 5:
        return "Заказ уже закрыт" if order["status"] != "active" else "Заказ ещё не готов"
    await run_hook(on_ok)
    await complete_order(bot, order, "клиентом")
    return None


@locked
async def act_auto_done(bot: Bot, order):
    expired = now_ts() - order.get("updated", 0) > DELIVERED_AUTO_DONE
    if order["status"] == "active" and order["stage"] == 5 and expired:
        await complete_order(bot, order, "автоматически, 3 дня без сообщений")


# ===================== РАЗРАБОТЧИКИ: КНОПКИ ЗАКАЗА =====================


async def dev_guard(callback: CallbackQuery, no: int):
    """Проверяет, что кнопку нажал разработчик и заказ существует."""
    dev_id = callback.from_user.id
    if not is_dev_id(dev_id):
        await callback.answer(
            f"⛔ Твоего ID ({dev_id}) нет в списке исполнителей",
            show_alert=True,
        )
        return None
    dev_names[dev_id] = callback.from_user.full_name
    order = orders.get(no)
    if not order:
        await callback.answer("Заказ не найден", show_alert=True)
        return None
    return order


async def dev_guard_assignee(callback: CallbackQuery, no: int):
    """То же + нажавший должен быть исполнителем заказа."""
    order = await dev_guard(callback, no)
    if not order:
        return None
    if order["status"] != "active":
        await callback.answer("Заказ уже завершён", show_alert=True)
        return None
    if order["dev_id"] is None:
        await callback.answer("Сначала возьми заказ в работу", show_alert=True)
        return None
    if order["dev_id"] != callback.from_user.id:
        await callback.answer("⚠️ Заказ закреплён за другим исполнителем", show_alert=True)
        return None
    return order


@router.callback_query(F.data.startswith("d_take_"))
async def d_take(callback: CallbackQuery, bot: Bot):
    order = await dev_guard(callback, int(callback.data.split("_")[2]))
    if not order:
        return
    error = await act_take(
        bot, order, callback.from_user, on_ok=lambda: callback.answer("Заказ взят ✅")
    )
    if error:
        await callback.answer(error, show_alert=True)


@locked
async def act_take(bot: Bot, order, dev, on_ok=None):
    if not is_dev_id(dev.id):
        return f"⛔ Твоего ID ({dev.id}) нет в списке исполнителей"
    dev_names[dev.id] = dev.full_name
    error, advance = claim_order(order, dev)
    if error:
        return error
    await run_hook(on_ok)
    await after_take(bot, order, dev, advance)
    return None


def claim_order(order, dev):
    """Закрепляет свободный заказ за исполнителем (без await — двое не возьмут один
    заказ). Возвращает (ошибка или None, перешёл ли заказ на следующий шаг)."""
    if order["status"] != "active":
        return "Заказ уже завершён", False
    if order["dev_id"] is not None:
        return "⚠️ Заказ уже занят другим исполнителем", False
    order["dev_id"] = dev.id
    order["dev_name"] = dev.full_name
    advance = order["stage"] == 1
    if advance:
        order["stage"] = 2
    order["updated"] = now_ts()
    save_state()
    return None, advance


async def after_take(bot: Bot, order, dev, advance: bool):
    await refresh_topic_card(bot, order)
    take_note = f"🙋 Взял: {mention(dev.id, dev.full_name)}"
    extra = await reissue_requisites(bot, order, dev.id)  # заказ вернули в очередь на шаге оплаты
    if extra:
        take_note += f"\n{extra}"
    await send_panel(bot, order, note=take_note)
    problem = requisites_problem(dev.id)
    if problem:  # сразу подсказываем, пока клиент ещё ждёт превью
        await temp_notice(
            bot, order["thread_id"], problem, markup=requisites_link_kb(), ttl=60
        )
    await log_history(bot, order, f"взят · {esc(dev.full_name)}")
    if advance:
        await safe_push_client_status(bot, order)


# --- загрузка превью / готового заказа ---


def session_text(kind: str, count: int, dev_id=None) -> str:
    if kind == "preview":
        return (
            "🎬 Пришли видео превью — можно несколько\n"
            f"📎 Файлов: <b>{count}</b> · потом «✅ Отправить клиенту»\n"
            "<i>Пока идёт загрузка, сообщения клиенту не уходят.</i>"
        )
    return (
        "📦 Пришли готовый файл (лучше документом)\n"
        f"📎 Файлов: <b>{count}</b> · потом «✅ Отправить клиенту»\n"
        "<i>Пока идёт загрузка, сообщения клиенту не уходят.</i>"
    )


async def start_dev_session(bot: Bot, order, kind: str, dev_id: int) -> bool:
    """Открывает загрузку: панель внизу меняется на «Отправить клиенту / Отменить»."""
    thread_id = order["thread_id"]
    dev_sessions.pop(thread_id, None)
    session_batcher.drop(thread_id)
    session = {
        "kind": kind,
        "dev_id": dev_id,
        "order_no": order["no"],
        "messages": [],
        "prompt_id": None,
    }
    dev_sessions[thread_id] = session  # до отправки панели — файлы не потеряются
    mid = await send_panel(bot, order, upload=kind)
    if mid is None:
        dev_sessions.pop(thread_id, None)
        return False
    session["prompt_id"] = mid
    return True


async def flush_session_count(bot: Bot, thread_id: int, messages: list):
    """Обновляет счётчик принятых файлов в сообщении с панелью загрузки."""
    session = dev_sessions.get(thread_id)
    if not session or not session.get("prompt_id"):
        return
    text = session_text(session["kind"], len(session["messages"]))
    order = orders.get(session["order_no"])
    if order and order.get("dev_id"):
        who = mention(order["dev_id"], order.get("dev_name") or f"ID {order['dev_id']}")
        text += f"\n👨‍💻 {who}"
    try:
        await bot.edit_message_text(
            chat_id=WORK_GROUP_ID,
            message_id=session["prompt_id"],
            text=text,
            parse_mode="HTML",
        )
    except Exception as e:
        if "not modified" in str(e).lower():
            return
        logging.warning("Не удалось обновить счётчик файлов: %s", e)
        # Запасной путь: панель загрузки отправляется заново — уже с верным числом
        if order and order["status"] == "active":
            try:
                await refresh_panel(bot, order)
            except Exception:
                logging.exception("Не удалось переотправить панель загрузки")


session_batcher = Batcher(flush_session_count)


async def send_requisites(bot: Bot, order, text: str) -> bool:
    """Реквизиты клиенту больше не шлются в чат: они открываются в приложении
    (превью + кнопка «Оплатить»). Здесь только сохраняем, что клиент их «получил»."""
    user_id = order["user_id"]
    old = order.get("pay_msg_id")
    order["pay_msg_id"] = PAY_READY
    order["pay_text"] = text  # что именно увидит клиент — для кнопки «Проверить реквизиты»
    save_state()
    if old and old != PAY_READY:  # старое сообщение с реквизитами из прошлой версии
        try:
            await bot.delete_message(user_id, old)
        except Exception:
            pass
    status_id = order.get("status_msg_id")
    if status_id:
        try:
            await bot.edit_message_reply_markup(
                chat_id=user_id, message_id=status_id, reply_markup=client_status_kb(order)
            )
        except Exception:
            pass
    return True


async def revoke_requisites(bot: Bot, order) -> bool:
    """Убирает у клиента сообщение с реквизитами (вместо него появится «Как оплатить?»)."""
    old_pay = order.get("pay_msg_id")
    if not old_pay:
        return False
    order["pay_msg_id"] = None
    save_state()
    try:
        await bot.delete_message(order["user_id"], old_pay)
    except Exception:
        pass
    status_id = order.get("status_msg_id")
    if status_id:
        try:
            await bot.edit_message_reply_markup(
                chat_id=order["user_id"], message_id=status_id, reply_markup=client_status_kb(order)
            )
        except Exception:
            pass
    return True


async def reissue_requisites(bot: Bot, order, dev_id: int, old_name=None) -> str:
    """Заказ на шаге оплаты сменил исполнителя. Клиент не должен платить на карту
    прежнего, а новый — подтверждать чужие деньги: старые реквизиты убираем и
    отправляем реквизиты нового. Возвращает заметку для темы ('' — ничего не делали)."""
    if order["stage"] != 3:
        return ""
    had_old = await revoke_requisites(bot, order)
    warn = ""
    if had_old:
        who = esc(old_name) if old_name else "прежнего исполнителя"
        warn = f"\n⚠️ Если клиент уже платил по старым реквизитам — сверь поступление у {who}."
    saved = dev_requisites.get(dev_id)
    if saved and not requisites_problem(dev_id):
        if await send_requisites(bot, order, saved):
            return "💳 Клиенту отправлены реквизиты нового исполнителя." + warn
    return (
        "⚠️ У клиента нет реквизитов, а у исполнителя нет рабочих — добавь их в ⚙️ Настройки,"
        " и клиент сможет оплатить." + warn
    )


# Действия исполнителя. Их вызывают и кнопки панели под строкой ввода, и inline-кнопки
# (свободные заказы, запасная панель /panel). Каждое действие возвращает None, если всё
# прошло, или текст ошибки.


def assignee_error(order, dev_id):
    if not is_dev_id(dev_id):
        return f"⛔ Твоего ID ({dev_id}) нет в списке исполнителей"
    if order["status"] != "active":
        return "Заказ уже завершён"
    if order["dev_id"] is None:
        return "Сначала возьми заказ в работу"
    if order["dev_id"] != dev_id:
        return MSG_OTHER_DEV
    return None


async def tell_dev(bot: Bot, order, err: str):
    """Ошибка исполнителю: короткая подсказка в теме, которая сама пропадёт."""
    is_req = err.startswith("💳")
    await temp_notice(
        bot,
        order["thread_id"],
        err,
        markup=requisites_link_kb() if is_req else None,
        ttl=30 if is_req else 10,
    )


@locked
async def act_start_upload(bot: Bot, order, dev_id: int, kind: str):
    err = assignee_error(order, dev_id)
    if err:
        return err
    if kind == "preview":
        if order["stage"] not in (2, 3):
            return "Превью сейчас отправить нельзя"
        problem = requisites_problem(dev_id)
        if problem:  # реквизиты едут клиенту вместе с превью — без них не начинаем
            return problem
    elif order["stage"] not in (4, 5):
        return "Готовый заказ можно отправить только после оплаты"
    if not await start_dev_session(bot, order, kind, dev_id):
        return "⚠️ Не получилось открыть загрузку — попробуй ещё раз"
    return None


@locked
async def act_cancel_upload(bot: Bot, order, dev_id: int):
    if not is_dev_id(dev_id):
        return f"⛔ Твоего ID ({dev_id}) нет в списке исполнителей"
    if order["status"] != "active":
        return "Заказ уже завершён"
    thread_id = order["thread_id"]
    session = dev_sessions.get(thread_id)
    holder = session["dev_id"] if session else order["dev_id"]
    if holder != dev_id and not is_owner(dev_id):
        return "Это не твоя загрузка" if session else MSG_OTHER_DEV
    dev_sessions.pop(thread_id, None)
    session_batcher.drop(thread_id)
    await send_panel(bot, order, note="↩️ Загрузка отменена")
    return None


@locked
async def act_send_upload(bot: Bot, order, dev_id: int):
    err = assignee_error(order, dev_id)
    if err:
        return err
    thread_id = order["thread_id"]
    session = dev_sessions.get(thread_id)
    if not session or session["dev_id"] != dev_id or session["kind"] not in ("preview", "final"):
        return "Загрузка не найдена — начни заново"
    kind = session["kind"]
    if (kind == "preview" and order["stage"] not in (2, 3)) or (
        kind == "final" and order["stage"] not in (4, 5)
    ):
        dev_sessions.pop(thread_id, None)
        session_batcher.drop(thread_id)
        await send_panel(bot, order)
        return "Этот шаг уже неактуален — панель обновлена"
    if not session["messages"]:
        return "Сначала пришли файл в эту тему"
    if kind == "preview":
        problem = requisites_problem(dev_id)
        if problem:
            return problem

    dev_sessions.pop(thread_id, None)
    session_batcher.drop(thread_id)

    prev_stage = order["stage"]
    old_pay = order.get("pay_msg_id")
    order["stage"] = 3 if kind == "preview" else 5
    if kind == "preview":
        order["pay_msg_id"] = None  # под новым превью реквизиты отправляются заново

    if kind == "final" and prev_stage == 5:
        # Ещё один файл после выдачи: статус с первым файлом остаётся у клиента нетронутым
        try:
            await send_batch(bot, order["user_id"], session["messages"])
            ok = True
        except Exception:
            logging.exception("Не удалось отправить доп. файл клиенту (заказ №%s)", order["no"])
            ok = False
    else:
        ok = await safe_push_client_status(bot, order, media=session["messages"])
    if not ok:
        order["stage"] = prev_stage
        order["pay_msg_id"] = old_pay
        dev_sessions[thread_id] = session
        return "⚠️ Не получилось отправить клиенту — файлы сохранены, нажми «Отправить» ещё раз"

    order["updated"] = now_ts()
    order["last_from"] = "dev"
    if kind == "final":
        note = "📦 <b>Файл отправлен клиенту</b> · чат открыт"
    else:
        order["preview"] = preview_info(session["messages"])  # его покажет приложение
        # Новое превью — старые реквизиты остались выше, шлём заново под превью
        if old_pay:
            try:
                await bot.delete_message(order["user_id"], old_pay)
            except Exception:
                pass
        saved = dev_requisites.get(dev_id)
        sent_req = await send_requisites(bot, order, saved) if saved else False
        note = "✅ <b>Превью отправлено</b>" + (
            " · 💳 оплата в приложении" if sent_req else " · ⚠️ реквизитов нет"
        )
    save_state()
    await refresh_topic_card(bot, order)
    await send_panel(bot, order, note=note)
    await log_history(bot, order, "файл отправлен" if kind == "final" else "превью отправлено")
    return None


async def complete_order(bot: Bot, order, by: str):
    """Завершение заказа (исполнителем, клиентом или автоматически): тема закрывается
    для переписки, клиенту приходит просьба об отзыве."""
    if order["status"] != "active":
        return
    finish_order(order, "done")
    user_id = order["user_id"]
    for key in ("pay_msg_id",):
        mid = order.pop(key, None)
        if mid:
            await safe_delete_msg(bot, user_id, mid)
    status_id = order.get("status_msg_id")
    if status_id:  # у статуса пропадает кнопка «Завершить»
        try:
            await bot.edit_message_reply_markup(
                chat_id=user_id, message_id=status_id, reply_markup=client_status_kb(order)
            )
        except Exception:
            pass
    try:
        await bot.send_message(
            user_id,
            f"🖤 <b>Заказ №{order['no']} завершён</b>\nСпасибо, что выбрал CortexEdits.",
            reply_markup=kb([
                [btn("⭐ Оставить отзыв", url=SUPPORT_URL, style="success")],
                [btn("📢 Канал", url=CHANNEL_URL), order_app_btn()],
            ]),
            parse_mode="HTML",
        )
    except Exception:
        logging.exception("Не удалось отправить просьбу об отзыве (заказ №%s)", order["no"])
    await refresh_topic_card(bot, order)
    await send_panel(bot, order, note=f"✅ <b>Заказ завершён</b> · {esc(by)}")
    await log_history(bot, order, f"завершён · {esc(by)}")


async def safe_delete_msg(bot: Bot, chat_id: int, message_id: int):
    try:
        await bot.delete_message(chat_id, message_id)
    except Exception:
        pass


@locked
async def act_done(bot: Bot, order, dev_id: int):
    err = assignee_error(order, dev_id)
    if err:
        return err
    if order["stage"] != 5:
        return "Сначала отправь клиенту готовый файл"
    await complete_order(bot, order, "исполнителем")
    return None


@locked
async def act_check_requisites(bot: Bot, order, dev_id: int):
    """Показывает исполнителю, что именно увидел клиент (сообщение само исчезнет)."""
    err = assignee_error(order, dev_id)
    if err:
        return err
    shown = order.get("pay_text")
    if order.get("pay_msg_id") and shown:
        await temp_notice(
            bot,
            order["thread_id"],
            "✅ <b>Клиент получил реквизиты</b>\n\n" + "\n".join(requisites_lines(shown)),
            markup=kb([[btn("📤 Отправить ещё раз", f"d_reqsend_{order['no']}")]]),
            ttl=45,
        )
        return None
    problem = requisites_problem(dev_id)
    await temp_notice(
        bot,
        order["thread_id"],
        "⚠️ <b>Клиент пока не получил реквизиты</b>",
        markup=(
            kb([[btn("📤 Отправить сейчас", f"d_reqsend_{order['no']}", style="success")]])
            if not problem
            else requisites_link_kb()
        ),
        ttl=45,
    )
    return problem


@router.callback_query(F.data.startswith("d_done_"))
async def d_done(callback: CallbackQuery, bot: Bot):
    order = await dev_guard_assignee(callback, int(callback.data.split("_")[2]))
    if not order:
        return
    await callback.answer()
    err = await act_done(bot, order, callback.from_user.id)
    if err:
        await tell_dev(bot, order, err)


@router.callback_query(F.data.startswith("d_reqsend_"))
async def d_reqsend(callback: CallbackQuery, bot: Bot):
    order = await dev_guard_assignee(callback, int(callback.data.split("_")[2]))
    if not order:
        return
    dev_id = callback.from_user.id
    if order["stage"] != 3:
        await callback.answer("Реквизиты отправляются на шаге оплаты", show_alert=True)
        return
    if requisites_problem(dev_id):
        await callback.answer("Сначала сохрани реквизиты в ⚙️ Настройки", show_alert=True)
        return
    await callback.answer("Отправляю…")
    await safe_delete(callback.message)
    err = await act_send_requisites(bot, order, dev_id)
    if err:
        await tell_dev(bot, order, err)


@locked
async def act_send_requisites(bot: Bot, order, dev_id: int):
    err = assignee_error(order, dev_id)
    if err:
        return err
    if order["stage"] != 3:
        return "Реквизиты отправляются на шаге оплаты"
    problem = requisites_problem(dev_id)
    if problem:
        return problem
    ok = await send_requisites(bot, order, dev_requisites[dev_id])
    if ok:
        try:
            await bot.send_message(
                order["user_id"],
                f"💳 <b>Заказ №{order['no']}</b>\nРеквизиты — в приложении 👇",
                reply_markup=kb([[app_btn("💳 Оплатить", "orders", style="success")]])
                if WEBAPP_URL
                else None,
                parse_mode="HTML",
            )
        except Exception:
            ok = False
    await send_panel(bot, order, note="✅ Реквизиты обновлены" if ok else "⚠️ Клиент не получил уведомление")
    return None if ok else "⚠️ Не ушло — возможно, клиент заблокировал бота"


@locked
async def act_pay_reject(bot: Bot, order, dev_id: int):
    """Клиент отметил оплату, а денег нет."""
    err = assignee_error(order, dev_id)
    if err:
        return err
    if order["stage"] != 3 or not order.get("paid_claim"):
        return "Клиент не сообщал об оплате"
    order.pop("paid_claim", None)
    order["updated"] = now_ts()
    last_paid_ping.pop(("paid", order["no"]), None)
    save_state()
    try:
        await bot.send_message(
            order["user_id"],
            f"⏳ <b>Заказ №{order['no']}</b>\nОплата пока не найдена. Проверь перевод"
            " или напиши сюда.",
            reply_markup=kb([[app_btn("💳 Оплатить", "orders", style="success")]])
            if WEBAPP_URL
            else None,
            parse_mode="HTML",
        )
    except Exception:
        logging.exception("Не удалось написать клиенту (заказ №%s)", order["no"])
    await send_panel(bot, order, note="⚠️ Отмечено: оплата не пришла")
    await log_history(bot, order, "оплата не найдена")
    return None


@locked
async def act_message(bot: Bot, order, dev, text: str):
    """Сообщение клиенту из приложения. Копия остаётся в теме заказа."""
    err = assignee_error(order, dev.id)
    if err:
        return err
    try:
        await tg_call(bot.send_message, chat_id=order["user_id"], text=text)
    except Exception:
        logging.exception("Не удалось отправить сообщение клиенту (заказ №%s)", order["no"])
        return "⚠️ Не удалось доставить сообщение клиенту."
    order["updated"] = now_ts()
    order["last_from"] = "dev"
    save_state()
    try:
        await tg_call(
            bot.send_message,
            chat_id=WORK_GROUP_ID,
            message_thread_id=order["thread_id"],
            text=f"📱 <b>Из приложения клиенту</b> · {esc(dev.full_name)}\n<blockquote>{esc(text)}</blockquote>",
            parse_mode="HTML",
        )
    except Exception:
        logging.exception("Не удалось записать сообщение в тему (заказ №%s)", order["no"])
    return None


@locked
async def act_paid(bot: Bot, order, dev_id: int):
    err = assignee_error(order, dev_id)
    if err:
        return err
    if order["stage"] != 3:
        return "Сначала отправь клиенту превью"
    order["stage"] = 4
    order.pop("paid_claim", None)
    order["updated"] = now_ts()
    save_state()
    await refresh_topic_card(bot, order)
    await safe_push_client_status(bot, order)
    await send_panel(bot, order, note="💰 <b>Оплата получена</b>")
    await log_history(bot, order, "оплата получена")
    return None


# --- inline-кнопки (свободные заказы, запасная панель /panel, старые панели) ---


@router.callback_query(F.data.startswith("d_preview_"))
async def d_preview(callback: CallbackQuery, bot: Bot):
    order = await dev_guard_assignee(callback, int(callback.data.split("_")[2]))
    if not order:
        return
    await callback.answer()
    err = await act_start_upload(bot, order, callback.from_user.id, "preview")
    if err:
        await tell_dev(bot, order, err)


@router.callback_query(F.data.startswith("d_final_"))
async def d_final(callback: CallbackQuery, bot: Bot):
    order = await dev_guard_assignee(callback, int(callback.data.split("_")[2]))
    if not order:
        return
    await callback.answer()
    err = await act_start_upload(bot, order, callback.from_user.id, "final")
    if err:
        await tell_dev(bot, order, err)


@router.callback_query(F.data.startswith("d_req_"))
@router.callback_query(F.data.startswith("d_reqnew_"))
async def d_requisites_moved(callback: CallbackQuery):
    """Кнопки реквизитов из старых панелей: теперь реквизиты живут в настройках."""
    await callback.answer(
        "💳 Реквизиты теперь в ⚙️ Настройки (личка с ботом). Бот сам отправит их"
        " клиенту вместе с превью.",
        show_alert=True,
    )


@router.callback_query(F.data.startswith("d_sessno_"))
async def d_session_cancel(callback: CallbackQuery, bot: Bot):
    order = await dev_guard(callback, int(callback.data.split("_")[2]))
    if not order:
        return
    await callback.answer("Отменено")
    if order["status"] == "active":
        err = await act_cancel_upload(bot, order, callback.from_user.id)
        if err:
            await tell_dev(bot, order, err)


@router.callback_query(F.data.startswith("d_send_"))
async def d_send_to_client(callback: CallbackQuery, bot: Bot):
    order = await dev_guard_assignee(callback, int(callback.data.split("_")[2]))
    if not order:
        return
    await callback.answer("Отправляю клиенту…")
    err = await act_send_upload(bot, order, callback.from_user.id)
    if err:
        await tell_dev(bot, order, err)


@router.callback_query(F.data.startswith("d_paid_"))
async def d_paid(callback: CallbackQuery, bot: Bot):
    order = await dev_guard_assignee(callback, int(callback.data.split("_")[2]))
    if not order:
        return
    await callback.answer("Оплата отмечена ✅")
    err = await act_paid(bot, order, callback.from_user.id)
    if err:
        await tell_dev(bot, order, err)


# --- кнопки панели под строкой ввода ---


async def handle_panel_label(message: Message, bot: Bot, order, label: str) -> bool:
    """Нажатие кнопки панели. True — сообщение обработано (клиенту оно не уходит)."""
    dev_id = message.from_user.id
    if not is_dev_id(dev_id):
        return False
    dev_names[dev_id] = message.from_user.full_name
    await safe_delete(message)  # нажатие не остаётся в теме

    thread_id = order["thread_id"]
    no = order["no"]
    if order["status"] != "active":
        await temp_notice(bot, thread_id, "⚠️ Заказ уже завершён.")
        return True

    # Клавиатура на экране устарела (бот перезапускался, этап сменился) — обновляем её
    stale = order.get("dev_id") == dev_id and label not in available_labels(order)

    err = None
    try:
        if label == P_INFO:
            await temp_notice(
                bot, thread_id, build_topic_text(order) + "\n\n" + next_step_text(order), ttl=25
            )
        elif label == P_APP:
            markup = card_kb(order)
            if markup:
                await temp_notice(bot, thread_id, f"🖤 <b>Заказ №{no}</b>", markup=markup, ttl=60)
            else:
                err = "Приложение недоступно"
        elif label == P_XFER:
            if order["dev_id"] is None or not can_transfer(order, dev_id):
                err = MSG_OTHER_DEV
            else:
                rows = await xfer_rows(bot, order, ephemeral=True)
                await temp_notice(
                    bot, thread_id, f"🔁 Кому передать заказ №{no}?", markup=kb(rows), ttl=120
                )
        elif label == P_CLOSE:
            err = close_error(order, dev_id)
            if not err:
                await temp_notice(
                    bot,
                    thread_id,
                    f"❌ Закрыть заказ №{no}?\nТема удалится, клиент получит уведомление.",
                    markup=kb([[
                        btn("✅ Да, закрыть", f"d_closeyes_{no}", style="danger"),
                        btn("↩️ Отмена", f"d_closeno_{no}_x"),
                    ]]),
                    ttl=60,
                )
        elif stale:
            err = "Кнопка устарела — обновил панель"
        else:
            err = assignee_error(order, dev_id)
            if not err:
                if label in (P_PREVIEW, P_PREVIEW2):
                    err = await act_start_upload(bot, order, dev_id, "preview")
                elif label in (P_FINAL, P_FINAL2):
                    err = await act_start_upload(bot, order, dev_id, "final")
                elif label == P_PAID:
                    err = await act_paid(bot, order, dev_id)
                elif label == P_DONE:
                    err = await act_done(bot, order, dev_id)
                elif label == P_REQCHK:
                    err = await act_check_requisites(bot, order, dev_id)
                elif label == P_SEND:
                    err = await act_send_upload(bot, order, dev_id)
                elif label == P_CANCEL:
                    err = await act_cancel_upload(bot, order, dev_id)
    except Exception:
        logging.exception("Ошибка кнопки панели «%s» (заказ №%s)", label, no)
        err = "⚠️ Что-то пошло не так — попробуй ещё раз"

    if err:
        await tell_dev(bot, order, err)
    if stale and ping_allowed("panel", no, 3):
        await refresh_panel(bot, order)
    return True


# --- передача заказа другому разработчику ---


def can_transfer(order, dev_id: int) -> bool:
    return dev_id == order["dev_id"] or is_owner(dev_id)


def close_error(order, dev_id: int):
    """Кто может закрыть заказ: свободный — любой исполнитель, взятый — только его
    исполнитель или владелец, оплаченный — только владелец (деньги уже получены)."""
    if not is_dev_id(dev_id):
        return f"⛔ Твоего ID ({dev_id}) нет в списке исполнителей"
    if order["status"] != "active":
        return None  # завершённый заказ: тему может удалить любой исполнитель
    if order["dev_id"] not in (None, dev_id) and not is_owner(dev_id):
        return MSG_OTHER_DEV
    if order.get("paid_claim") and order["stage"] == 3 and not is_owner(dev_id):
        return (
            "⚠️ Клиент сообщил об оплате. Проверь перевод: «Оплата получена» — или отметь"
            " в приложении «Оплата не пришла»."
        )
    if order["stage"] >= 4 and not is_owner(dev_id):
        return (
            "💰 Заказ уже оплачен — закрыть его может только владелец."
            " Выдай файл или передай заказ."
        )
    return None


async def xfer_rows(bot: Bot, order, ephemeral: bool = False):
    """Кнопки выбора исполнителя. ephemeral — короткое окно, которое «Отмена» просто убирает."""
    rows = []
    for dev_id in DEV_IDS:
        if dev_id == order["dev_id"]:
            continue
        name = await get_dev_name(bot, dev_id)
        rows.append([btn(f"👨‍💻 {name}", f"d_xferto_{order['no']}_{dev_id}")])
    rows.append([btn("🔓 Вернуть в общую очередь", f"d_xferq_{order['no']}")])
    if ephemeral:
        rows.append([btn("✖ Отмена", f"d_xferback_{order['no']}_x")])
    else:
        rows.append([btn("↩️ Назад", f"d_xferback_{order['no']}")])
    return rows


@router.callback_query(F.data.startswith("d_xfer_"))
async def d_transfer_menu(callback: CallbackQuery, bot: Bot):
    order = await dev_guard(callback, int(callback.data.split("_")[2]))
    if not order:
        return
    if order["status"] != "active" or order["dev_id"] is None:
        await callback.answer("Передавать можно только взятый заказ", show_alert=True)
        return
    if not can_transfer(order, callback.from_user.id):
        await callback.answer("⚠️ Заказ закреплён за другим исполнителем", show_alert=True)
        return

    await callback.answer()
    rows = await xfer_rows(bot, order)
    try:
        await callback.message.edit_reply_markup(reply_markup=kb(rows))
    except Exception:
        pass


@router.callback_query(F.data.startswith("d_xferback_"))
async def d_transfer_back(callback: CallbackQuery):
    order = await dev_guard(callback, int(callback.data.split("_")[2]))
    if not order:
        return
    if callback.data.endswith("_x"):  # короткое окно выбора — просто убираем
        await safe_delete(callback.message)
        await callback.answer()
        return
    try:
        await callback.message.edit_reply_markup(reply_markup=topic_kb(order))
    except Exception:
        pass
    await callback.answer()


async def reset_dev_session(bot: Bot, order):
    """При передаче заказа незавершённая загрузка старого исполнителя сбрасывается
    (старую панель заменит send_panel)."""
    dev_sessions.pop(order["thread_id"], None)
    session_batcher.drop(order["thread_id"])


@router.callback_query(F.data.startswith("d_xferto_"))
async def d_transfer_to(callback: CallbackQuery, bot: Bot):
    parts = callback.data.split("_")
    order = await dev_guard(callback, int(parts[2]))
    if not order:
        return
    async def confirmed():
        await callback.answer("Заказ передан")
        await safe_delete(callback.message)

    error = await act_transfer(bot, order, callback.from_user.id, int(parts[3]), on_ok=confirmed)
    if error:
        await callback.answer(error, show_alert=True)


@locked
async def act_transfer(bot: Bot, order, actor_id: int, new_dev: int, on_ok=None):
    if not is_dev_id(actor_id):
        return f"⛔ Твоего ID ({actor_id}) нет в списке исполнителей"
    if order["status"] != "active" or order["dev_id"] is None:
        return "Передавать можно только взятый заказ"
    if not can_transfer(order, actor_id):
        return MSG_OTHER_DEV
    if new_dev not in DEV_IDS or new_dev == order["dev_id"]:
        return "Этому исполнителю передать нельзя"

    old_dev = order["dev_id"]
    old_name = order.get("dev_name") or await get_dev_name(bot, old_dev)
    new_name = await get_dev_name(bot, new_dev)

    order["dev_id"] = new_dev
    order["dev_name"] = new_name
    order["updated"] = now_ts()
    save_state()

    await run_hook(on_ok)
    await reset_dev_session(bot, order)
    await refresh_topic_card(bot, order)
    # Панель закроется у старого исполнителя и откроется у нового
    extra = await reissue_requisites(bot, order, new_dev, old_name=old_name)
    transfer_note = f"🔁 {mention(old_dev, old_name)} → {mention(new_dev, new_name)}"
    if extra:
        transfer_note += f"\n{extra}"
    await send_panel(bot, order, note=transfer_note)
    problem = requisites_problem(new_dev)
    if problem and order["stage"] <= 3:
        await temp_notice(
            bot,
            order["thread_id"],
            f"{mention(new_dev, new_name)}, {problem}",
            markup=requisites_link_kb(),
            ttl=60,
        )
    await log_history(bot, order, f"передан: {esc(old_name)} → {esc(new_name)}")
    return None


@router.callback_query(F.data.startswith("d_xferq_"))
async def d_transfer_to_queue(callback: CallbackQuery, bot: Bot):
    order = await dev_guard(callback, int(callback.data.split("_")[2]))
    if not order:
        return

    async def confirmed():
        await callback.answer("Заказ возвращён в очередь")
        await safe_delete(callback.message)

    error = await act_release(bot, order, callback.from_user.id, on_ok=confirmed)
    if error:
        await callback.answer(error, show_alert=True)


@locked
async def act_release(bot: Bot, order, actor_id: int, on_ok=None):
    """Возвращает заказ в общую очередь."""
    if not is_dev_id(actor_id):
        return f"⛔ Твоего ID ({actor_id}) нет в списке исполнителей"
    if order["status"] != "active" or order["dev_id"] is None:
        return "Заказ и так свободен"
    if not can_transfer(order, actor_id):
        return MSG_OTHER_DEV

    old_dev = order["dev_id"]
    old_name = order.get("dev_name") or await get_dev_name(bot, old_dev)
    order["dev_id"] = None
    order["dev_name"] = None
    regress = order["stage"] == 2  # клиент не должен думать, что над заказом кто-то работает
    if regress:
        order["stage"] = 1
    order["updated"] = now_ts()
    save_state()

    await run_hook(on_ok)
    await reset_dev_session(bot, order)
    await refresh_topic_card(bot, order)
    # Панель закроется у прежнего исполнителя, заказ снова получит кнопку «Взять»
    queue_note = f"🔓 {mention(old_dev, old_name)} вернул заказ в очередь"
    if order["stage"] == 3 and await revoke_requisites(bot, order):
        queue_note += "\n💳 Реквизиты у клиента убраны — новый исполнитель отправит свои."
    await send_panel(bot, order, note=queue_note)
    await log_history(bot, order, f"в очередь · {esc(old_name)}")
    if regress:
        await safe_push_client_status(bot, order)
    return None


# --- закрытие заказа / удаление темы ---


@router.callback_query(F.data.startswith("d_close_"))
async def d_close_ask(callback: CallbackQuery):
    order = await dev_guard(callback, int(callback.data.split("_")[2]))
    if not order:
        return
    err = close_error(order, callback.from_user.id)
    if err:
        await callback.answer(err, show_alert=True)
        return
    try:
        await callback.message.edit_reply_markup(
            reply_markup=kb([[
                btn("✅ Да, закрыть", f"d_closeyes_{order['no']}", style="danger"),
                btn("↩️ Отмена", f"d_closeno_{order['no']}"),
            ]])
        )
    except Exception:
        pass
    await callback.answer("Точно закрыть?")


@router.callback_query(F.data.startswith("d_closeno_"))
async def d_close_no(callback: CallbackQuery):
    order = await dev_guard(callback, int(callback.data.split("_")[2]))
    if not order:
        return
    if callback.data.endswith("_x"):  # короткое окно подтверждения — просто убираем
        await safe_delete(callback.message)
        await callback.answer("Действие отменено.")
        return
    try:
        await callback.message.edit_reply_markup(reply_markup=topic_kb(order))
    except Exception:
        pass
    await callback.answer("Действие отменено.")


@router.callback_query(F.data.startswith("d_closeyes_"))
async def d_close_yes(callback: CallbackQuery, bot: Bot):
    order = await dev_guard(callback, int(callback.data.split("_")[2]))
    if not order:
        return
    error = await act_close(
        bot, order, callback.from_user, on_ok=lambda: callback.answer("Заказ закрыт!")
    )
    if error:
        await callback.answer(error, show_alert=True)


@locked
async def act_close(bot: Bot, order, actor, on_ok=None):
    """Закрывает заказ (или убирает тему уже завершённого)."""
    err = close_error(order, actor.id)
    if err:
        return err
    if order["status"] == "active":
        finish_order(order, "cancelled")
        await run_hook(on_ok)
        on_ok = None
        await log_history(bot, order, f"закрыт · {esc(actor.full_name)}")
        for old_id in (order.get("status_msg_id"), order.get("pay_msg_id")):
            if old_id:
                try:
                    await bot.delete_message(order["user_id"], old_id)
                except Exception:
                    pass
        try:
            await bot.send_message(
                order["user_id"],
                "Ваш заказ был закрыт. Спасибо что обратились к нам",
                reply_markup=back_to_menu_kb(),
            )
        except Exception:
            pass

    await run_hook(on_ok)
    try:
        await bot.delete_forum_topic(
            chat_id=WORK_GROUP_ID, message_thread_id=order["thread_id"]
        )
    except Exception:
        logging.exception("Не удалось удалить тему заказа №%s", order["no"])
    return None


# ===================== РАЗРАБОТЧИКИ: СООБЩЕНИЯ В ТЕМЕ =====================


def find_order_by_thread(thread_id: int):
    no = thread_order.get(thread_id)
    if no:
        return orders[no]
    for order in orders.values():
        if order["thread_id"] == thread_id:
            return order
    return None


@router.message(Command("panel"), F.chat.id == WORK_GROUP_ID, F.message_thread_id)
async def cmd_panel(message: Message, bot: Bot):
    """/panel в теме заказа: исполнителю заново открывает панель под строкой ввода
    (если она пропала), остальным (например, владельцу) — показывает кнопки управления."""
    if message.from_user is None or not is_dev_id(message.from_user.id):
        return
    thread_id = message.message_thread_id
    if thread_id in (service_topics.get("settings"), service_topics.get("history")):
        return
    order = find_order_by_thread(thread_id)
    await safe_delete(message)
    if not order:
        return
    if order["status"] != "active":
        await temp_notice(bot, thread_id, "⚠️ Заказ уже завершён.")
        return
    dev_id = message.from_user.id
    dev_names[dev_id] = message.from_user.full_name
    if order["dev_id"] in (None, dev_id):
        await refresh_panel(bot, order)
    else:
        await temp_notice(
            bot,
            thread_id,
            f"🛠 Управление заказом №{order['no']}",
            markup=topic_kb(order),
            ttl=120,
        )


@router.message(F.chat.id == WORK_GROUP_ID, F.message_thread_id)
async def dev_to_client_chat(message: Message, bot: Bot):
    if message.from_user is None or message.from_user.is_bot:
        return

    thread_id = message.message_thread_id
    if thread_id in (service_topics.get("settings"), service_topics.get("history")):
        return  # служебные темы: бот там ничего не пересылает
    order = find_order_by_thread(thread_id)
    if not order:
        return

    # Кнопки панели под строкой ввода приходят сюда обычным текстом — клиенту не уходят
    label = (message.text or "").strip()
    if label in PANEL_LABELS and await handle_panel_label(message, bot, order, label):
        return

    if order["status"] != "active":
        await temp_notice(bot, thread_id, "⚠️ Заказ завершён — клиенту сообщения не уходят.", ttl=8)
        return

    dev_id = message.from_user.id
    session = dev_sessions.get(thread_id)

    # Команды и заметки для своих (текст, начинающийся с #) клиенту не уходят
    if message.text and message.text.startswith(("/", "#")):
        return

    # Идёт загрузка превью/файла: файлы только собираем, ничего клиенту не уходит
    in_session = bool(
        session and session["dev_id"] == dev_id and session["kind"] in ("preview", "final")
    )
    if in_session and is_collectable(message):
        session["messages"].append(message)
        session_batcher.add(thread_id, message, SESSION_COUNT_DELAY, bot)
        await react_ok(bot, message)  # сразу видно, что файл принят
        return
    if in_session:
        if ping_allowed("sess_hint", order["no"], 15):
            await temp_notice(
                bot,
                thread_id,
                "📎 Идёт загрузка — сообщения клиенту не уходят. Пришли файлы и нажми"
                " «✅ Отправить клиенту» или «✖ Отменить загрузку».",
                ttl=12,
            )
        return

    assigned = order["dev_id"]
    if not assigned:
        await temp_notice(bot, thread_id, MSG_NOT_TAKEN, ttl=10)
        return
    if assigned != dev_id:
        await temp_notice(bot, thread_id, MSG_OTHER_DEV, ttl=10)
        return

    # Файл вне загрузки клиенту не отправляем — только через кнопки панели
    if is_uploadable(message):
        if ping_allowed("file_hint", order["no"], 10):
            await temp_notice(
                bot,
                thread_id,
                "📎 Файл клиенту не отправлен. Чтобы отправить — нажми «🎬 Отправить превью»"
                " или «📦 Отправить файл клиенту» на панели.",
                ttl=12,
            )
        return

    try:
        await tg_call(message.copy_to, order["user_id"])
        touch_order(order)
        mark_message(order, "dev")
    except Exception:
        logging.exception("Не удалось отправить сообщение клиенту %s", order["user_id"])
        await message.reply("⚠️ Не удалось доставить сообщение клиенту.")


class AntiFlood(BaseMiddleware):
    """Защита от спама: лимит событий в окне времени, затем временный блок.
    Заодно игнорирует всё, что пришло не из личек и не из рабочей группы."""

    def __init__(self, limit, window, warn_alert: bool):
        self.limit = limit
        self.window = window
        self.warn_alert = warn_alert
        self.hits = {}
        self.blocked = {}

    def prune(self):
        now = time.monotonic()
        for uid in [u for u, t in self.blocked.items() if t < now]:
            self.blocked.pop(uid, None)
        for uid in [u for u, h in self.hits.items() if not h or now - h[-1] > self.window]:
            self.hits.pop(uid, None)

    async def __call__(self, handler, event, data):
        if isinstance(event, CallbackQuery):
            chat = event.message.chat if event.message else None
        else:
            chat = event.chat
        if chat is None:
            return None
        if chat.type != "private" and chat.id != WORK_GROUP_ID:
            return None  # чужие группы и каналы бот не обслуживает
        user = event.from_user
        if user is None or user.is_bot:
            return None
        # В рабочей группе клиентские кнопки может нажимать только команда
        # (у кнопок d_… своя проверка с понятным ответом)
        if (
            isinstance(event, CallbackQuery)
            and chat.id == WORK_GROUP_ID
            and not is_dev_id(user.id)
            and not str(event.data or "").startswith("d_")
        ):
            try:
                await event.answer("Нет доступа")
            except Exception:
                pass
            return None
        if user.id in banned and not is_dev_id(user.id):
            if isinstance(event, CallbackQuery):
                try:
                    await event.answer()
                except Exception:
                    pass
            return None
        if chat.type == "private" and user.id not in known_users and len(known_users) < 100000:
            known_users.add(user.id)
            save_state()
        if is_dev_id(user.id):
            return await handler(event, data)

        now = time.monotonic()
        until = self.blocked.get(user.id, 0)
        if until > now:
            if isinstance(event, CallbackQuery):
                try:
                    await event.answer()
                except Exception:
                    pass
            return None

        hits = self.hits.setdefault(user.id, deque())
        hits.append(now)
        while hits and now - hits[0] > self.window:
            hits.popleft()
        if len(hits) > self.limit:
            self.blocked[user.id] = now + BLOCK_SECONDS
            hits.clear()
            logging.warning("Анти-флуд: пользователь %s заблокирован на %s сек.", user.id, BLOCK_SECONDS)
            try:
                if isinstance(event, CallbackQuery):
                    await event.answer("⏳ Слишком много нажатий. Подожди минуту.", show_alert=True)
                else:
                    await event.answer("⏳ Слишком много сообщений. Подожди минуту и попробуй снова.")
            except Exception:
                pass
            return None
        return await handler(event, data)


msg_flood = AntiFlood(MSG_LIMIT[0], MSG_LIMIT[1], False)
cb_flood = AntiFlood(CB_LIMIT[0], CB_LIMIT[1], True)
router.message.outer_middleware(msg_flood)
router.callback_query.outer_middleware(cb_flood)


# Бота добавили в чужую группу — сразу выходим
@router.my_chat_member()
async def on_added_somewhere(event: ChatMemberUpdated, bot: Bot):
    if event.chat.type != "private" and event.chat.id != WORK_GROUP_ID:
        if event.new_chat_member.status in ("member", "administrator"):
            try:
                await bot.leave_chat(event.chat.id)
            except Exception:
                logging.exception("Не удалось выйти из чата %s", event.chat.id)


async def cleanup_loop(bot: Bot):
    """Раз в 10 минут чистит из памяти забытые заявки и служебные таймеры."""
    while True:
        await asyncio.sleep(600)
        try:
            now = time.time()
            for uid in [u for u, d in drafts.items() if now - d.get("ts", now) > DRAFT_TTL]:
                drafts.pop(uid, None)
            mono = time.monotonic()
            for key in [k for k, t in last_hint.items() if mono - t > 3600]:
                last_hint.pop(key, None)
            for key in [k for k, t in last_paid_ping.items() if mono - t > 3600]:
                last_paid_ping.pop(key, None)
            for key in [k for k, t in last_order_ts.items() if mono - t > 3600]:
                last_order_ts.pop(key, None)
            msg_flood.prune()
            cb_flood.prune()
            for order in [
                o
                for o in orders.values()
                if o["status"] == "active"
                and o["stage"] == 5
                and now_ts() - o.get("updated", 0) > DELIVERED_AUTO_DONE
            ]:
                try:
                    await act_auto_done(bot, order)
                except Exception:
                    logging.exception("Не удалось автозавершить заказ №%s", order["no"])
        except Exception:
            logging.exception("Ошибка фоновой очистки")


# Кнопки из старых версий бота и любые устаревшие (должен быть последним!)
@router.callback_query()
async def cb_unknown(callback: CallbackQuery):
    await callback.answer("Эта кнопка устарела. Нажми /start", show_alert=True)


async def restore_migrated(bot: Bot, migrated: list):
    """Для заказов из старой версии бота создаём новые карточки с рабочими кнопками."""
    for no in migrated:
        order = orders[no]
        try:
            await refresh_topic_card(bot, order)
            await push_client_status(bot, order)
        except Exception:
            logging.exception("Не удалось обновить перенесённый заказ №%s", no)


async def start_webapp(bot: Bot):
    """Запускает мини-приложение. Если что-то не так, бот всё равно работает."""
    try:
        import webapp

        runner = await webapp.start(sys.modules[__name__], bot, WEBAPP_HOST, WEBAPP_PORT)
    except Exception:
        logging.exception("Мини-приложение не запустилось (бот работает без него)")
        return None
    logging.info("Мини-приложение слушает порт %s", WEBAPP_PORT)
    if not WEBAPP_URL:
        logging.warning("Не задан WEBAPP_URL — кнопка приложения в боте не появится")
    elif not WEBAPP_URL.startswith("https://"):
        logging.error("WEBAPP_URL должен начинаться с https://")
    return runner


async def set_app_menu_button(bot: Bot):
    """Кнопка приложения слева от строки ввода в личке с ботом."""
    if not WEBAPP_URL:
        return
    try:
        from aiogram.types import MenuButtonWebApp

        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text="Приложение", web_app=WebAppInfo(url=WEBAPP_URL))
        )
    except Exception:
        logging.exception("Не удалось поставить кнопку меню — проверь WEBAPP_URL")


async def main():
    global WEBAPP_URL
    if WEBAPP_URL and not WEBAPP_URL.startswith("https://"):
        logging.error("WEBAPP_URL без https:// — Telegram такой адрес не примет, кнопки отключены")
        WEBAPP_URL = ""
    move_old_state()
    migrated = load_state()
    if save_state(durable=True):
        logging.info("Файл состояния: %s", os.path.abspath(STATE_FILE))
    else:
        logging.error(
            "⚠️ Файл состояния %s недоступен для записи — заказы и реквизиты не сохранятся!",
            os.path.abspath(STATE_FILE),
        )
    bot = Bot(token=TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=True)
    if migrated:
        await restore_migrated(bot, migrated)
    try:
        me = await bot.get_me()
        bot_info["username"] = me.username
    except Exception:
        logging.exception("Не удалось получить имя бота")
    for order in list(orders.values()):
        if order["status"] != "active":
            continue
        try:
            await refresh_topic_card(bot, order)  # обновляет карточку и кнопку «Открыть в приложении»
            if order.get("panel_v") != 2:  # один раз переводим старые панели на новую
                await send_panel(bot, order)
        except Exception:
            logging.exception("Не удалось обновить тему заказа №%s", order["no"])
    if bot_info["settings_migrated"]:
        # старую тему «Реквизиты» переименовываем в «Настройки», старую инструкцию убираем
        try:
            await bot.edit_forum_topic(
                chat_id=WORK_GROUP_ID,
                message_thread_id=service_topics["settings"],
                name=SETTINGS_TOPIC_NAME,
            )
        except Exception:
            logging.exception("Не удалось переименовать тему")
        if bot_info["old_intro"]:
            try:
                await bot.delete_message(WORK_GROUP_ID, bot_info["old_intro"])
            except Exception:
                pass
        bot_info["settings_migrated"] = False
        save_state()
    for key, name in (
        ("history", HISTORY_TOPIC_NAME),
        ("settings", SETTINGS_TOPIC_NAME),
        ("notes", NOTES_TOPIC_NAME),
    ):
        try:
            await ensure_service_topic(bot, key, name)
            if key == "settings" and not service_topics.get("settings_intro"):
                link = f"https://t.me/{bot_info['username']}?start=settings"
                intro = await tg_call(
                    bot.send_message,
                    chat_id=WORK_GROUP_ID,
                    message_thread_id=service_topics["settings"],
                    text=(
                        "⚙️ <b>Настройки</b>\n\n"
                        "Панель открывается в личке с ботом и выезжает снизу — как кнопки"
                        " «Готово / Отменить»:\n"
                        "▪️ 💳 реквизиты\n▪️ 📋 твои заказы\n▪️ 📊 статистика"
                    ),
                    reply_markup=kb([[btn("⚙️ Открыть настройки", url=link, style="primary")]])
                    if bot_info["username"]
                    else None,
                    parse_mode="HTML",
                )
                service_topics["settings_intro"] = intro.message_id
                save_state()
                try:
                    await bot.pin_chat_message(
                        WORK_GROUP_ID, intro.message_id, disable_notification=True
                    )
                except Exception:
                    pass
        except Exception:
            logging.exception(
                "Не удалось создать тему «%s» — дай боту право «Управление темами»", name
            )
    web_runner = await start_webapp(bot)
    await set_app_menu_button(bot)
    print("Бот успешно запущен!")
    cleanup_task = asyncio.create_task(cleanup_loop(bot))
    try:
        await dp.start_polling(bot)
    finally:
        cleanup_task.cancel()
        if web_runner:
            await web_runner.cleanup()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    asyncio.run(main())
