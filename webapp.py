"""Мини-приложение CortexEdits: веб-сервер и API.

Запускается самим bot.py в том же процессе, поэтому видит те же заказы.
`core` — это модуль bot.py (передаётся в start), отдельно этот файл не запускают.
"""

import asyncio
import hashlib
import hmac
import html
import io
import json
import logging
import os
import random
import re
import time
from datetime import datetime
from collections import deque
from urllib.parse import parse_qsl

from aiohttp import web

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INDEX_FILE = os.path.join(BASE_DIR, "web", "index.html")

INIT_DATA_TTL = 24 * 3600  # сколько действует вход из Telegram
API_LIMIT = (60, 10)  # запросов за столько секунд от одного пользователя

FORMATS = ("9:16", "16:9")
LENGTHS = ("до 30 сек", "30–60 сек", "60+ сек")
TOPICS = (
    "День рождения", "Путешествие", "Спорт", "Игры", "Питомцы", "Событие",
    "Для бизнеса", "Своя идея",
)
GUIDE_TARIFFS = ("50", "100", "150")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# цветные значки из текстов бота (звёзды ★☆ в отзывах оставляем)
_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2300-\u23ff\u2600-\u2604\u2607-\u27bf\u2b00-\u2bff\ufe0f\u20e3]")
MAX_PREVIEW_SIZE = 20 * 1024 * 1024  # больше бот скачать у Telegram не может
MAX_MESSAGE_LEN = 2000  # сообщение клиенту из приложения
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    # встраивать приложение в чужие сайты нельзя (Telegram Web — можно)
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline' https://telegram.org; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src https://fonts.gstatic.com; img-src 'self' data: blob:; media-src 'self' blob:; "
        "connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org"
    ),
    "Strict-Transport-Security": "max-age=31536000",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


def no_icons(lines) -> str:
    """Тексты бота начинаются с цветных значков — в чёрно-белом приложении они не нужны."""
    return "\n".join(re.sub(r"^[^\w<+]+\s", "", line) for line in lines)


def plain(text) -> str:
    """Текст бота → обычный текст для приложения: без HTML и цветных значков."""
    text = html.unescape(re.sub(r"<[^>]+>", "", str(text or "")))
    return re.sub(r"[ \t]{2,}", " ", _EMOJI_RE.sub("", text)).strip()


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


class TgUser:
    """Пользователь из подписанных данных Telegram (те же поля, что у aiogram User)."""

    def __init__(self, data: dict):
        self.id = int(data["id"])
        self.username = data.get("username")
        parts = (data.get("first_name"), data.get("last_name"))
        self.full_name = " ".join(p for p in parts if p) or "Без имени"


def check_init_data(init_data: str, token: str):
    """Проверяет подпись Telegram. Без неё нельзя понять, кто открыл приложение,
    — любой мог бы выдать себя за исполнителя. Возвращает TgUser или None."""
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
        received = pairs.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected.encode(), received.encode()):
            return None
        if time.time() - int(pairs["auth_date"]) > INIT_DATA_TTL:
            return None
        return TgUser(json.loads(pairs["user"]))
    except (KeyError, ValueError, TypeError):
        return None


def clean(value, limit: int) -> str:
    return _CONTROL_RE.sub("", str(value or "")).strip()[:limit]


def to_int(value, name: str = "число") -> int:
    try:
        number = int(str(value))
    except (TypeError, ValueError):
        raise ApiError(f"Неверное {name}") from None
    return number


def create_app(core, bot) -> web.Application:
    hits = {}  # {user_id: deque} — защита от спама запросами
    avatar_cache = {}  # {user_id: (когда, байты фото или None)}
    seen_keys = {}  # {(user_id, ключ): время} — защита от двойной отправки заявки
    promo_tries = {}  # {user_id: deque} — попытки ввода промокода (защита от перебора)
    avatar_hits = {}  # {user_id: deque} — лимит на загрузку фото авторов отзывов
    preview_cache = {}  # {file_id: (когда, байты)} — превью не качается из Telegram при каждом показе

    def ok(**data):
        return web.json_response({"ok": True, **data}, headers={"Cache-Control": "no-store"})

    def fail(message: str, status: int):
        return web.json_response(
            {"ok": False, "error": message}, status=status,
            headers={"Cache-Control": "no-store"},
        )

    # ---------- проверки доступа ----------

    def auth(request, limited: bool = True) -> TgUser:
        header = request.headers.get("Authorization", "")
        user = check_init_data(header[4:], core.TOKEN) if header.startswith("tma ") else None
        if user is None:
            raise ApiError("Открой приложение заново через бота (кнопка «Открыть приложение»)", 401)
        if user.id in core.banned and not core.is_dev_id(user.id):
            raise ApiError("Доступ закрыт", 403)
        if not limited:
            return user
        now = time.monotonic()
        if len(hits) > 5000:
            for uid in [u for u, q in hits.items() if not q or now - q[-1] > API_LIMIT[1]]:
                hits.pop(uid, None)
        queue = hits.setdefault(user.id, deque())
        queue.append(now)
        while queue and now - queue[0] > API_LIMIT[1]:
            queue.popleft()
        if len(queue) > API_LIMIT[0]:
            raise ApiError("Слишком много запросов, подожди немного", 429)
        return user

    def staff(request) -> TgUser:
        user = auth(request)
        if not core.is_staff(user):
            raise ApiError("Этот раздел только для команды", 403)
        return user

    def admin(request) -> TgUser:
        user = auth(request)
        if not core.is_admin(user):
            raise ApiError("Только для админа", 403)
        return user

    async def need_subscription(user):
        """Если клиент не подписан на канал — ответ с просьбой подписаться."""
        if await core.is_subscribed(bot, user.id):
            return None
        return web.json_response(
            {"ok": False, "need_subscribe": True, "channel_url": core.CHANNEL_URL,
             "error": "Подпишись на наш канал, потом отправь заказ"},
            status=403, headers={"Cache-Control": "no-store"},
        )

    async def body(request) -> dict:
        try:
            data = await request.json()
        except Exception:
            raise ApiError("Неверный запрос") from None
        if not isinstance(data, dict):
            raise ApiError("Неверный запрос")
        return data

    def get_order(request) -> dict:
        order = core.orders.get(to_int(request.match_info["no"], "номер заказа"))
        if not order:
            raise ApiError("Заказ не найден", 404)
        return order

    # ---------- страницы и видео ----------

    async def index(request):
        return web.FileResponse(INDEX_FILE, headers={"Cache-Control": "no-cache"})

    def video_path(tariff: str):
        """Те же видео, что бот шлёт по кнопке «Как правильно снимать»."""
        relative = core.VIDEO_FILES.get(tariff)
        if not relative:
            return None
        for path in (os.path.abspath(relative), os.path.join(BASE_DIR, relative)):
            if os.path.isfile(path):
                return path
        return None

    async def media(request):
        path = video_path(request.match_info["tariff"])
        if not path:
            raise web.HTTPNotFound()
        # FileResponse поддерживает перемотку (Range) — без неё iPhone не играет видео
        return web.FileResponse(path, headers={"Cache-Control": "public, max-age=3600"})

    # ---------- клиент ----------

    async def bootstrap(request):
        user = auth(request)
        if user.id not in core.known_users and len(core.known_users) < 100000:
            core.known_users.add(user.id)
            core.save_state()
        core.record_visit(user.id)
        if core.is_admin(user):
            role = "admin"
        elif core.is_staff(user):
            role = "dev"
        else:
            role = "client"
        guides = [
            {"tariff": t, "url": f"/media/{t}" if video_path(t) else ""}
            for t in GUIDE_TARIFFS
        ]
        return ok(
            role=role,
            channel_url=core.CHANNEL_URL,
            tiktok_url=core.TIKTOK_URL,
            ny_promo=core.ny_promo_info(),
            support_url=core.SUPPORT_URL,
            accepting_orders=core.accepting_orders(),
            news=core.news_items,
            guides=guides,
            active_order=core.user_active.get(user.id),
            pending_review=pending_review(user.id),
            free_count=sum(1 for o in core.orders.values()
                           if o["status"] == "active" and o.get("dev_id") is None)
            if core.is_staff(user) else 0,
        )

    def has_review(order) -> bool:
        no = order["no"]
        return bool(order.get("review")) or no in core.reviews or no in core.deleted_reviews

    def pending_review(user_id):
        """Последний завершённый заказ клиента без отзыва — по нему просим оценку на весь экран."""
        found = [o for o in core.orders.values()
                 if o["user_id"] == user_id and o["status"] == "done" and not has_review(o)]
        return max(found, key=lambda o: o["no"])["no"] if found else None

    def requisites_items(text) -> list:
        """Реквизиты построчно; copy — то, что копируется кнопкой."""
        items = []
        for line in core.requisites_lines(text) if text else []:
            code = re.search(r"<code>(.*?)</code>", line, re.S)
            items.append({
                "text": plain(line),
                "copy": html.unescape(code.group(1)) if code else "",
            })
        return items

    def draft_info(user_id):
        draft = core.drafts.get(user_id)
        if not draft:
            return None
        files = core.analyze_draft(draft["messages"])[0]
        return {
            "price": draft["price"],
            "files": files,
            "ready": bool(draft["messages"]) and (files > 0 or not core.REQUIRE_MEDIA),
            "brief": no_icons(core.app_lines(draft.get("app"))),
        }

    def client_order(order) -> dict:
        active = order["status"] == "active"
        stage = order["stage"]
        app = order.get("app") or {}
        if order["status"] == "done":
            label, step = "Завершён", 5
        elif order["status"] == "cancelled":
            by_team = order.get("cancelled_by") == "team"
            label, step = ("Закрыт командой" if by_team else "Отменён"), stage
        else:
            label, step = core.STEP_NAMES[stage], stage
        claimed = active and stage == 3 and bool(order.get("paid_claim"))
        requisites = []
        if active and stage == 3 and order.get("pay_msg_id"):
            requisites = requisites_items(order.get("pay_text"))
        hint = ""
        if order["status"] == "cancelled" and order.get("cancelled_by") == "team":
            hint = "Заказ закрыт командой. Всё, что мы отправили, осталось в чате с ботом. Нужна помощь — напиши в поддержку."
        elif active and stage == 1:
            hint = "Ждём, пока исполнитель возьмёт заказ. Уточнения — кнопка «Написать исполнителю»."
        elif active and stage == 2:
            hint = "Делаем эдит. Вопросы и уточнения — в чат с ботом."
            if order.get("due"):
                hint += f" Превью будет готово к {core.fmt_due(order['due'])}."
        elif claimed:
            hint = "Ты отметил(а) оплату — исполнитель проверяет перевод."
        elif active and stage == 3:
            hint = (
                "Посмотри превью ниже. Нравится — оплати по реквизитам и нажми «Я оплатил(а)»."
                if order.get("pay_msg_id")
                else "Посмотри превью ниже и запроси реквизиты."
            )
        elif active and stage == 4:
            hint = "Оплата получена. Готовим файл."
        elif active and stage == 5:
            hint = "Файл в чате с ботом. Нужны правки — напиши туда."
        meta = [x for x in (app.get("topic") or ("Про технику" if app else ""),
                            app.get("format"), app.get("length"),
                            f"промокод {order['promo']} −{order['discount']}%"
                            if order.get("promo") else "") if x]
        info = order.get("preview")
        show_preview = bool(info) and stage >= 3 and info.get("size", 0) <= MAX_PREVIEW_SIZE
        return {
            "id": order["no"],
            "price": order["price"],
            "pay_amount": core.pay_amount(order),
            "preview_url": (
                f"/api/orders/{order['no']}/preview?v="
                + hashlib.md5(info["file_id"].encode()).hexdigest()[:8]
                if show_preview else ""
            ),
            "preview_kind": info.get("kind", "") if show_preview else "",
            "can_contact": active,
            "meta_line": " · ".join(meta),
            "status_label": label,
            "step_index": step,
            "hint": hint,
            "wishes": app.get("wishes", ""),
            "app_data": app or None,
            "is_active": active,
            "requisites": requisites,
            "paid_claimed": claimed,
            "can_request_requisites": active and stage == 3 and not order.get("pay_msg_id"),
            "can_paid": active and stage == 3 and bool(order.get("pay_msg_id")) and not claimed,
            "can_complete": active and stage == 5,
            "can_cancel": active and core.client_cancel_error(order) is None,
            "is_completed": order["status"] == "done",
            "is_cancelled": order["status"] == "cancelled",
            "closed_by_team": order["status"] == "cancelled" and order.get("cancelled_by") == "team",
            "reviewed": has_review(order),
        }

    async def my_orders(request):
        user = auth(request)
        mine = sorted(
            (o for o in core.orders.values()
             if o["user_id"] == user.id and not o.get("hidden_client")),
            key=lambda o: o["no"], reverse=True,
        )[: core.MAX_HISTORY + 1]
        return ok(
            orders=[client_order(o) for o in mine],
            draft=draft_info(user.id),
        )

    async def draft_action(request):
        user = auth(request)
        action = str((await body(request)).get("action", ""))
        if action == "cancel":
            if user.id not in core.drafts:
                raise ApiError("Заявка уже отправлена или отменена", 409)
            await core.cancel_draft(bot, user.id)
            return ok(message="Заявка отменена")
        if action != "submit":
            raise ApiError("Неизвестное действие")
        blocked = await need_subscription(user)
        if blocked:
            return blocked
        draft, error = core.take_draft(user.id)
        if error:
            raise ApiError(error, 409)
        summary_id = draft.get("summary_id")
        order = await core.deliver_draft(bot, user, draft)
        if not order:
            raise ApiError("Не получилось отправить заказ. Файлы не потерялись — повтори чуть позже", 502)
        if summary_id:
            await core.safe_delete_msg(bot, user.id, summary_id)
        return ok(message=f"Заказ №{order['no']} отправлен команде")

    async def new_order(request):
        user = auth(request)
        data = await body(request)
        tariff = str(data.get("tariff", ""))
        if not core.valid_price(tariff):
            raise ApiError("Выбери тариф")
        if user.id in core.user_active or user.id in core.submitting:
            raise ApiError("У тебя уже есть активный заказ — новый можно после него", 409)
        if not core.is_dev_id(user.id) and core.cancels_today(user.id) >= core.MAX_CANCELS_PER_DAY:
            raise ApiError("Слишком много отменённых заказов за сутки — попробуй завтра", 429)
        if not core.accepting_orders() and not core.is_dev_id(user.id):
            raise ApiError("Приём заказов временно закрыт", 409)

        edit_type = "other" if data.get("edit_type") == "other" else "tech"
        topic = str(data.get("topic", "")) if edit_type == "other" else ""
        if edit_type == "other" and topic not in TOPICS:
            raise ApiError("Выбери тему для другого эдита")
        wishes = clean(data.get("wishes"), 700)
        if topic == "Своя идея" and not wishes:
            raise ApiError("Опиши свою идею в пожеланиях")
        promo, promo_error = core.promo_check(data.get("promo"), user.id)
        if promo_error:
            raise ApiError(promo_error)
        link = clean(data.get("ref_link"), 300)
        if link and not re.match(r"^https?://\S+$", link, re.IGNORECASE):
            raise ApiError("Проверь ссылку — она должна начинаться с https://")

        blocked = await need_subscription(user)
        if blocked:
            return blocked

        key = (user.id, clean(data.get("idempotency_key"), 64))
        now = time.monotonic()
        for old in [k for k, t in seen_keys.items() if now - t > 600]:
            seen_keys.pop(old, None)
        done_message = "Готово! Теперь скинь исходники в чат с ботом"
        if key[1] and key in seen_keys:
            return ok(message=done_message)
        if not core.ping_allowed("app_order", user.id, 5):
            raise ApiError("Подожди пару секунд и попробуй ещё раз", 429)

        brief = {
            "edit_type": edit_type, "topic": topic, "wishes": wishes, "ref_link": link,
            "promo": promo["code"] if promo else "",
        }
        try:
            await core.start_app_draft(bot, user.id, tariff, brief)
        except Exception:
            logging.exception("Не удалось начать заявку из приложения (%s)", user.id)
            raise ApiError("Бот не смог тебе написать. Открой чат с ботом, нажми /start и повтори") from None
        if key[1]:
            seen_keys[key] = now
        return ok(message=done_message)

    async def promo_check(request):
        user = auth(request)
        if not core.is_dev_id(user.id):
            now = time.monotonic()
            tries = promo_tries.setdefault(user.id, deque())
            while tries and now - tries[0] > 60:
                tries.popleft()
            if len(tries) >= 8:
                raise ApiError("Слишком много попыток — подожди минуту", 429)
            tries.append(now)
            if len(promo_tries) > 5000:
                promo_tries.clear()
        data = await body(request)
        tariff = str(data.get("tariff", ""))
        if not core.valid_price(tariff):
            raise ApiError("Выбери тариф")
        promo, error = core.promo_check(data.get("code"), user.id)
        if error:
            raise ApiError(error)
        if not promo:
            raise ApiError("Введи промокод")
        return ok(
            code=promo["code"], percent=promo["percent"],
            price=core.discounted(tariff, promo["percent"]),
        )

    async def contact(request):
        """Клиент жмёт «Написать исполнителю»: бот зовёт его писать в чат, дальше всё как обычно."""
        user = auth(request)
        order = get_order(request)
        if order["user_id"] != user.id or order["status"] != "active":
            raise ApiError("Заказ не найден", 404)
        if core.ping_allowed("app_contact", order["no"], 20):
            await bot.send_message(
                user.id,
                f"✍️ <b>Чат по заказу №{order['no']}</b>\n"
                "Напиши сюда сообщение — оно сразу уйдёт исполнителю, ответ придёт тоже сюда.",
                parse_mode="HTML",
            )
        return ok()

    async def preview(request):
        """Превью, которое исполнитель отправил клиенту: бот скачивает его у Telegram."""
        user = auth(request)
        order = get_order(request)
        mine = order["user_id"] == user.id
        if not mine and not (core.is_staff(user) and can_view(order, user)):
            raise ApiError("Превью не найдено", 404)
        info = order.get("preview")
        if not info:
            raise ApiError("Превью не найдено", 404)
        if info.get("size", 0) > MAX_PREVIEW_SIZE:
            raise ApiError("Превью слишком большое — оно в чате с ботом", 413)
        cached = preview_cache.get(info["file_id"])
        if cached and time.monotonic() - cached[0] < 900:
            payload = cached[1]
        else:
            payload = None
        try:
            if payload is None:
                tg_file = await bot.get_file(info["file_id"])
                buffer = io.BytesIO()
                await bot.download_file(tg_file.file_path, destination=buffer)
                payload = buffer.getvalue()
                if len(preview_cache) >= 4:
                    preview_cache.pop(min(preview_cache, key=lambda k: preview_cache[k][0]), None)
                preview_cache[info["file_id"]] = (time.monotonic(), payload)
        except Exception:
            logging.exception("Не удалось скачать превью заказа №%s", order["no"])
            raise ApiError("Не получилось загрузить превью — оно есть в чате с ботом", 502) from None
        mime = info.get("mime") or ""
        if not mime.startswith(("video/", "image/")) or mime == "image/svg+xml":
            raise ApiError("Это превью можно открыть только в чате с ботом", 415)
        return web.Response(
            body=payload, content_type=mime,
            headers={"Cache-Control": "private, max-age=600"},
        )

    async def order_action(request):
        user = auth(request)
        order = get_order(request)
        action = str((await body(request)).get("action", ""))
        if order["user_id"] != user.id:
            raise ApiError("Заказ не найден", 404)
        if order["status"] != "active":
            raise ApiError("Этот заказ уже закрыт", 409)
        if action == "cancel":
            error = await core.act_client_cancel(bot, order)
            if error:
                raise ApiError(plain(error), 409)
            return ok(message="Заказ отменён")
        if action == "requisites":
            if order["stage"] != 3:
                raise ApiError("Сейчас оплата не требуется", 409)
            text, _ = await core.act_client_requisites(bot, order)
            return ok(message=plain(text))
        if action == "paid":
            done, text = await core.act_client_paid(bot, order)
            if not done:
                raise ApiError(text, 409)
            return ok(message=plain(text))
        if action == "complete":
            error = await core.act_client_done(bot, order)
            if error:
                raise ApiError(error, 409)
            return ok(message="Заказ завершён")
        raise ApiError("Неизвестное действие")

    async def review(request):
        user = auth(request)
        order = get_order(request)
        data = await body(request)
        if order["user_id"] != user.id:
            raise ApiError("Заказ не найден", 404)
        if order["status"] != "done":
            raise ApiError("Оценить можно только завершённый заказ", 409)
        if has_review(order):
            raise ApiError("Отзыв уже отправлен", 409)
        stars = to_int(data.get("stars"), "оценка")
        if not 1 <= stars <= 5:
            raise ApiError("Выбери от 1 до 5 звёзд")
        comment = clean(data.get("comment"), 300)
        record = {
            "no": order["no"], "user_id": user.id, "stars": stars, "comment": comment,
            "ts": core.now_ts(), "name": clean(user.full_name, 40) or "Клиент",
            "username": clean(user.username or "", 40),
        }
        core.reviews[order["no"]] = record
        order["review"] = {"stars": stars, "comment": comment, "ts": record["ts"], "name": record["name"]}
        core.save_reviews()
        core.save_state()
        text = f"отзыв: {'★' * stars}{'☆' * (5 - stars)}"
        if comment:
            text += f" — {core.esc(comment)}"
        await core.log_history(bot, order, text)
        try:
            await core.suggest_review_post(bot, record)
        except Exception:
            logging.exception("Не удалось предложить отзыв для канала")
        try:
            await core.offer_tip(bot, order)
        except Exception:
            logging.exception("Не удалось предложить чаевые (заказ №%s)", order["no"])
        return ok(message="Спасибо за отзыв!")

    async def clear_my_history(request):
        """Клиент убирает у себя завершённые и отменённые заказы (отзывы остаются)."""
        user = auth(request)
        count = 0
        for o in core.orders.values():
            if o["user_id"] == user.id and o["status"] != "active" and not o.get("hidden_client"):
                o["hidden_client"] = True
                count += 1
        if count:
            core.save_state()
        return ok(message="История очищена" if count else "Очищать пока нечего", count=count)

    # ---------- отзывы ----------

    def shown_reviews() -> list:
        return sorted(core.reviews.values(), key=lambda r: r.get("ts") or 0, reverse=True)

    async def reviews_list(request):
        user = auth(request)
        offset = max(0, to_int(request.query.get("offset", 0), "сдвиг"))
        found = shown_reviews()
        is_adm = core.is_admin(user)
        items = []
        for r in found[offset: offset + 20]:
            items.append({
                "id": r["no"],
                "name": clean(r.get("name") or "Клиент", 40),
                "stars": min(5, max(1, int(r.get("stars", 5)))),
                "comment": r.get("comment", ""),
                "date": core.fmt_ts(r.get("ts")).split(" ")[0],
                "mine": r.get("user_id") == user.id,
                "can_delete": is_adm,
            })
        total = len(found)
        avg = round(sum(int(r.get("stars", 5)) for r in found) / total, 1) if total else 0
        dist = [sum(1 for r in found if int(r.get("stars", 5)) == n) for n in (5, 4, 3, 2, 1)]
        return ok(items=items, total=total, avg=avg, dist=dist, more=offset + 20 < total)

    async def review_avatar(request):
        """Фото профиля автора отзыва: бот берёт его у Telegram (если человек его не скрыл)."""
        user = auth(request, limited=False)  # карточки отзывов грузят много фото сразу — свой лимит
        now = time.monotonic()
        queue = avatar_hits.setdefault(user.id, deque())
        queue.append(now)
        while queue and now - queue[0] > 60:
            queue.popleft()
        if len(queue) > 150:
            raise ApiError("Слишком много запросов, подожди немного", 429)
        if len(avatar_hits) > 5000:
            avatar_hits.clear()
        rv = core.reviews.get(to_int(request.match_info["no"], "номер"))
        if not rv:
            raise ApiError("Нет фото", 404)
        uid = rv["user_id"]
        cached = avatar_cache.get(uid)
        if cached and time.monotonic() - cached[0] < 6 * 3600:
            data = cached[1]
        else:
            data = None
            try:
                photos = await bot.get_user_profile_photos(uid, limit=1)
                if photos.total_count and photos.photos:
                    sizes = photos.photos[0]
                    pick = sizes[min(1, len(sizes) - 1)]
                    tg_file = await bot.get_file(pick.file_id)
                    buffer = io.BytesIO()
                    await bot.download_file(tg_file.file_path, destination=buffer)
                    data = buffer.getvalue()
            except Exception:
                logging.warning("Не удалось получить фото для отзыва №%s", rv["no"])
            if len(avatar_cache) > 500:
                avatar_cache.clear()
            avatar_cache[uid] = (time.monotonic(), data)
        if not data:
            raise ApiError("Нет фото", 404)
        return web.Response(
            body=data, content_type="image/jpeg",
            headers={"Cache-Control": "private, max-age=3600"},
        )

    async def review_delete(request):
        admin(request)
        no = to_int(request.match_info["no"], "номер")
        if no not in core.reviews:
            raise ApiError("Отзыв не найден", 404)
        core.reviews.pop(no, None)
        core.deleted_reviews.add(no)
        core.save_reviews()
        return ok(message="Отзыв удалён")

    # ---------- команда ----------

    def is_boss(user) -> bool:
        return core.is_owner(user.id) or core.is_admin(user)

    def can_view(order, user) -> bool:
        """Подробности заказа: свободный — всей команде, занятый — исполнителю и владельцу."""
        if order.get("dev_id") == user.id or is_boss(user):
            return True
        return order["status"] == "active" and order.get("dev_id") is None

    def client_label(order) -> str:
        name = order.get("client_name") or "Клиент"
        if order.get("client_username"):
            name += f" @{order['client_username']}"
        return name

    def status_label(order) -> str:
        if order["status"] != "active":
            return core.STATUS_NAMES.get(order["status"], order["status"])
        return core.SHORT_STEPS[order["stage"]]

    def badges(order, user) -> list:
        """Что требует внимания."""
        if order["status"] != "active":
            return []
        found = []
        if order["stage"] == 3 and order.get("paid_claim"):
            found.append("Проверь оплату")
        if order.get("dev_id") and order.get("last_from") == "client":
            found.append("Клиент написал")
        session = core.dev_sessions.get(order["thread_id"])
        if session and session["dev_id"] == user.id:
            found.append("Идёт загрузка")
        return found

    def team_order(order, user) -> dict:
        free = order["status"] == "active" and order.get("dev_id") is None
        visible = can_view(order, user)
        who = "свободен" if free else (
            (order.get("dev_name") or str(order["dev_id"])) if order.get("dev_id") else "—"
        )
        return {
            "id": order["no"],
            "client_label": client_label(order),
            "price": order["price"],
            "status_label": f"{status_label(order)} · {who}",
            "app_summary": no_icons(core.app_lines(order.get("app"))) if visible else "",
            "badges": badges(order, user) if visible else [],
            "can_take": free and core.is_dev_id(user.id),
            "can_open": visible,
            "topic_url": core.topic_link(order["thread_id"]),
        }

    def order_actions(order, user) -> list:
        """Кнопки, доступные этому человеку прямо сейчас. Права всё равно проверяются
        ещё раз, когда кнопку нажимают."""
        if order["status"] != "active" or not core.is_dev_id(user.id):
            return []

        def item(key, label, style="", confirm=""):
            return {"id": key, "label": label, "style": style, "confirm": confirm}

        actions = []
        stage = order["stage"]
        session = core.dev_sessions.get(order["thread_id"])
        mine = order.get("dev_id") == user.id
        if order.get("dev_id") is None:
            actions.append(item("take", "Взять заказ", "primary"))
        elif mine and session and session["dev_id"] == user.id:
            what = "превью" if session["kind"] == "preview" else "готовый файл"
            actions.append(item(
                "upload_send", "Отправить клиенту", "primary",
                f"Отправить клиенту {what}? Файлов: {len(session['messages'])}.",
            ))
            actions.append(item("upload_cancel", "Отменить загрузку"))
        elif mine:
            if stage <= 2:
                actions.append(item("preview_start", "Загрузить превью", "primary"))
            elif stage == 3:
                actions.append(item(
                    "paid", "Оплата получена", "primary",
                    f"Проверил(а) поступление {core.pay_amount(order)} ₽? Отменить это действие нельзя.",
                ))
                if order.get("paid_claim"):
                    actions.append(item(
                        "pay_reject", "Оплата не пришла", "",
                        "Клиенту придёт сообщение, что перевод пока не найден.",
                    ))
                actions.append(item(
                    "req_send",
                    "Реквизиты ещё раз" if order.get("pay_msg_id") else "Отправить реквизиты",
                ))
                actions.append(item("preview_start", "Другое превью"))
            elif stage == 4:
                actions.append(item("final_start", "Загрузить готовый файл", "primary"))
            else:
                actions.append(item(
                    "done", "Завершить заказ", "primary",
                    "Чат с клиентом закроется, ему придёт просьба об отзыве.",
                ))
                actions.append(item("final_start", "Отправить ещё файл"))
        if order.get("dev_id") is not None and core.can_transfer(order, user.id):
            actions.append(item(
                "release", "Вернуть в очередь", "quiet", "Заказ снова станет свободным.",
            ))
        if core.close_error(order, user.id) is None:
            actions.append(item(
                "close", "Закрыть заказ", "quiet",
                "Тема в группе удалится вместе с перепиской, клиент получит уведомление.",
            ))
        return actions

    def next_step(order, user) -> str:
        if order["status"] != "active":
            return "Заказ закрыт."
        if order.get("dev_id") is None:
            return "Возьми заказ, чтобы начать."
        if order.get("dev_id") != user.id:
            return "Заказ ведёт другой исполнитель."
        session = core.dev_sessions.get(order["thread_id"])
        if session and session["dev_id"] == user.id:
            return (
                "Открой тему заказа и скинь туда файлы — клиенту они пока не уходят. "
                "Потом вернись сюда и нажми «Отправить клиенту»."
            )
        text = {
            1: "Сделай превью и нажми «Загрузить превью».",
            2: "Сделай превью и нажми «Загрузить превью».",
            3: "Ждём оплату. Деньги пришли — нажми «Оплата получена».",
            4: "Оплачено. Загрузи готовый файл.",
            5: "Файл у клиента. Всё готово — заверши заказ.",
        }[order["stage"]]
        if order.get("due") and order["stage"] <= 2:
            text += f" Срок: {core.fmt_due(order['due'])} (меняется в боте: ⏰ Срок готовности)."
        return text

    async def order_detail(request):
        user = staff(request)
        order = get_order(request)
        if not can_view(order, user):
            raise ApiError("Этот заказ ведёт другой исполнитель", 403)
        active = order["status"] == "active"
        mine = order.get("dev_id") == user.id
        session = core.dev_sessions.get(order["thread_id"]) if active else None

        alerts = []
        if active:
            if order["stage"] == 3 and order.get("paid_claim"):
                alerts.append("Клиент сообщил об оплате — проверь поступление.")
            elif order["stage"] == 3 and not order.get("pay_msg_id"):
                alerts.append("Клиент ещё не получил реквизиты.")
            if order.get("dev_id") and order.get("last_from") == "client":
                alerts.append("Клиент написал и ждёт ответа — сообщение в теме заказа.")
            if mine and order["stage"] <= 3:
                problem = core.requisites_problem(user.id)
                if problem:
                    alerts.append(plain(problem).replace(
                        "бот → Настройки → Реквизиты", "вкладка «Реквизиты»"))

        upload = None
        if session:
            upload = {
                "kind": "Превью" if session["kind"] == "preview" else "Готовый файл",
                "count": len(session["messages"]),
                "mine": session["dev_id"] == user.id,
            }

        transfer = []
        if (active and order.get("dev_id") is not None and core.is_dev_id(user.id)
                and core.can_transfer(order, user.id)):
            for dev_id in core.DEV_IDS:
                if dev_id != order["dev_id"]:
                    transfer.append({"id": dev_id, "name": await core.get_dev_name(bot, dev_id)})

        review = order.get("review")
        return ok(order={
            "id": order["no"],
            "price": order["price"],
            "is_active": active,
            "status_label": status_label(order),
            "step_index": 5 if order["status"] == "done" else order["stage"],
            "client_label": client_label(order),
            "client_id": order["user_id"],
            "executor": "ты" if mine else (order.get("dev_name") or (
                str(order["dev_id"]) if order.get("dev_id") else "свободен")),
            "created": core.fmt_ts(order.get("created")),
            "brief": no_icons(core.app_lines(order.get("app"))),
            "topic_url": core.topic_link(order["thread_id"]) if active else "",
            "next_step": next_step(order, user),
            "alerts": alerts,
            "upload": upload,
            "actions": order_actions(order, user),
            "can_message": active and mine and core.is_dev_id(user.id),
            "transfer": transfer,
            "history": [
                [core.fmt_ts(ts), plain(label)] for ts, label in order.get("hist", [])[-15:]
            ],
            "review": (
                f"{'★' * review['stars']}{'☆' * (5 - review['stars'])} {review.get('comment', '')}".strip()
                if review else ""
            ),
        })

    async def team_action(request):
        user = staff(request)
        if not core.is_dev_id(user.id):
            raise ApiError("Тебя нет в списке исполнителей", 403)
        order = get_order(request)
        data = await body(request)
        action = str(data.get("action", ""))
        core.dev_names[user.id] = user.full_name
        no = order["no"]
        message = ""

        if action == "take":
            error = await core.act_take(bot, order, user)
            message = f"Заказ №{no} закреплён за тобой"
        elif action in ("preview_start", "final_start"):
            kind = "preview" if action == "preview_start" else "final"
            error = await core.act_start_upload(bot, order, user.id, kind)
            message = "Приём открыт — скинь файлы в тему заказа"
        elif action == "upload_send":
            error = await core.act_send_upload(bot, order, user.id)
            message = "Отправлено клиенту"
        elif action == "upload_cancel":
            error = await core.act_cancel_upload(bot, order, user.id)
            message = "Загрузка отменена"
        elif action == "paid":
            error = await core.act_paid(bot, order, user.id)
            message = "Оплата отмечена"
        elif action == "pay_reject":
            error = await core.act_pay_reject(bot, order, user.id)
            message = "Клиенту отправлено уведомление"
        elif action == "req_send":
            error = await core.act_send_requisites(bot, order, user.id)
            message = "Реквизиты отправлены"
        elif action == "done":
            error = await core.act_done(bot, order, user.id)
            message = "Заказ завершён"
        elif action == "release":
            error = await core.act_release(bot, order, user.id)
            message = "Заказ возвращён в очередь"
        elif action == "transfer":
            error = await core.act_transfer(bot, order, user.id, to_int(data.get("to"), "ID"))
            message = "Заказ передан"
        elif action == "close":
            if order["status"] != "active":
                raise ApiError("Заказ уже закрыт", 409)
            error = await core.act_close(bot, order, user)
            message = "Заказ закрыт"
        elif action == "message":
            text = clean(data.get("text"), MAX_MESSAGE_LEN + 1)
            if not text or len(text) > MAX_MESSAGE_LEN:
                raise ApiError(f"Сообщение от 1 до {MAX_MESSAGE_LEN} символов")
            if not core.ping_allowed("app_msg", no, 2):
                raise ApiError("Подожди пару секунд и отправь ещё раз", 429)
            error = await core.act_message(bot, order, user, text)
            message = "Сообщение отправлено клиенту"
        else:
            raise ApiError("Неизвестное действие")

        if error:
            raise ApiError(plain(error), 409)
        return ok(message=message)

    def money_of(items) -> int:
        return sum(core.price_int(o) for o in items)

    def stars_of(items):
        vals = [core.reviews[o["no"]]["stars"] for o in items if o["no"] in core.reviews]
        return (sum(vals) / len(vals), len(vals)) if vals else (0.0, 0)

    def day_start() -> float:
        return datetime.now(core.TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    def stats_for(user) -> dict:
        """Личная статистика исполнителя: деньги по периодам, что в работе, оценка."""
        now = core.now_ts()
        allo = list(core.orders.values())
        done = [o for o in allo if o["status"] == "done" and o.get("dev_id") == user.id]
        working = [o for o in allo if o["status"] == "active" and o.get("dev_id") == user.id]
        today = [o for o in done if o.get("updated", 0) >= day_start()]
        week = [o for o in done if now - o.get("updated", 0) <= 7 * 86400]
        month = [o for o in done if now - o.get("updated", 0) <= 30 * 86400]
        avg, n = stars_of(done)
        cards = [
            {"label": "Сегодня", "value": f"{money_of(today)} ₽", "hint": f"выдано заказов: {len(today)}"},
            {"label": "7 дней", "value": f"{money_of(week)} ₽", "hint": f"выдано заказов: {len(week)}"},
            {"label": "30 дней", "value": f"{money_of(month)} ₽", "hint": f"выдано заказов: {len(month)}"},
            {"label": "Всего", "value": f"{money_of(done)} ₽", "hint": f"выдано заказов: {len(done)}"},
            {"label": "Сейчас в работе", "value": len(working),
             "hint": f"ждут оплату: {sum(1 for o in working if o['stage'] == 3)}"},
            {"label": "Моя оценка", "value": f"★ {avg:.1f}" if n else "—", "hint": f"отзывов: {n}"},
        ]
        return {"cards": cards}

    def requisites_preview(text) -> str:
        if not text:
            return ""
        plain = re.sub(r"<[^>]+>", "", no_icons(core.requisites_lines(text)))
        return html.unescape(plain)

    async def overview(request):
        user = staff(request)
        mode = request.query.get("filter", "free")
        active = sorted(
            (o for o in core.orders.values() if o["status"] == "active"), key=lambda o: o["no"]
        )
        free = [o for o in active if o.get("dev_id") is None]
        mine = [o for o in active if o.get("dev_id") == user.id]
        history = sorted(
            (o for o in core.orders.values()
             if o["status"] != "active" and not o.get("hidden_staff")
             and (o.get("dev_id") == user.id or is_boss(user))),
            key=lambda o: o["no"], reverse=True,
        )
        if mode == "history":
            shown = history
        elif mode == "mine":
            shown = mine
        elif mode == "all" and is_boss(user):
            shown = active
        else:
            shown = free
        saved = core.dev_requisites.get(user.id, "")
        data = {
            "orders": [team_order(o, user) for o in shown[:50]],
            "requisites": saved,
            "requisites_preview": requisites_preview(saved),
            "stats": stats_for(user),
            "counts": {"free": len(free), "mine": len(mine), "all": len(active),
                       "history": len(history)},
            "can_all": is_boss(user),
            "attention": sum(1 for o in mine if badges(o, user)),
        }
        return ok(**data)

    async def clear_team_history(request):
        """Команда убирает завершённые заказы из своей истории. Статистика и CSV не меняются."""
        user = staff(request)
        count = 0
        for o in core.orders.values():
            if o["status"] == "active" or o.get("hidden_staff"):
                continue
            if o.get("dev_id") == user.id or is_boss(user):
                o["hidden_staff"] = True
                count += 1
        if count:
            core.save_state()
        return ok(message="История очищена" if count else "Очищать пока нечего", count=count)

    async def save_requisites(request):
        user = staff(request)
        text = clean((await body(request)).get("requisites"), core.MAX_REQUISITES_LEN + 1)
        errors, warnings, _ = core.check_requisites(text)
        if errors:
            raise ApiError(" ".join(errors))
        core.dev_requisites[user.id] = text
        if not (core.save_state(durable=True) and core.requisites_on_disk(user.id) == text):
            raise ApiError("Реквизиты не записались на диск — проверь хостинг", 500)
        return ok(
            message=" ".join(["Реквизиты сохранены."] + warnings),
            requisites_preview=requisites_preview(text),
        )

    # ---------- админ ----------

    def visit_stats() -> dict:
        today = core.day_key()
        days = sorted(core.visits)

        def span(n):
            keys = days[-n:]
            users = set()
            for k in keys:
                users.update(core.visits[k]["users"])
            return len(users), sum(core.visits[k]["opens"] for k in keys)

        t = core.visits.get(today, {"users": [], "opens": 0})
        return {
            "today": {"people": len(t["users"]), "opens": t["opens"]},
            "week": dict(zip(("people", "opens"), span(7))),
            "month": dict(zip(("people", "opens"), span(30))),
            "started_bot": len(core.known_users),
            "since": core.fmt_ts(core.stats_base["ts"]) if core.stats_base["ts"] else "",
        }

    def report_tables() -> dict:
        base = core.stats_base["ts"]
        allo = [o for o in core.orders.values() if (o.get("created") or 0) >= base]
        now = core.now_ts()
        money = money_of
        done_all = [o for o in allo if o["status"] == "done"]
        cancelled = [o for o in allo if o["status"] == "cancelled"]
        active = [o for o in allo if o["status"] == "active"]

        def avg_check(items):
            return f"{money(items) // len(items)} ₽" if items else "—"

        periods = []
        for label, days in (("24 часа", 1), ("7 дней", 7), ("30 дней", 30), ("С сброса" if base else "Всё время", None)):
            def recent(o, field):
                return days is None or now - o.get(field, 0) <= days * 86400

            done = [o for o in allo if o["status"] == "done" and recent(o, "updated")]
            periods.append([
                label,
                sum(1 for o in allo if recent(o, "created")),
                len(done),
                sum(1 for o in allo if o["status"] == "cancelled" and recent(o, "updated")),
                f"{money(done)} ₽",
                avg_check(done),
            ])

        tariffs = []
        for price in GUIDE_TARIFFS:
            items = [o for o in allo if str(o.get("price")) == price]
            done = [o for o in items if o["status"] == "done"]
            tariffs.append([f"{price} ₽", len(items), len(done), f"{money(done)} ₽"])

        team = {}
        for o in allo:
            if not o.get("dev_id") or o["status"] == "cancelled":
                continue
            row = team.setdefault(o["dev_id"], {"name": "", "done": [], "work": 0})
            row["name"] = o.get("dev_name") or str(o["dev_id"])
            if o["status"] == "done":
                row["done"].append(o)
            else:
                row["work"] += 1
        executors = []
        for r in sorted(team.values(), key=lambda r: -len(r["done"])):
            avg, n = stars_of(r["done"])
            executors.append([r["name"], len(r["done"]), r["work"], f"{money(r['done'])} ₽",
                              f"★ {avg:.1f} ({n})" if n else "—"])

        total = len(allo)

        def reached(k):
            return sum(1 for o in allo if o["stage"] >= k or o["status"] == "done")

        funnel = [
            [name, n, f"{round(100 * n / total)}%" if total else "—"]
            for name, n in (
                ("Заявок", total), ("Взято в работу", reached(2)), ("Превью отправлено", reached(3)),
                ("Оплачено", reached(4)), ("Файл выдан", reached(5)),
            )
        ]

        today = [o for o in done_all if o.get("updated", 0) >= day_start()]
        week = [o for o in done_all if now - o.get("updated", 0) <= 7 * 86400]
        month = [o for o in done_all if now - o.get("updated", 0) <= 30 * 86400]
        finished = len(done_all) + len(cancelled)
        avg_all, n_all = stars_of(done_all)
        by_client = sum(1 for o in cancelled if o.get("cancelled_by") == "client")

        rows = []
        for o in sorted((o for o in allo if not o.get("hidden_admin")),
                        key=lambda o: o["no"], reverse=True)[:200]:
            app = o.get("app") or {}
            client = o.get("client_name") or "Клиент"
            if o.get("client_username"):
                client += f" @{o['client_username']}"
            kind = "—"
            if app:
                kind = app.get("topic") if app.get("edit_type") == "other" else "Про технику"
            status = core.STATUS_NAMES.get(o["status"], o["status"])
            if o["status"] == "active":
                status = core.SHORT_STEPS[o["stage"]]
            rows.append({
                "id": o["no"],
                "state": o["status"],
                "cells": [
                    o["no"], core.fmt_ts(o.get("created")), client, f"{o.get('price')} ₽",
                    kind, status, o.get("dev_name") or "—",
                ],
            })

        return {
            "totals": [
                {"label": "Выручка сегодня", "value": f"{money(today)} ₽", "hint": f"выдано заказов: {len(today)}"},
                {"label": "Выручка за 7 дней", "value": f"{money(week)} ₽", "hint": f"выдано заказов: {len(week)}"},
                {"label": "Выручка за 30 дней", "value": f"{money(month)} ₽", "hint": f"выдано заказов: {len(month)}"},
                {"label": "Средний чек", "value": avg_check(done_all), "hint": "по выданным заказам"},
                {"label": "Сейчас в работе", "value": len(active),
                 "hint": f"ждут исполнителя: {sum(1 for o in active if o.get('dev_id') is None)}"},
                {"label": "Доводим до выдачи",
                 "value": f"{round(100 * len(done_all) / finished)}%" if finished else "—",
                 "hint": f"выдано {len(done_all)}, отменено {len(cancelled)}"},
                {"label": "Отмены", "value": f"{by_client} / {len(cancelled) - by_client}", "hint": "клиент / команда"},
                {"label": "Оценка клиентов", "value": f"★ {avg_all:.1f}" if n_all else "—", "hint": f"отзывов: {len(core.reviews)}"},
                {"label": "Запускали бота", "value": len(core.known_users),
                 "hint": f"пришло по ссылкам друзей: {len(core.referrers)}"},
                {"label": "Чаевые", "value": sum(1 for o in allo if o.get("tip_claim")), "hint": "клиентов отметили перевод"},
            ],
            "funnel": funnel,
            "periods": periods,
            "tariffs": tariffs,
            "executors": executors,
            "orders": rows,
            "orders_total": len(allo),
        }

    def promo_list() -> list:
        return [
            {"code": code, "percent": p.get("percent", 0), "used": p.get("used", 0),
             "max_uses": p.get("max_uses", 0),
             "until": core.fmt_ts(p["expires"]).split(" ")[0] if p.get("expires") else ""}
            for code, p in sorted(core.promos.items())
            if not (p.get("ref_owner") or p.get("only_for"))  # личные промокоды друзей не засоряют список
        ]

    async def promo_add(request):
        admin(request)
        data = await body(request)
        code = clean(data.get("code"), 20).upper()
        if not code:
            alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
            code = "".join(random.choice(alphabet) for _ in range(6))
        if not core.PROMO_RE.match(code):
            raise ApiError("Код: 3–20 символов, только латиница, цифры, - и _")
        if code in core.promos:
            raise ApiError("Такой промокод уже есть", 409)
        percent = to_int(data.get("percent"), "процент скидки")
        if not 1 <= percent <= 90:
            raise ApiError("Скидка от 1 до 90 процентов")
        max_uses = to_int(data.get("max_uses") or 0, "лимит")
        if not 0 <= max_uses <= 100000:
            raise ApiError("Лимит использований: от 0 (без лимита) до 100000")
        if sum(1 for p in core.promos.values() if not (p.get("ref_owner") or p.get("only_for"))) >= 200:
            raise ApiError("Слишком много промокодов — удали ненужные", 409)
        core.promos[code] = {"percent": percent, "max_uses": max_uses, "used": 0, "users": []}
        core.save_state()
        return ok(code=code)

    async def promo_delete(request):
        admin(request)
        core.promos.pop(request.match_info["code"].upper(), None)
        core.save_state()
        return ok()

    async def report(request):
        admin(request)
        devs = []
        for dev_id in core.DEV_IDS:
            name = await core.get_dev_name(bot, dev_id)
            devs.append(f"{name} · {dev_id}" + (" · владелец" if dev_id == core.OWNER_ID else ""))
        return ok(
            report=report_tables(),
            accepting_orders=core.accepting_orders(),
            devs=devs,
            promos=promo_list(),
            banned=sorted(core.banned),
            visits=visit_stats(),
        )

    async def admin_clear_history(request):
        """Убирает завершённые и отменённые заказы из таблицы админа. В CSV и в цифрах остаются."""
        admin(request)
        count = 0
        for o in core.orders.values():
            if o["status"] != "active" and not o.get("hidden_admin"):
                o["hidden_admin"] = True
                count += 1
        if count:
            core.save_state()
        return ok(message="Таблица очищена" if count else "Очищать пока нечего", count=count)

    async def export_csv(request):
        user = admin(request)
        if not core.ping_allowed("app_csv", user.id, 10):
            raise ApiError("Файл уже отправлен — подожди несколько секунд", 429)
        try:
            await core.send_orders_csv(bot, user.id)
        except Exception:
            logging.exception("Не удалось отправить CSV")
            raise ApiError("Не получилось отправить файл. Напиши боту /start и повтори") from None
        return ok(message="CSV-файл отправлен тебе в чат с ботом")

    async def stats_reset(request):
        """Сбрасывает цифры в отчётах и счётчик заходов. Сами заказы и отзывы не удаляются."""
        user = admin(request)
        if not core.is_owner(user.id):
            raise ApiError("Сбросить статистику может только владелец", 403)
        core.stats_base["ts"] = core.now_ts()
        core.visits.clear()
        core.save_state(durable=True)
        return ok(message="Статистика сброшена. Заказы и отзывы остались на месте")

    async def reviews_backup(request):
        """Присылает админу файл со всеми отзывами — копия на случай переезда бота."""
        user = admin(request)
        if not core.ping_allowed("app_rbackup", user.id, 10):
            raise ApiError("Файл уже отправлен — подожди несколько секунд", 429)
        core.save_reviews()
        data = json.dumps({"reviews": list(core.reviews.values()), "deleted": sorted(core.deleted_reviews)},
                          ensure_ascii=False, indent=1).encode()
        try:
            await bot.send_document(
                user.id, core.BufferedInputFile(data, filename="reviews.json"),
                caption="Копия отзывов. Чтобы вернуть: положи файл в папку данных бота как reviews.json.seed",
            )
        except Exception:
            raise ApiError("Не получилось отправить файл. Напиши боту /start и повтори") from None
        return ok(message=f"Копия отзывов ({len(core.reviews)}) отправлена тебе в чат с ботом")

    async def restart_bot(request):
        """Перезапуск бота кнопкой из приложения: данные сохраняются, заказы и отзывы остаются."""
        user = admin(request)
        if not core.is_owner(user.id):
            raise ApiError("Перезапустить бота может только владелец", 403)
        asyncio.get_running_loop().call_later(1.5, core.restart_process)
        return ok(message="Перезапускаю бота — через несколько секунд всё снова заработает")

    async def toggle_accepting(request):
        admin(request)
        core.bot_flags["accepting"] = not core.accepting_orders()
        core.save_state()
        return ok(accepting_orders=core.accepting_orders())

    async def ban(request):
        user = admin(request)
        target = to_int((await body(request)).get("user_id"), "ID")
        if core.is_dev_id(target) or target == user.id:
            raise ApiError("Исполнителей и админа банить нельзя")
        core.banned.add(target)
        core.save_state()
        return ok()

    async def unban(request):
        admin(request)
        core.banned.discard(to_int((await body(request)).get("user_id"), "ID"))
        core.save_state()
        return ok()

    async def dev_add(request):
        admin(request)
        target = to_int((await body(request)).get("user_id"), "ID")
        if not 10000 <= target < 10**15:
            raise ApiError("Неверный ID")
        if target in core.DEV_IDS:
            raise ApiError("Он уже исполнитель")
        core.DEV_IDS.append(target)
        core.extra_devs.append(target)
        core.save_state()
        return ok()

    async def dev_remove(request):
        admin(request)
        target = to_int((await body(request)).get("user_id"), "ID")
        if target == core.OWNER_ID or target not in core.extra_devs:
            raise ApiError("Этого исполнителя убрать нельзя (основные заданы в настройках бота)")
        if any(o["status"] == "active" and o.get("dev_id") == target for o in core.orders.values()):
            raise ApiError("У него есть активные заказы — сначала передай их", 409)
        core.extra_devs.remove(target)
        if target in core.DEV_IDS:
            core.DEV_IDS.remove(target)
        core.dev_names.pop(target, None)
        core.dev_requisites.pop(target, None)
        core.save_state()
        return ok()

    async def news_add(request):
        admin(request)
        data = await body(request)
        title = clean(data.get("title"), 100)
        text = clean(data.get("body"), 600)
        if not title or not text:
            raise ApiError("Заполни заголовок и текст")
        next_id = max((n["id"] for n in core.news_items), default=0) + 1
        core.news_items.insert(0, {
            "id": next_id, "title": title, "body": text,
            "date": core.fmt_ts(core.now_ts())[:5],
        })
        del core.news_items[20:]
        core.save_state()
        return ok()

    async def news_delete(request):
        admin(request)
        news_id = to_int(request.match_info["id"], "ID новости")
        core.news_items[:] = [n for n in core.news_items if n["id"] != news_id]
        core.save_state()
        return ok()

    async def broadcast(request):
        user = admin(request)
        text = clean((await body(request)).get("text"), core.MAX_BROADCAST_LEN + 1)
        if not text or len(text) > core.MAX_BROADCAST_LEN:
            raise ApiError(f"Текст от 1 до {core.MAX_BROADCAST_LEN} символов")
        if not core.ping_allowed("app_cast", user.id, 60):
            raise ApiError("Рассылку можно запускать раз в минуту", 429)
        queued = len(core.known_users - core.banned - {user.id})
        core.run_bg(core.run_broadcast(bot, user.id, text))
        return ok(queued=queued)

    @web.middleware
    async def guard(request, handler):
        try:
            response = await handler(request)
        except ApiError as e:
            response = fail(e.message, e.status)
        except web.HTTPException:
            raise
        except Exception:
            logging.exception("Ошибка мини-приложения: %s", request.path)
            response = fail("Что-то пошло не так, попробуй ещё раз", 500)
        response.headers.update(SECURITY_HEADERS)
        return response

    app = web.Application(middlewares=[guard], client_max_size=64 * 1024)
    app.router.add_get("/", index)
    app.router.add_get("/media/{tariff}", media)
    app.router.add_get("/api/bootstrap", bootstrap)
    app.router.add_get("/api/orders", my_orders)
    app.router.add_post("/api/orders", new_order)
    app.router.add_post("/api/draft", draft_action)
    app.router.add_post("/api/orders/{no}/action", order_action)
    app.router.add_post("/api/orders/clear", clear_my_history)
    app.router.add_post("/api/orders/{no}/review", review)
    app.router.add_get("/api/reviews", reviews_list)
    app.router.add_get("/api/reviews/{no}/avatar", review_avatar)
    app.router.add_delete("/api/reviews/{no}", review_delete)
    app.router.add_post("/api/orders/{no}/contact", contact)
    app.router.add_get("/api/orders/{no}/preview", preview)
    app.router.add_post("/api/promo/check", promo_check)
    app.router.add_get("/api/team/overview", overview)
    app.router.add_get("/api/team/orders/{no}", order_detail)
    app.router.add_post("/api/team/orders/{no}/action", team_action)
    app.router.add_post("/api/team/history/clear", clear_team_history)
    app.router.add_post("/api/team/requisites", save_requisites)
    app.router.add_get("/api/admin/report", report)
    app.router.add_post("/api/admin/history/clear", admin_clear_history)
    app.router.add_post("/api/admin/export", export_csv)
    app.router.add_post("/api/admin/stats/reset", stats_reset)
    app.router.add_post("/api/admin/reviews/backup", reviews_backup)
    app.router.add_post("/api/admin/restart", restart_bot)
    app.router.add_post("/api/admin/accepting", toggle_accepting)
    app.router.add_post("/api/admin/ban", ban)
    app.router.add_post("/api/admin/unban", unban)
    app.router.add_post("/api/admin/devs/add", dev_add)
    app.router.add_post("/api/admin/devs/remove", dev_remove)
    app.router.add_post("/api/admin/promos", promo_add)
    app.router.add_delete("/api/admin/promos/{code}", promo_delete)
    app.router.add_post("/api/admin/news", news_add)
    app.router.add_delete("/api/admin/news/{id}", news_delete)
    app.router.add_post("/api/admin/broadcast", broadcast)
    return app


async def start(core, bot, host: str, port: int):
    """Поднимает сервер и возвращает runner (его надо закрыть при остановке бота)."""
    runner = web.AppRunner(create_app(core, bot), access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, host, port).start()
    except Exception:
        await runner.cleanup()
        raise
    return runner
