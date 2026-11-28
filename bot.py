import asyncio
import html
import json
import logging
import os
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

REVIEWS_URL = "https://t.me/CortexEdits"
SUPPORT_USERNAME = "@sliy100"

# Тексты, которые удобно править
MSG_NOT_TAKEN = "Сначала возьми заказ — нажми «🙋 Взять заказ», потом пиши клиенту."
MSG_OTHER_DEV = "⚠️ Заказ закреплён за другим исполнителем."
CHANNEL_URL = "https://t.me/CortexEdits_off"  # наш канал с новостями и обновлениями
PRIVATE_CHANNEL_TEXT = "🔒 Приватный канал — в скором времени будет!"

# Требовать хотя бы 1 видео/фото в заявке (False — можно отправить только текст)
REQUIRE_MEDIA = True

# Кнопки, которые видит клиент под строкой ввода при загрузке исходников
BTN_DONE = "✅ Готово — отправить заказ"
BTN_CANCEL = "✖ Отменить"

# Сколько секунд ждать, собирая дополнительные файлы клиента уже после создания заказа
FOLLOWUP_DELAY = 5.0
# Через сколько секунд после последнего файла обновлять счётчик в карточке загрузки
SESSION_COUNT_DELAY = 2.0
# Лимит Telegram на размер одного альбома
ALBUM_SIZE = 10
# Сколько прошлых заказов показывать в «Мои заказы»
MAX_HISTORY = 5

# Служебные темы в рабочей группе (бот создаёт их сам при запуске)
HISTORY_TOPIC_NAME = "📜 История заказов"
NOTES_TOPIC_NAME = "📝 Заметки"
REQUISITES_TOPIC_NAME = "💳 Реквизиты"

# --- Защита ---
MAX_DRAFT_ITEMS = 80  # максимум сообщений в одной заявке
MAX_FOLLOWUP_ITEMS = 60  # максимум файлов за одну пачку после создания заказа
DRAFT_TTL = 6 * 3600  # через сколько секунд забытая заявка удаляется из памяти
MAX_REQUISITES_LEN = 800  # максимальная длина реквизитов
# Типы файлов, которые бот не принимает от клиентов (исполняемые/опасные)
BLOCKED_EXT = (
    ".exe", ".msi", ".bat", ".cmd", ".com", ".scr", ".pif", ".js", ".jse",
    ".vbs", ".vbe", ".wsf", ".ps1", ".jar", ".apk", ".lnk", ".dll", ".sh",
    ".reg", ".hta", ".cpl",
)
# Анти-флуд: (сколько событий, за сколько секунд), затем блок на BLOCK_SECONDS
MSG_LIMIT = (30, 10)
CB_LIMIT = (12, 5)
BLOCK_SECONDS = 60
ORDER_COOLDOWN = 60  # пауза между созданием заказов одним клиентом (защита от спама темами)

# Файл, где хранятся заказы (чтобы они не терялись при перезапуске бота)
STATE_FILE = os.getenv("STATE_FILE", "bot_state.json")

TZ = timezone(timedelta(hours=3))  # время в «Моих заказах» — по Москве

TOTAL_STEPS = 5
STEP_NAMES = {
    1: "Заявка отправлена",
    2: "Заказ взят в работу",
    3: "Превью готово",
    4: "Оплата получена",
    5: "Заказ выдан",
}

# Короткие названия шагов для исполнителей
SHORT_STEPS = {1: "Новый заказ", 2: "В работе", 3: "Ждём оплату", 4: "Оплачен", 5: "Выдан"}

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
service_topics = {}  # {"history": thread_id, "notes": thread_id} — служебные темы

router = Router()
_create_lock = None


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


def save_state():
    data = {
        "counter": counters["order"],
        "orders": {str(no): order for no, order in orders.items()},
        "requisites": {str(k): v for k, v in dev_requisites.items()},
        "service_topics": service_topics,
    }
    tmp_path = STATE_FILE + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp_path, STATE_FILE)
        try:
            os.chmod(STATE_FILE, 0o600)  # файл читает только владелец
        except OSError:
            pass
    except OSError:
        logging.exception("Не удалось сохранить состояние в %s", STATE_FILE)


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
    for k, v in (data.get("service_topics") or {}).items():
        try:
            service_topics[str(k)] = int(v)
        except (TypeError, ValueError):
            pass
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


def is_blocked_file(m) -> bool:
    """Опасные файлы (exe, bat, apk и т.п.) от клиентов не принимаем."""
    d = m.document
    return bool(d and d.file_name and d.file_name.lower().endswith(BLOCKED_EXT))


def valid_price(price: str) -> bool:
    return price in VIDEO_FILES


def is_file_message(m) -> bool:
    return bool(m.photo or m.video or m.document)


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


# ===================== ТЕКСТЫ И КЛАВИАТУРЫ: КЛИЕНТ =====================


def main_menu_text(user_id: int) -> str:
    text = (
        "🖤 <b>CORTEX EDITS</b>\n"
        "<i>Стильные эдиты для твоей техники</i>\n\n"
        "🚲 BMX и МТБ  ·  🛴 Самокаты  ·  🏍 Мото и питбайки\n\n"
        "Выбирай раздел 👇"
    )
    order_no = user_active.get(user_id)
    if order_no:
        order = orders[order_no]
        text += (
            f"\n\n📦 <b>Твой заказ №{order['no']}</b>\n"
            f"{progress_bar(order['stage'])}  Шаг {order['stage']} из {TOTAL_STEPS}"
            f" · {STEP_NAMES[order['stage']]}"
        )
    return text


def main_menu_kb(user_id: int):
    orders_label = "📦 Мои заказы"
    if user_id in user_active:
        orders_label += " • 1"
    return kb([
        [btn("🎬 Заказать эдит", "menu_order", style="primary")],
        [
            btn(orders_label, "menu_orders"),
            btn("🛠 Поддержка", "menu_profile"),
        ],
        [btn("⭐ Отзывы и работы", url=REVIEWS_URL)],
        [btn("🔒 Приватный канал", "menu_private")],
    ])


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
        1: (
            "Заявка отправлена — скоро возьмём в работу.\nУточнения можно писать прямо сюда."
            "\n\n📢 Новости, обновления и изменения — в нашем канале 👇"
        ),
        2: "Делаем твой эдит 🎬\nВопросы и уточнения пиши сюда.",
        3: (
            "Превью выше 👆\nНравится — оплати по реквизитам ниже ⬇️ и нажми"
            " «Я оплатил(а)».\nНет реквизитов? Нажми «Как оплатить?»."
        ),
        4: "Оплата получена ✅\nГотовим файл — пришлём сюда.",
        5: "🎉 <b>Готово!</b> Эдит выше 👆\nСпасибо, что выбрал CortexEdits 🖤",
    }
    return (
        f"📦 <b>Заказ №{order['no']}</b> · {esc(str(order['price']))} ₽\n"
        f"{progress_bar(stage)}  Шаг {stage} из {TOTAL_STEPS} · {STEP_NAMES[stage]}\n\n"
        f"<blockquote>{descriptions[stage]}</blockquote>"
    )


def client_status_kb(order):
    no, stage = order["no"], order["stage"]
    rows = []
    if order["status"] == "active" and stage == 3 and not order.get("pay_msg_id"):
        rows.append([btn("💳 Как оплатить?", f"c_req_{no}", style="success")])
    if stage in (1, 5):
        rows.append([btn("📢 Наш канал", url=CHANNEL_URL, style="primary")])
    if order["status"] == "active" and stage <= 3:
        rows.append([btn("❌ Отменить заказ", f"c_cancel_{no}", style="danger")])
    if stage == 5:
        rows.append([btn("⭐ Отзывы и работы", url=REVIEWS_URL)])
        rows.append([btn("🎬 Заказать ещё", "menu_order", style="primary")])
    rows.append([
        btn("📦 Мои заказы", "menu_orders"),
        btn("🏠 Главное меню", "menu_home"),
    ])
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
    else:
        lines.append("Активных заказов нет.")
        rows.append([btn("🎬 Заказать эдит", "menu_order", style="primary")])

    history = sorted(
        (
            o
            for o in orders.values()
            if o["user_id"] == user_id and o["status"] != "active"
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


# ===================== КЛИЕНТ: МЕНЮ И ОФОРМЛЕНИЕ =====================


@router.message(Command("start"), F.chat.type == "private")
async def cmd_start(message: Message, bot: Bot):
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
        "🛠 <b>Поддержка</b>\n\n"
        "Вопросы, идеи или нашёл ошибку — пиши:\n"
        f"👉 {esc(SUPPORT_USERNAME)}"
    )
    await bot.send_message(
        callback.from_user.id, text, reply_markup=back_to_menu_kb(), parse_mode="HTML"
    )
    await leave_screen(callback)


@router.callback_query(F.data == "menu_orders")
async def cb_menu_orders(callback: CallbackQuery, bot: Bot):
    await callback.answer()
    text, markup = orders_screen(callback.from_user.id)
    await bot.send_message(
        callback.from_user.id, text, reply_markup=markup, parse_mode="HTML"
    )
    await leave_screen(callback)


async def show_has_active_order(bot: Bot, user_id: int):
    order = orders[user_active[user_id]]
    await bot.send_message(
        user_id,
        f"📦 <b>У тебя уже есть заказ №{order['no']}</b>\n"
        "<i>Новый можно оформить, когда он будет выдан или отменён.</i>",
        reply_markup=kb([
            [btn("📦 Мои заказы", "menu_orders", style="primary")],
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
        [btn("🎥 Как правильно снимать", f"how_{price}", style="primary")],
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
        f"🎬 <b>Эдит за {esc(price)} ₽</b>\n\n"
        "<blockquote>1️⃣ Скидываешь исходники\n"
        "2️⃣ Мы показываем превью\n"
        "3️⃣ Оплачиваешь — получаешь готовый файл</blockquote>"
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
        f"🎥 <b>Как снимать · {esc(price)} ₽</b>\n"
        "<i>Пример выше 👆</i>\n\n"
        "<blockquote>▪️ Ракурсы как на примере\n"
        "▪️ 15 кадров по 4 секунды\n"
        "▪️ Видео лучше слать файлом — без потери качества</blockquote>"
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
            f"{caption}\n\n⚠️ <i>(Видео-пример временно недоступен)</i>",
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
        "📥 <b>Скидывай исходники</b>\n\n"
        "Видео, фото, музыку и пожелания — всё сюда.\n"
        "Когда закончишь — нажми «Готово».\n\n"
        "💡 <i>Видео лучше файлом — без потери качества</i>"
    )
    await bot.send_message(
        user_id, text, reply_markup=upload_reply_kb(), parse_mode="HTML"
    )
    await leave_screen(callback)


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
            "Не вижу активной заявки 🤔 Нажми «Главное меню» → «Заказать эдит».",
            reply_markup=back_to_menu_kb(),
        )
        return

    messages = draft["messages"]
    if not messages:
        await message.answer(
            "🫥 Пока пусто — я ничего не получил.\nСкинь видео или фото, а"
            f" потом снова жми «{BTN_DONE}»."
        )
        return

    media_count, text_count, wishes = analyze_draft(messages)
    if REQUIRE_MEDIA and media_count == 0:
        await message.answer(
            "📝 Текст получил, но исходников пока нет.\nДобавь хотя бы одно"
            " видео или фото и жми «Готово» ещё раз."
        )
        return

    if draft.get("summary_id"):
        try:
            await bot.delete_message(user_id, draft["summary_id"])
        except Exception:
            pass

    text = (
        "🔎 <b>Проверь заявку</b>\n\n"
        f"🎞 Файлов: <b>{media_count}</b>  ·  💰 Тариф: <b>{esc(str(draft['price']))} ₽</b>\n\n"
        f"📝 <b>Пожелания</b>\n{format_wishes(wishes)}\n\n"
        "<i>Чего-то не хватает? Пришли ещё и снова нажми «Готово».</i>"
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
    user_id = message.from_user.id
    draft = drafts.pop(user_id, None)
    if draft and draft.get("summary_id"):
        try:
            await bot.delete_message(user_id, draft["summary_id"])
        except Exception:
            pass

    await remove_reply_kb(bot, user_id)
    await bot.send_message(
        user_id,
        "✖ <b>Заявка отменена</b>\n<i>Ничего не отправлено.</i>",
        reply_markup=kb([
            [btn("🎬 Выбрать тариф", "menu_order", style="primary")],
            [btn("🏠 Главное меню", "menu_home")],
        ]),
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


# Подтверждение: создаём заказ и отправляем материалы
@router.callback_query(F.data == "draft_send")
async def cb_draft_send(callback: CallbackQuery, bot: Bot):
    user_id = callback.from_user.id
    if user_id in user_active:
        await callback.answer("У тебя уже есть активный заказ", show_alert=True)
        return
    wait = ORDER_COOLDOWN - (time.monotonic() - last_order_ts.get(user_id, -1e9))
    if wait > 0:
        await callback.answer(
            f"Подожди {int(wait) + 1} сек. и нажми ещё раз", show_alert=True
        )
        return
    draft = drafts.pop(user_id, None)
    if not draft:
        await callback.answer("Заявка уже отправлена или устарела", show_alert=True)
        return
    last_order_ts[user_id] = time.monotonic()
    await callback.answer("Отправляю…")

    try:
        await callback.message.edit_text("⏳ Отправляю заказ команде…", reply_markup=None)
    except Exception:
        pass
    await remove_reply_kb(bot, user_id)

    try:
        order = await create_order(bot, callback.from_user, draft["price"])
    except Exception:
        logging.exception("Ошибка создания заказа для %s", user_id)
        last_order_ts.pop(user_id, None)
        drafts[user_id] = draft
        await bot.send_message(
            user_id,
            "⚠️ Не получилось отправить заказ. Ничего не потеряно — нажми"
            f" «{BTN_DONE}» ещё раз чуть позже.",
            reply_markup=upload_reply_kb(),
        )
        return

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
    try:
        await callback.message.delete()
    except Exception:
        pass


# ===================== ЗАКАЗЫ: СОЗДАНИЕ И КАРТОЧКИ =====================


def next_step_text(order) -> str:
    """Что делать сейчас. Статус реквизитов показываем только если они не отправлены —
    об успешной отправке сообщает отдельная пометка сверху, дублей нет."""
    stage = order["stage"]
    if order["status"] != "active":
        return "🗑 Тему можно удалить"
    if order["dev_id"] is None:
        return "👉 Возьми заказ"
    if stage <= 2:
        return "👉 Сделай превью и отправь клиенту"
    if stage == 3:
        text = "👉 Когда деньги придут — нажми «💰 Оплата получена»"
        if not order.get("pay_msg_id"):
            text = "⚠️ Реквизиты клиенту ещё не отправлены\n" + text
        return text
    return "👉 Отправь клиенту готовый файл"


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
    return "\n".join(lines)


def topic_kb(order):
    no, stage = order["no"], order["stage"]
    if order["status"] != "active":
        return kb([[btn("🗑 Удалить тему", f"d_close_{no}", style="danger")]])

    rows = []
    if order["dev_id"] is None:
        rows.append([btn("🙋 Взять заказ", f"d_take_{no}", style="success")])
    else:
        if stage <= 2:
            rows.append([btn("🎬 Отправить превью", f"d_preview_{no}", style="primary")])
        elif stage == 3:
            sent = bool(order.get("pay_msg_id"))
            paid = btn("💰 Оплата получена", f"d_paid_{no}", style="success")
            req_row = [
                btn(
                    "💳 Реквизиты ещё раз" if sent else "💳 Реквизиты",
                    f"d_req_{no}",
                    style=None if sent else "primary",
                )
            ]
            if dev_requisites.get(order["dev_id"]):
                req_row.append(btn("✏️ Изменить", f"d_reqnew_{no}"))
            if sent:
                rows += [[paid], req_row]
            else:
                rows += [req_row, [paid]]
            rows.append([btn("🎬 Другое превью", f"d_preview_{no}")])
        else:
            rows.append([btn("📦 Отправить файл клиенту", f"d_final_{no}", style="success")])
        rows.append([
            btn("🔁 Передать", f"d_xfer_{no}"),
            btn("❌ Закрыть", f"d_close_{no}", style="danger"),
        ])
    if order["dev_id"] is None:
        rows.append([btn("❌ Закрыть", f"d_close_{no}", style="danger")])
    return kb(rows)


async def refresh_topic_card(bot: Bot, order):
    """Обновляет карточку заказа в теме (или создаёт заново, если её нет)."""
    text = build_topic_text(order)
    markup = None  # кнопки живут в нижнем сообщении-пульте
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


async def delete_panel(bot: Bot, order):
    mid = order.pop("panel_msg_id", None)
    if mid:
        try:
            await bot.delete_message(WORK_GROUP_ID, mid)
        except Exception:
            pass


async def send_panel(bot: Bot, order, note: str = ""):
    """«Пульт» внизу темы: старый удаляется, новое сообщение с подсказкой и
    кнопками текущего шага всегда оказывается последним — листать вверх не надо."""
    await delete_panel(bot, order)
    stage = order["stage"]
    head = f"{progress_bar(stage)} {stage}/{TOTAL_STEPS} · {SHORT_STEPS[stage]}"
    parts = [note, head, next_step_text(order)] if note else [head, next_step_text(order)]
    text = "\n".join(parts)
    try:
        sent = await tg_call(
            bot.send_message,
            chat_id=WORK_GROUP_ID,
            message_thread_id=order["thread_id"],
            text=text[:4096],
            reply_markup=topic_kb(order),
            parse_mode="HTML",
        )
        order["panel_msg_id"] = sent.message_id
        save_state()
    except Exception:
        logging.exception("Не удалось отправить пульт (заказ №%s)", order["no"])


async def create_order(bot: Bot, user, price) -> dict:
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
    await bot.send_message(user_id, "✅ Файлы переданы команде.")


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
                "Не вижу активного заказа 🤔\nНажми «Главное меню» → «Заказать"
                " эдит», чтобы оформить заказ.",
                reply_markup=back_to_menu_kb(),
            )
        return

    # Обычный текст пересылаем сразу, файлы собираем в альбомы
    if not is_file_message(message) and not batcher.busy(user_id):
        try:
            await tg_call(
                message.copy_to,
                chat_id=WORK_GROUP_ID,
                message_thread_id=order["thread_id"],
            )
        except Exception:
            logging.exception("Не удалось переслать сообщение клиента %s", user_id)
        return

    if is_blocked_file(message):
        await message.reply("⛔ Такие файлы бот не принимает (безопасность).")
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
    if order["stage"] >= 4:
        await callback.answer(
            "После оплаты заказ отменить нельзя — напиши исполнителю в этом чате.",
            show_alert=True,
        )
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
    if order["stage"] >= 4:
        await callback.answer("После оплаты заказ отменить нельзя.", show_alert=True)
        return

    finish_order(order, "cancelled")
    await callback.answer("Заказ отменён")
    await log_history(bot, order, "отменён клиентом")

    for msg_id in {
        order.get("status_msg_id"),
        order.get("pay_msg_id"),
        callback.message.message_id,
    }:
        if msg_id:
            try:
                await bot.delete_message(callback.from_user.id, msg_id)
            except Exception:
                pass
    await bot.send_message(
        callback.from_user.id,
        f"✖ <b>Заказ №{order['no']} отменён</b>\nСпасибо, что заглянул. Будем"
        " рады видеть тебя снова 🖤",
        reply_markup=kb([
            [btn("🎬 Заказать эдит", "menu_order", style="primary")],
            [btn("🏠 Главное меню", "menu_home")],
        ]),
        parse_mode="HTML",
    )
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
    if order.get("pay_msg_id"):
        await callback.answer("Реквизиты уже отправлены — они ниже ⬇️", show_alert=True)
        return
    if not ping_allowed("req", order["no"]):
        await callback.answer("Исполнитель уже получил запрос — реквизиты скоро придут.")
        return
    saved = dev_requisites.get(order["dev_id"]) if order["dev_id"] else None
    if saved:
        await callback.answer("Отправляю реквизиты…")
        ok = await send_requisites(bot, order, saved)
        if ok:
            await refresh_topic_card(bot, order)
            await send_panel(bot, order, note="💳 Клиент запросил реквизиты — отправлены")
            return
    await send_panel(
        bot,
        order,
        note=f"💳 {who_text(order)}, клиент просит реквизиты",
    )
    await callback.answer(
        "✅ Попросил исполнителя прислать реквизиты — они придут сюда.",
        show_alert=True,
    )


@router.callback_query(F.data.startswith("c_paid_"))
async def c_paid(callback: CallbackQuery, bot: Bot):
    order = get_client_order(callback, int(callback.data.split("_")[2]))
    if not order or order["stage"] != 3:
        await callback.answer("Сейчас оплата не требуется", show_alert=True)
        return
    if not ping_allowed("paid", order["no"]):
        await callback.answer("Исполнитель уже получил сообщение — он проверит оплату.")
        return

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
    await callback.answer(
        "✅ Передал исполнителю — он проверит оплату и вернётся к тебе.",
        show_alert=True,
    )


@router.callback_query(F.data.startswith("c_wait_"))
async def c_wait(callback: CallbackQuery):
    await callback.answer("Исполнитель уже проверяет оплату — скоро напишет 🖤", show_alert=True)


# ===================== РАЗРАБОТЧИКИ: КНОПКИ ЗАКАЗА =====================


async def dev_guard(callback: CallbackQuery, no: int):
    """Проверяет, что кнопку нажал разработчик и заказ существует."""
    dev_id = callback.from_user.id
    if dev_id not in DEV_IDS:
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
    if order["status"] != "active":
        await callback.answer("Заказ уже завершён", show_alert=True)
        return
    if order["dev_id"] is not None:
        await callback.answer(
            "⚠️ Заказ уже занят другим исполнителем", show_alert=True
        )
        return

    dev = callback.from_user
    order["dev_id"] = dev.id
    order["dev_name"] = dev.full_name
    advance = order["stage"] == 1
    if advance:
        order["stage"] = 2
    order["updated"] = now_ts()
    save_state()

    await callback.answer("Заказ взят ✅")
    await refresh_topic_card(bot, order)
    await send_panel(
        bot, order, note=f"🙋 Взял: {mention(dev.id, dev.full_name)}"
    )
    await log_history(bot, order, f"взят · {esc(dev.full_name)}")
    if advance:
        await safe_push_client_status(bot, order)


# --- загрузка превью / готового заказа ---


def session_text(kind: str, count: int, dev_id=None) -> str:
    if kind == "preview":
        return (
            "🎬 Пришли видео превью и нажми «Отправить»\n"
            f"📎 Файлов: <b>{count}</b>\n"
            "<i># в начале сообщения — заметка, клиенту не уйдёт</i>"
        )
    if kind == "final":
        return (
            "📦 Пришли готовый файл (лучше документом) и нажми «Отправить»\n"
            f"📎 Файлов: <b>{count}</b>\n"
            "<i># в начале сообщения — заметка, клиенту не уйдёт</i>"
        )
    return (
        "💳 Пришли реквизиты одним сообщением — отправлю клиенту и сохраню.\n"
        "<i>Постоянные реквизиты можно хранить в теме «💳 Реквизиты».</i>"
    )


def session_kb(kind: str, no: int):
    cancel = btn("✖ Отмена", f"d_sessno_{no}", style="danger")
    if kind == "req":
        return kb([[cancel]])
    return kb([[btn("✅ Отправить", f"d_send_{no}", style="success"), cancel]])


async def start_dev_session(bot: Bot, order, kind: str, dev_id: int):
    thread_id = order["thread_id"]
    old = dev_sessions.pop(thread_id, None)
    if old and old.get("prompt_id"):
        try:
            await bot.delete_message(WORK_GROUP_ID, old["prompt_id"])
        except Exception:
            pass
    session_batcher.drop(thread_id)
    await delete_panel(bot, order)  # внизу темы остаётся только окно загрузки

    sent = await tg_call(
        bot.send_message,
        chat_id=WORK_GROUP_ID,
        message_thread_id=thread_id,
        text=session_text(kind, 0, dev_id),
        reply_markup=session_kb(kind, order["no"]),
        parse_mode="HTML",
    )
    dev_sessions[thread_id] = {
        "kind": kind,
        "dev_id": dev_id,
        "order_no": order["no"],
        "messages": [],
        "prompt_id": sent.message_id,
    }


async def flush_session_count(bot: Bot, thread_id: int, messages: list):
    """Обновляет счётчик принятых файлов в карточке загрузки."""
    session = dev_sessions.get(thread_id)
    if not session:
        return
    try:
        await bot.edit_message_text(
            chat_id=WORK_GROUP_ID,
            message_id=session["prompt_id"],
            text=session_text(session["kind"], len(session["messages"]), session["dev_id"]),
            reply_markup=session_kb(session["kind"], session["order_no"]),
            parse_mode="HTML",
        )
    except Exception:
        pass


session_batcher = Batcher(flush_session_count)


async def send_requisites(bot: Bot, order, text: str) -> bool:
    """Отдельное сообщение клиенту с реквизитами и кнопкой «Я оплатил(а)»."""
    user_id = order["user_id"]
    msg = (
        f"💳 <b>Оплата заказа №{order['no']}</b>\n"
        f"Сумма: <b>{esc(str(order['price']))} ₽</b>\n\n"
        f"<code>{esc(text)}</code>\n"
        "<i>Нажми на реквизиты — они скопируются</i>\n\n"
        "После перевода нажми кнопку ниже 👇"
    )
    old = order.get("pay_msg_id")
    try:
        sent = await tg_call(
            bot.send_message,
            chat_id=user_id,
            text=msg,
            reply_markup=kb([[btn("💳 Я оплатил(а)", f"c_paid_{order['no']}", style="success")]]),
            parse_mode="HTML",
        )
    except Exception:
        logging.exception("Не удалось отправить реквизиты клиенту (заказ №%s)", order["no"])
        return False
    order["pay_msg_id"] = sent.message_id
    save_state()
    if old:
        try:
            await bot.delete_message(user_id, old)
        except Exception:
            pass
    # Кнопка «Как оплатить?» в статусе больше не нужна
    status_id = order.get("status_msg_id")
    if status_id:
        try:
            await bot.edit_message_reply_markup(
                chat_id=user_id, message_id=status_id, reply_markup=client_status_kb(order)
            )
        except Exception:
            pass
    return True


@router.callback_query(F.data.startswith("d_preview_"))
async def d_preview(callback: CallbackQuery, bot: Bot):
    order = await dev_guard_assignee(callback, int(callback.data.split("_")[2]))
    if not order:
        return
    if order["stage"] not in (2, 3):
        await callback.answer("Превью сейчас отправить нельзя", show_alert=True)
        return
    await callback.answer()
    await start_dev_session(bot, order, "preview", callback.from_user.id)


@router.callback_query(F.data.startswith("d_final_"))
async def d_final(callback: CallbackQuery, bot: Bot):
    order = await dev_guard_assignee(callback, int(callback.data.split("_")[2]))
    if not order:
        return
    if order["stage"] != 4:
        await callback.answer(
            "Готовый заказ можно отправить только после оплаты", show_alert=True
        )
        return
    await callback.answer()
    await start_dev_session(bot, order, "final", callback.from_user.id)


@router.callback_query(F.data.startswith("d_req_"))
async def d_requisites(callback: CallbackQuery, bot: Bot):
    order = await dev_guard_assignee(callback, int(callback.data.split("_")[2]))
    if not order:
        return
    if order["stage"] != 3:
        await callback.answer("Реквизиты отправляются после превью", show_alert=True)
        return
    dev_id = callback.from_user.id
    text = dev_requisites.get(dev_id)
    if not text:
        await callback.answer()
        await start_dev_session(bot, order, "req", dev_id)
        return
    await callback.answer("Отправляю реквизиты…")
    ok = await send_requisites(bot, order, text)
    await refresh_topic_card(bot, order)
    await send_panel(
        bot,
        order,
        note="✅ Реквизиты отправлены" if ok else "⚠️ Реквизиты не отправились",
    )


@router.callback_query(F.data.startswith("d_reqnew_"))
async def d_requisites_new(callback: CallbackQuery, bot: Bot):
    order = await dev_guard_assignee(callback, int(callback.data.split("_")[2]))
    if not order:
        return
    if order["stage"] != 3:
        await callback.answer("Реквизиты отправляются после превью", show_alert=True)
        return
    await callback.answer()
    await start_dev_session(bot, order, "req", callback.from_user.id)


@router.callback_query(F.data.startswith("d_sessno_"))
async def d_session_cancel(callback: CallbackQuery, bot: Bot):
    order = await dev_guard(callback, int(callback.data.split("_")[2]))
    if not order:
        return
    session = dev_sessions.get(order["thread_id"])
    if session and session["dev_id"] != callback.from_user.id:
        await callback.answer("Это не твоя загрузка", show_alert=True)
        return
    dev_sessions.pop(order["thread_id"], None)
    session_batcher.drop(order["thread_id"])
    await callback.answer("Отменено")
    try:
        await callback.message.delete()
    except Exception:
        pass
    if order["status"] == "active":
        await send_panel(bot, order, note="↩️ Отменено.")


@router.callback_query(F.data.startswith("d_send_"))
async def d_send_to_client(callback: CallbackQuery, bot: Bot):
    order = await dev_guard_assignee(callback, int(callback.data.split("_")[2]))
    if not order:
        return
    thread_id = order["thread_id"]
    session = dev_sessions.get(thread_id)
    if (
        not session
        or session["dev_id"] != callback.from_user.id
        or session["kind"] not in ("preview", "final")
    ):
        await callback.answer("Загрузка не найдена — нажми кнопку заново", show_alert=True)
        return
    kind = session["kind"]
    if (kind == "preview" and order["stage"] not in (2, 3)) or (
        kind == "final" and order["stage"] != 4
    ):
        await callback.answer("Этот шаг уже неактуален — нажми кнопку заново", show_alert=True)
        dev_sessions.pop(thread_id, None)
        return
    if not session["messages"]:
        await callback.answer("Сначала пришли файл в эту тему", show_alert=True)
        return

    dev_sessions.pop(thread_id, None)
    session_batcher.drop(thread_id)
    await callback.answer("Отправляю клиенту…")

    prev_stage = order["stage"]
    old_pay = order.get("pay_msg_id")
    order["stage"] = 3 if kind == "preview" else 5
    if kind == "preview":
        order["pay_msg_id"] = None  # под новым превью реквизиты отправляются заново

    ok = await safe_push_client_status(bot, order, media=session["messages"])
    if not ok:
        order["stage"] = prev_stage
        order["pay_msg_id"] = old_pay
        dev_sessions[thread_id] = session
        return

    order["updated"] = now_ts()
    # Окно загрузки удаляется — вместо него приходит новое чёткое сообщение
    try:
        await callback.message.delete()
    except Exception:
        pass

    if kind == "final":
        finish_order(order, "done")
        note = "✅ <b>Заказ выдан</b> 🎉"
    else:
        # Новое превью — старые реквизиты остались выше, шлём заново под превью
        if old_pay:
            try:
                await bot.delete_message(order["user_id"], old_pay)
            except Exception:
                pass
        saved = dev_requisites.get(callback.from_user.id)
        sent_req = await send_requisites(bot, order, saved) if saved else False
        note = "✅ <b>Превью отправлено</b>" + (" · 💳 реквизиты тоже" if sent_req else "")
    save_state()
    await refresh_topic_card(bot, order)
    await send_panel(bot, order, note=note)
    await log_history(bot, order, "выдан" if kind == "final" else "превью отправлено")


@router.callback_query(F.data.startswith("d_paid_"))
async def d_paid(callback: CallbackQuery, bot: Bot):
    order = await dev_guard_assignee(callback, int(callback.data.split("_")[2]))
    if not order:
        return
    if order["stage"] != 3:
        await callback.answer("Сначала отправь клиенту превью", show_alert=True)
        return

    order["stage"] = 4
    order["updated"] = now_ts()
    save_state()
    await callback.answer("Оплата отмечена ✅")
    await refresh_topic_card(bot, order)
    await safe_push_client_status(bot, order)
    await send_panel(
        bot,
        order,
        note="💰 <b>Оплата получена</b>",
    )
    await log_history(bot, order, "оплата получена")


# --- передача заказа другому разработчику ---


def can_transfer(order, dev_id: int) -> bool:
    return dev_id == order["dev_id"] or dev_id == OWNER_ID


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
    rows = []
    for dev_id in DEV_IDS:
        if dev_id == order["dev_id"]:
            continue
        name = await get_dev_name(bot, dev_id)
        rows.append([btn(f"👨‍💻 {name}", f"d_xferto_{order['no']}_{dev_id}")])
    rows.append([btn("🔓 Вернуть в общую очередь", f"d_xferq_{order['no']}")])
    rows.append([btn("↩️ Назад", f"d_xferback_{order['no']}")])
    try:
        await callback.message.edit_reply_markup(reply_markup=kb(rows))
    except Exception:
        pass


@router.callback_query(F.data.startswith("d_xferback_"))
async def d_transfer_back(callback: CallbackQuery):
    order = await dev_guard(callback, int(callback.data.split("_")[2]))
    if not order:
        return
    try:
        await callback.message.edit_reply_markup(reply_markup=topic_kb(order))
    except Exception:
        pass
    await callback.answer()


async def reset_dev_session(bot: Bot, order):
    """При передаче заказа незавершённая загрузка старого исполнителя сбрасывается."""
    session = dev_sessions.pop(order["thread_id"], None)
    session_batcher.drop(order["thread_id"])
    if session and session.get("prompt_id"):
        try:
            await bot.delete_message(WORK_GROUP_ID, session["prompt_id"])
        except Exception:
            pass


@router.callback_query(F.data.startswith("d_xferto_"))
async def d_transfer_to(callback: CallbackQuery, bot: Bot):
    parts = callback.data.split("_")
    order = await dev_guard(callback, int(parts[2]))
    if not order:
        return
    new_dev = int(parts[3])
    if order["status"] != "active" or order["dev_id"] is None:
        await callback.answer("Передавать можно только взятый заказ", show_alert=True)
        return
    if not can_transfer(order, callback.from_user.id):
        await callback.answer("⚠️ Заказ закреплён за другим исполнителем", show_alert=True)
        return
    if new_dev not in DEV_IDS or new_dev == order["dev_id"]:
        await callback.answer("Этому исполнителю передать нельзя", show_alert=True)
        return

    old_dev = order["dev_id"]
    old_name = order.get("dev_name") or await get_dev_name(bot, old_dev)
    new_name = await get_dev_name(bot, new_dev)

    order["dev_id"] = new_dev
    order["dev_name"] = new_name
    order["updated"] = now_ts()
    save_state()

    await callback.answer("Заказ передан")
    await reset_dev_session(bot, order)
    await refresh_topic_card(bot, order)
    await send_panel(
        bot,
        order,
        note=f"🔁 {mention(old_dev, old_name)} → {mention(new_dev, new_name)}",
    )
    await log_history(bot, order, f"передан: {esc(old_name)} → {esc(new_name)}")


@router.callback_query(F.data.startswith("d_xferq_"))
async def d_transfer_to_queue(callback: CallbackQuery, bot: Bot):
    order = await dev_guard(callback, int(callback.data.split("_")[2]))
    if not order:
        return
    if order["status"] != "active" or order["dev_id"] is None:
        await callback.answer("Заказ и так свободен", show_alert=True)
        return
    if not can_transfer(order, callback.from_user.id):
        await callback.answer("⚠️ Заказ закреплён за другим исполнителем", show_alert=True)
        return

    old_dev = order["dev_id"]
    old_name = order.get("dev_name") or await get_dev_name(bot, old_dev)
    order["dev_id"] = None
    order["dev_name"] = None
    regress = order["stage"] == 2  # клиент не должен думать, что над заказом кто-то работает
    if regress:
        order["stage"] = 1
    order["updated"] = now_ts()
    save_state()

    await callback.answer("Заказ возвращён в очередь")
    await reset_dev_session(bot, order)
    await refresh_topic_card(bot, order)
    await send_panel(bot, order, note=f"🔓 {mention(old_dev, old_name)} вернул заказ в очередь")
    await log_history(bot, order, f"в очередь · {esc(old_name)}")
    if regress:
        await safe_push_client_status(bot, order)


# --- закрытие заказа / удаление темы ---


@router.callback_query(F.data.startswith("d_close_"))
async def d_close_ask(callback: CallbackQuery):
    order = await dev_guard(callback, int(callback.data.split("_")[2]))
    if not order:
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

    was_active = order["status"] == "active"
    if was_active:
        finish_order(order, "cancelled")
        await log_history(
            bot, order, f"закрыт · {esc(callback.from_user.full_name)}"
        )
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

    await callback.answer("Заказ закрыт!")
    try:
        await bot.delete_forum_topic(
            chat_id=WORK_GROUP_ID, message_thread_id=order["thread_id"]
        )
    except Exception:
        logging.exception("Не удалось удалить тему заказа №%s", order["no"])


# ===================== РАЗРАБОТЧИКИ: СООБЩЕНИЯ В ТЕМЕ =====================


REQUISITES_INTRO = (
    "💳 <b>Реквизиты</b>\n\n"
    "Пришли сюда текст реквизитов (карта / СБП, имя, банк) — я сохраню их для тебя"
    " и буду отправлять клиентам сам. У каждого исполнителя свои.\n\n"
    "Чтобы заменить — просто пришли новые. Чтобы стереть — напиши «удалить»."
)


async def handle_requisites_topic(message: Message):
    """Тема «Реквизиты»: текст исполнителя сохраняется как его реквизиты."""
    uid = message.from_user.id
    if uid not in DEV_IDS:
        return
    text = (message.text or "").strip()
    if not text:
        await message.reply("Пришли реквизиты текстом.")
        return
    if text.startswith("/"):
        return
    if text.lower() in ("удалить", "стереть", "delete"):
        dev_requisites.pop(uid, None)
        save_state()
        await message.reply("🗑 Реквизиты удалены")
        return
    if len(text) > MAX_REQUISITES_LEN:
        await message.reply(f"Слишком длинно — до {MAX_REQUISITES_LEN} символов.")
        return
    dev_requisites[uid] = text
    save_state()
    await message.reply("✅ Реквизиты сохранены — буду отправлять их клиентам сам")


def find_order_by_thread(thread_id: int):
    no = thread_order.get(thread_id)
    if no:
        return orders[no]
    for order in orders.values():
        if order["thread_id"] == thread_id:
            return order
    return None


@router.message(F.chat.id == WORK_GROUP_ID, F.message_thread_id)
async def dev_to_client_chat(message: Message, bot: Bot):
    if message.from_user is None or message.from_user.is_bot:
        return

    thread_id = message.message_thread_id
    if thread_id == service_topics.get("requisites"):
        await handle_requisites_topic(message)
        return
    order = find_order_by_thread(thread_id)
    if not order:
        return

    if order["status"] != "active":
        await message.reply("⚠️ Заказ уже завершён — клиенту сообщения не уходят.")
        return

    dev_id = message.from_user.id

    # Идёт ввод реквизитов: ждём текст, сохраняем и отправляем клиенту отдельно
    session = dev_sessions.get(thread_id)
    if session and session["dev_id"] == dev_id and session["kind"] == "req":
        text = (message.text or "").strip()
        if not text or text.startswith("/"):
            await message.reply("Пришли реквизиты обычным текстом одним сообщением.")
            return
        if len(text) > MAX_REQUISITES_LEN:
            await message.reply(f"Слишком длинно — до {MAX_REQUISITES_LEN} символов.")
            return
        if order["stage"] != 3:
            dev_sessions.pop(thread_id, None)
            await message.reply("Сейчас реквизиты отправлять не нужно.")
            return
        dev_sessions.pop(thread_id, None)
        dev_requisites[dev_id] = text
        save_state()
        if session.get("prompt_id"):
            try:
                await bot.delete_message(WORK_GROUP_ID, session["prompt_id"])
            except Exception:
                pass
        ok = await send_requisites(bot, order, text)
        try:
            await message.delete()  # реквизиты не светим в теме
        except Exception:
            pass
        await refresh_topic_card(bot, order)
        await send_panel(
            bot,
            order,
            note=(
                "✅ Реквизиты отправлены и сохранены"
                if ok
                else "⚠️ Реквизиты не отправились"
            ),
        )
        return

    # Команды и заметки для своих (текст, начинающийся с #) клиенту не уходят
    if message.text and message.text.startswith(("/", "#")):
        return

    # Идёт загрузка превью/готового заказа: файлы собираем, а не пересылаем
    if session and session["dev_id"] == dev_id and session["kind"] != "req" and is_uploadable(message):
        session["messages"].append(message)
        session_batcher.add(thread_id, message, SESSION_COUNT_DELAY, bot)
        return

    assigned = order["dev_id"]
    if not assigned:
        await message.reply(MSG_NOT_TAKEN)
        return
    if assigned != dev_id:
        await message.reply(MSG_OTHER_DEV)
        return

    try:
        await tg_call(message.copy_to, order["user_id"])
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
        if user.id in DEV_IDS:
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


async def cleanup_loop():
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


async def main():
    migrated = load_state()
    bot = Bot(token=TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=True)
    if migrated:
        await restore_migrated(bot, migrated)
    for order in list(orders.values()):
        if order["status"] != "active":
            continue
        try:
            await refresh_topic_card(bot, order)  # убирает старые кнопки с карточки
            if not order.get("panel_msg_id"):
                await send_panel(bot, order)
        except Exception:
            logging.exception("Не удалось обновить тему заказа №%s", order["no"])
    for key, name in (
        ("history", HISTORY_TOPIC_NAME),
        ("requisites", REQUISITES_TOPIC_NAME),
        ("notes", NOTES_TOPIC_NAME),
    ):
        try:
            await ensure_service_topic(bot, key, name)
            if key == "requisites" and not service_topics.get("requisites_intro"):
                intro = await tg_call(
                    bot.send_message,
                    chat_id=WORK_GROUP_ID,
                    message_thread_id=service_topics["requisites"],
                    text=REQUISITES_INTRO,
                    parse_mode="HTML",
                )
                service_topics["requisites_intro"] = intro.message_id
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
    print("Бот успешно запущен!")
    cleanup_task = asyncio.create_task(cleanup_loop())
    try:
        await dp.start_polling(bot)
    finally:
        cleanup_task.cancel()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    asyncio.run(main())
