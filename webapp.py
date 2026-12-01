"""Мини-приложение CortexEdits: веб-сервер и API.

Запускается самим bot.py в том же процессе, поэтому видит те же заказы.
`core` — это модуль bot.py (передаётся в start), отдельно этот файл не запускают.
"""

import hashlib
import hmac
import html
import json
import logging
import os
import re
import time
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


def no_icons(lines) -> str:
    """Тексты бота начинаются с цветных значков — в чёрно-белом приложении они не нужны."""
    return "\n".join(re.sub(r"^[^\w<+]+\s", "", line) for line in lines)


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
    seen_keys = {}  # {(user_id, ключ): время} — защита от двойной отправки заявки

    def ok(**data):
        return web.json_response({"ok": True, **data}, headers={"Cache-Control": "no-store"})

    def fail(message: str, status: int):
        return web.json_response(
            {"ok": False, "error": message}, status=status,
            headers={"Cache-Control": "no-store"},
        )

    # ---------- проверки доступа ----------

    def auth(request) -> TgUser:
        header = request.headers.get("Authorization", "")
        user = check_init_data(header[4:], core.TOKEN) if header.startswith("tma ") else None
        if user is None:
            raise ApiError("Открой приложение заново через бота (кнопка «Открыть приложение»)", 401)
        if user.id in core.banned and not core.is_dev_id(user.id):
            raise ApiError("Доступ закрыт", 403)
        now = time.monotonic()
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
            support_url=core.SUPPORT_URL,
            accepting_orders=core.accepting_orders(),
            news=core.news_items,
            guides=guides,
        )

    def client_order(order) -> dict:
        active = order["status"] == "active"
        stage = order["stage"]
        app = order.get("app") or {}
        if order["status"] == "done":
            label, step = "Завершён", 5
        elif order["status"] == "cancelled":
            label, step = "Отменён", stage
        else:
            label, step = core.STEP_NAMES[stage], stage
        hint = ""
        if active and stage == 3:
            hint = (
                "Превью и реквизиты — в чате с ботом."
                if order.get("pay_msg_id")
                else "Превью в чате с ботом. Реквизиты — по кнопке «Как оплатить?» там же."
            )
        elif active and stage == 5:
            hint = "Файл в чате с ботом. Нужны правки — напиши туда."
        meta = [x for x in (app.get("topic") or ("Про технику" if app else ""),
                            app.get("format"), app.get("length")) if x]
        return {
            "id": order["no"],
            "price": order["price"],
            "pay_amount": order["price"],
            "meta_line": " · ".join(meta),
            "status_label": label,
            "step_index": step,
            "hint": hint,
            "wishes": app.get("wishes", ""),
            "app_data": app or None,
            "can_paid": active and stage == 3 and bool(order.get("pay_msg_id")),
            "can_complete": active and stage == 5,
            "can_cancel": active and stage <= 3,
            "is_completed": order["status"] == "done",
            "is_cancelled": order["status"] == "cancelled",
            "reviewed": bool(order.get("review")),
        }

    async def my_orders(request):
        user = auth(request)
        mine = sorted(
            (o for o in core.orders.values() if o["user_id"] == user.id),
            key=lambda o: o["no"], reverse=True,
        )[: core.MAX_HISTORY + 1]
        draft = core.drafts.get(user.id)
        return ok(
            orders=[client_order(o) for o in mine],
            draft={"price": draft["price"]} if draft else None,
        )

    async def new_order(request):
        user = auth(request)
        data = await body(request)
        tariff = str(data.get("tariff", ""))
        if not core.valid_price(tariff):
            raise ApiError("Выбери тариф")
        if user.id in core.user_active:
            raise ApiError("У тебя уже есть активный заказ — новый можно после него", 409)
        if not core.accepting_orders() and not core.is_dev_id(user.id):
            raise ApiError("Приём заказов временно закрыт", 409)

        edit_type = "other" if data.get("edit_type") == "other" else "tech"
        topic = str(data.get("topic", "")) if edit_type == "other" else ""
        if edit_type == "other" and topic not in TOPICS:
            raise ApiError("Выбери тему для другого эдита")
        wishes = clean(data.get("wishes"), 700)
        if topic == "Своя идея" and not wishes:
            raise ApiError("Опиши свою идею в пожеланиях")
        video_format = data.get("format")
        length = data.get("length")
        if video_format not in FORMATS or length not in LENGTHS:
            raise ApiError("Выбери формат и длину")
        link = clean(data.get("ref_link"), 300)
        if link and not re.match(r"^https?://\S+$", link, re.IGNORECASE):
            raise ApiError("Проверь ссылку — она должна начинаться с https://")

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
            "edit_type": edit_type, "topic": topic, "format": video_format,
            "length": length, "wishes": wishes, "ref_link": link,
        }
        try:
            await core.start_app_draft(bot, user.id, tariff, brief)
        except Exception:
            logging.exception("Не удалось начать заявку из приложения (%s)", user.id)
            raise ApiError("Бот не смог тебе написать. Открой чат с ботом, нажми /start и повтори") from None
        if key[1]:
            seen_keys[key] = now
        return ok(message=done_message)

    async def order_action(request):
        user = auth(request)
        order = get_order(request)
        action = str((await body(request)).get("action", ""))
        if order["user_id"] != user.id:
            raise ApiError("Заказ не найден", 404)
        if order["status"] != "active":
            raise ApiError("Этот заказ уже закрыт", 409)
        if action == "cancel":
            if order["stage"] >= 4:
                raise ApiError("После оплаты заказ отменить нельзя — напиши исполнителю в боте", 409)
            core.finish_order(order, "cancelled")
            await core.after_client_cancel(bot, order)
            return ok(message="Заказ отменён")
        if action == "paid":
            if order["stage"] != 3 or not order.get("pay_msg_id"):
                raise ApiError("Сейчас оплата не требуется", 409)
            if core.ping_allowed("paid", order["no"]):
                await core.notify_client_paid(bot, order)
            return ok(message="Передал исполнителю — он проверит оплату")
        if action == "complete":
            if order["stage"] != 5:
                raise ApiError("Заказ ещё не готов", 409)
            await core.complete_order(bot, order, "клиентом")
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
        if order.get("review"):
            raise ApiError("Оценка уже отправлена", 409)
        stars = to_int(data.get("stars"), "оценка")
        if not 1 <= stars <= 5:
            raise ApiError("Выбери от 1 до 5 звёзд")
        comment = clean(data.get("comment"), 300)
        order["review"] = {"stars": stars, "comment": comment}
        core.save_state()
        text = f"отзыв: {'★' * stars}{'☆' * (5 - stars)}"
        if comment:
            text += f" — {core.esc(comment)}"
        await core.log_history(bot, order, text)
        return ok()

    # ---------- команда ----------

    def team_order(order, user) -> dict:
        free = order.get("dev_id") is None
        mine = order.get("dev_id") == user.id
        who = "свободен" if free else (order.get("dev_name") or str(order["dev_id"]))
        name = order.get("client_name") or "Клиент"
        if order.get("client_username"):
            name += f" @{order['client_username']}"
        # подробности чужого заказа видит только админ
        summary = no_icons(core.app_lines(order.get("app"))) if free or mine or core.is_admin(user) else ""
        return {
            "id": order["no"],
            "client_label": name,
            "pay_amount": order["price"],
            "price": order["price"],
            "status_label": f"{core.SHORT_STEPS[order['stage']]} · {who}",
            "app_summary": summary,
            "can_take": free,
            "topic_url": core.topic_link(order["thread_id"]),
        }

    def stats_for(user) -> dict:
        allo = list(core.orders.values())
        done = [o for o in allo if o["status"] == "done"]
        mine = [o for o in done if o.get("dev_id") == user.id]
        week = [o for o in mine if core.now_ts() - o.get("updated", 0) <= 7 * 86400]
        working = [o for o in allo if o["status"] == "active" and o.get("dev_id") == user.id]
        total = lambda items: sum(core.price_int(o) for o in items)  # noqa: E731
        cards = [
            {"label": "Мои выданные", "value": len(mine)},
            {"label": "Мой доход", "value": f"{total(mine)} ₽"},
            {"label": "За 7 дней", "value": f"{len(week)} · {total(week)} ₽"},
            {"label": "В работе", "value": len(working)},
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
        if mode == "mine":
            shown = [o for o in active if o.get("dev_id") == user.id]
        elif mode == "all" and core.is_admin(user):
            shown = active
        else:
            shown = [o for o in active if o.get("dev_id") is None]
        saved = core.dev_requisites.get(user.id, "")
        data = {
            "orders": [team_order(o, user) for o in shown[:50]],
            "requisites": saved,
            "requisites_preview": requisites_preview(saved),
            "stats": stats_for(user),
        }
        return ok(**data)

    async def take(request):
        user = staff(request)
        if not core.is_dev_id(user.id):
            raise ApiError("Тебя нет в списке исполнителей", 403)
        order = get_order(request)
        core.dev_names[user.id] = user.full_name
        error, advance = core.claim_order(order, user)
        if error:
            raise ApiError(error, 409)
        await core.after_take(bot, order, user, advance)
        return ok()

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

    def report_tables() -> dict:
        allo = list(core.orders.values())
        now = core.now_ts()

        def money(items):
            return sum(core.price_int(o) for o in items)

        periods = []
        for label, days in (("24 часа", 1), ("7 дней", 7), ("30 дней", 30), ("Всё время", None)):
            def recent(o, field):
                return days is None or now - o.get(field, 0) <= days * 86400

            done = [o for o in allo if o["status"] == "done" and recent(o, "updated")]
            periods.append([
                label,
                sum(1 for o in allo if recent(o, "created")),
                len(done),
                sum(1 for o in allo if o["status"] == "cancelled" and recent(o, "updated")),
                f"{money(done)} ₽",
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
        executors = [
            [r["name"], len(r["done"]), r["work"], f"{money(r['done'])} ₽"]
            for r in sorted(team.values(), key=lambda r: -len(r["done"]))
        ]

        rows = []
        for o in sorted(allo, key=lambda o: o["no"], reverse=True)[:200]:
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
                "state": o["status"],
                "url": core.topic_link(o["thread_id"]) if o["status"] == "active" else "",
                "cells": [
                    o["no"], core.fmt_ts(o.get("created")), client, f"{o.get('price')} ₽",
                    kind, status, o.get("dev_name") or "—",
                ],
            })

        return {
            "totals": [
                {"label": "Всего заказов", "value": len(allo)},
                {"label": "Активных", "value": sum(1 for o in allo if o["status"] == "active")},
                {"label": "Сумма выданных",
                 "value": f"{money([o for o in allo if o['status'] == 'done'])} ₽"},
                {"label": "Запускали бота", "value": len(core.known_users)},
            ],
            "periods": periods,
            "tariffs": tariffs,
            "executors": executors,
            "orders": rows,
            "orders_total": len(allo),
        }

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
            banned=sorted(core.banned),
        )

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
    async def errors(request, handler):
        try:
            return await handler(request)
        except ApiError as e:
            return fail(e.message, e.status)
        except web.HTTPException:
            raise
        except Exception:
            logging.exception("Ошибка мини-приложения: %s", request.path)
            return fail("Что-то пошло не так, попробуй ещё раз", 500)

    app = web.Application(middlewares=[errors], client_max_size=64 * 1024)
    app.router.add_get("/", index)
    app.router.add_get("/media/{tariff}", media)
    app.router.add_get("/api/bootstrap", bootstrap)
    app.router.add_get("/api/orders", my_orders)
    app.router.add_post("/api/orders", new_order)
    app.router.add_post("/api/orders/{no}/action", order_action)
    app.router.add_post("/api/orders/{no}/review", review)
    app.router.add_get("/api/team/overview", overview)
    app.router.add_post("/api/team/orders/{no}/take", take)
    app.router.add_post("/api/team/requisites", save_requisites)
    app.router.add_get("/api/admin/report", report)
    app.router.add_post("/api/admin/export", export_csv)
    app.router.add_post("/api/admin/accepting", toggle_accepting)
    app.router.add_post("/api/admin/ban", ban)
    app.router.add_post("/api/admin/unban", unban)
    app.router.add_post("/api/admin/devs/add", dev_add)
    app.router.add_post("/api/admin/devs/remove", dev_remove)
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
