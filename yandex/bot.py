import asyncio
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.constants import MessageLimit
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from config import (
    ERROR_NOTIFY_COOLDOWN_SEC,
    GET_ORDER_CONCURRENCY,
    ORDERS_LIST_PAGE_SIZE,
    PICKUP_OVERDUE_ENABLED,
    PICKUP_REMINDER_COOLDOWN_SEC,
    POLL_SECONDS,
    SHOP_ID,
    TELEGRAM_BOT_USERNAME,
    TELEGRAM_TOKEN,
    validate_config,
)
import database as db
from order_helpers import (
    format_items_preview,
    format_order_detail_message,
    order_short_product_hint,
    pickup_deadline_utc,
    unwrap_order_dict,
)
from uzum_api import (
    get_fbs_orders,
    get_order,
    iter_fbs_orders_pages,
    parse_fbs_orders_response,
    validate_api_key,
)

logging.basicConfig(
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# ──────────────────────────── Conversation states ────────────────────────────
# Регистрация
(
    REG_PHONE,
    REG_LOGIN,
    REG_PASSWORD,
    REG_PASSWORD_CONFIRM,
) = range(4)

# Вход
(
    LOGIN_LOGIN,
    LOGIN_PASSWORD,
) = range(10, 12)

# Настройка API
(
    SETUP_API_KEY,
    SETUP_SHOP_ID,
) = range(20, 22)

# ──────────────────────────── Статусы заказов ────────────────────────────────
STATUS_NAMES: dict[str, str] = {
    "CREATED": "📦 Новые",
    "PACKING": "📦 В сборке",
    "PENDING_DELIVERY": "🚚 В поставке",
    "DELIVERED_TO_CUSTOMER_DELIVERY_POINT": "📍 Ждут выдачи",
    "CANCELED": "❌ Отменены",
    "RETURNED": "🔁 Возвраты",
}

CALLBACK_STATUSES = tuple(STATUS_NAMES.keys())
CALLBACK_PATTERN = "^(" + "|".join(CALLBACK_STATUSES) + ")$"
ORDER_DETAIL_CALLBACK_PATTERN = r"^od:.+$"
ORDERS_PAGE_PATTERN = r"^pg:([^:]+):(\d+)$"
ORDERS_MENU_CALLBACK = "orders_menu"
NOP_CALLBACK = "nop"

_last_worker_error_notify_monotonic: dict[int, float] = {}
_order_api_sem = asyncio.Semaphore(GET_ORDER_CONCURRENCY)


# ──────────────────────────── Auth helpers ───────────────────────────────────

def _is_authenticated(chat_id: int) -> bool:
    user = db.get_user_by_chat_id(chat_id)
    return user is not None and bool(user["chat_id"])


def _has_api_key(chat_id: int) -> bool:
    user = db.get_user_by_chat_id(chat_id)
    return user is not None and bool(user["uzum_api_key"])


def _get_user_api_key(chat_id: int) -> str | None:
    user = db.get_user_by_chat_id(chat_id)
    return user["uzum_api_key"] if user else None


def _get_user_shop_id(chat_id: int) -> int | None:
    user = db.get_user_by_chat_id(chat_id)
    if user and user["shop_id"]:
        return int(user["shop_id"])
    return SHOP_ID


async def _require_auth(update: Update) -> bool:
    """Проверяет авторизацию. Если нет — отправляет подсказку и возвращает False."""
    chat_id = update.effective_chat.id
    if not _is_authenticated(chat_id):
        await update.effective_message.reply_text(
            "🔐 Вы не авторизованы.\n"
            "Используйте /register для регистрации или /login для входа."
        )
        return False
    if not _has_api_key(chat_id):
        await update.effective_message.reply_text(
            "⚙️ API ключ Uzum не настроен.\n"
            "Используйте /setup_api для добавления ключа."
        )
        return False
    return True


# ──────────────────────────── Uzum API wrappers (per-user) ───────────────────

async def _fetch_order(order_id: str, api_key: str):
    async with _order_api_sem:
        return await asyncio.to_thread(get_order, order_id, api_key)


# ──────────────────────────── Utility ────────────────────────────────────────

def _chunks(text: str, size: int) -> list[str]:
    if not text:
        return [""]
    return [text[i: i + size] for i in range(0, len(text), size)]


async def send_text_chunks(bot, chat_id: int | str, text: str) -> None:
    limit = MessageLimit.MAX_TEXT_LENGTH - 64
    for part in _chunks(text, limit):
        await bot.send_message(chat_id=chat_id, text=part)


def _notification_keyboard(order_id: str) -> InlineKeyboardMarkup:
    payload = f"od:{order_id}"
    if len(payload.encode("utf-8")) > 64:
        payload = "od:" + order_id[:64 - 3]
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton("📋 Подробнее", callback_data=payload)],
    ]
    if TELEGRAM_BOT_USERNAME:
        rows.append(
            [
                InlineKeyboardButton(
                    "🔗 Открыть заказ (Telegram)",
                    url=f"https://t.me/{TELEGRAM_BOT_USERNAME}?start=order_{order_id}",
                )
            ]
        )
    return InlineKeyboardMarkup(rows)


async def _enrich_items_preview(order_id: str, list_o: dict, api_key: str) -> str:
    preview = format_items_preview(list_o, max_lines=2)
    if preview:
        return preview
    try:
        detail = await _fetch_order(order_id, api_key)
        inner = unwrap_order_dict(detail)
        if inner:
            return format_items_preview(inner, max_lines=2)
    except Exception as e:
        logger.debug("Состав заказа %s: %s", order_id, e)
    return ""


async def _product_hint_for_list(order_id: str, o: dict, api_key: str) -> str:
    hint = order_short_product_hint(o)
    if hint:
        return hint
    try:
        detail = await _fetch_order(order_id, api_key)
        inner = unwrap_order_dict(detail)
        if inner:
            hint = order_short_product_hint(inner)
            if hint:
                return hint
            one = format_items_preview(inner, max_lines=1)
            if one:
                return one
    except Exception as e:
        logger.debug("Товары для списка %s: %s", order_id, e)
    return ""


async def send_order_notification(
    bot,
    chat_id: int,
    body: str,
    order_id: str,
    list_o: dict,
    api_key: str,
) -> None:
    extra = await _enrich_items_preview(order_id, list_o, api_key)
    text = body
    if extra:
        text = f"{body}\n\n🛍 Товары:\n{extra}"
    if len(text) > MessageLimit.MAX_TEXT_LENGTH - 64:
        text = text[:MessageLimit.MAX_TEXT_LENGTH - 120] + "…"
    markup = _notification_keyboard(order_id)
    try:
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)
    except Exception as e:
        logger.error("Не удалось отправить уведомление в чат %s: %s", chat_id, e)


def _pickup_reminder_should_send(sent_at_iso: str | None, cooldown_sec: int) -> bool:
    if not sent_at_iso:
        return True
    try:
        raw = sent_at_iso.replace("Z", "+00:00")
        last = datetime.fromisoformat(raw)
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        last = last.astimezone(timezone.utc)
    except ValueError:
        return True
    elapsed = (datetime.now(timezone.utc) - last).total_seconds()
    return elapsed >= cooldown_sec


_ORDER_TIME_KEYS_PRIORITY = (
    "dateDeliveredToCustomerDeliveryPoint",
    "deliveredToCustomerDeliveryPointDate",
    "deliveredToPickupPointDate",
    "dateDeliveredToPickupPoint",
    "deliveryPointDeliveryDate",
    "customerDeliveryPointDeliveredAt",
    "deliveredToCustomerDeliveryPointAt",
    "datePacked",
    "packedAt",
    "shipmentDate",
    "dateShipped",
    "shippedAt",
    "deliveryDate",
    "expectedDeliveryDate",
    "dateCreated",
    "createdAt",
    "updatedAt",
    "orderDate",
)


def _format_date(value: Any) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        try:
            dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone()
            return dt.strftime("%d.%m.%Y %H:%M")
        except (OSError, ValueError, OverflowError):
            return ""
    if not isinstance(value, str):
        value = str(value)
    s = value.strip()
    if not s:
        return ""
    if "," in s and s[0].isdigit():
        return s.replace(",", " ", 1).strip()
    if "T" in s:
        parts = s.split("T")
        if len(parts) == 2:
            try:
                y, m, day = parts[0].split("-")
                t = parts[1][:5]
                return f"{day}.{m}.{y} {t}"
            except ValueError:
                pass
    return s


def _order_datetime_for_display(order: dict) -> str:
    for key in _ORDER_TIME_KEYS_PRIORITY:
        if key not in order:
            continue
        formatted = _format_date(order.get(key))
        if formatted:
            return formatted
    nested = order.get("delivery")
    if isinstance(nested, dict):
        sub = _order_datetime_for_display(nested)
        if sub:
            return sub
    for k, v in order.items():
        if not isinstance(k, str):
            continue
        lk = k.lower()
        if (
            v not in (None, "", [])
            and (
                "date" in lk
                or lk.endswith("at")
                or lk.endswith("time")
                or "delivered" in lk
            )
        ):
            formatted = _format_date(v)
            if formatted:
                return formatted
    return ""


# ──────────────────────────── Worker (per-user polling) ──────────────────────

async def check_overdue_pickups(bot, user) -> None:
    if not PICKUP_OVERDUE_ENABLED:
        return
    api_key = user["uzum_api_key"]
    shop_id = user["shop_id"] or SHOP_ID
    chat_id = user["chat_id"]
    orders = list(
        iter_fbs_orders_pages(
            status="DELIVERED_TO_CUSTOMER_DELIVERY_POINT",
            api_key=api_key,
            shop_id=shop_id,
        )
    )
    now = datetime.now(timezone.utc)
    for o in orders:
        oid = o.get("orderId") or o.get("id")
        if not oid:
            continue
        oid = str(oid)
        dl = pickup_deadline_utc(o)
        if dl is None or now <= dl:
            continue
        if not _pickup_reminder_should_send(
            db.get_pickup_reminder_sent_at(oid), PICKUP_REMINDER_COOLDOWN_SEC
        ):
            continue
        local_dl = dl.astimezone()
        body = (
            f"⏰ Просрочка выдачи\n\n🧾 ID: {oid}\n"
            f"Срок выдачи (по API): {local_dl.strftime('%d.%m.%Y %H:%M')}\n"
            "Заказ всё ещё в статусе «ждут выдачи»."
        )
        await send_order_notification(bot, chat_id, body, oid, o, api_key)
        db.mark_pickup_reminder(oid)


async def check_orders_for_user(bot, user) -> None:
    api_key = user["uzum_api_key"]
    shop_id = user["shop_id"] or SHOP_ID
    chat_id = user["chat_id"]
    user_id = user["id"]

    orders = list(iter_fbs_orders_pages(api_key=api_key, shop_id=shop_id))

    if not db.is_user_bootstrapped(user_id):
        for o in orders:
            order_id = o.get("orderId") or o.get("id")
            status = o.get("status")
            if order_id:
                order_id = str(order_id)
                db.upsert_order(order_id, status, user_id)
                if status == "CREATED":
                    db.mark_order_notification_sent(user_id, order_id, "new")
        db.set_user_bootstrapped(user_id)
        logger.info(
            "Первичная синхронизация user_id=%s: сохранено %s заказов",
            user_id,
            len(orders),
        )
        return

    for o in orders:
        order_id = o.get("orderId") or o.get("id")
        status = o.get("status")
        price = o.get("price", 0)

        if not order_id:
            continue

        order_id = str(order_id)
        prev = db.get_order_status(order_id, user_id)

        if prev is None:
            db.upsert_order(order_id, status, user_id)
            if status == "CREATED" and db.mark_order_notification_sent(user_id, order_id, "new"):
                await send_order_notification(
                    bot,
                    chat_id,
                    f"🛒 Новый заказ\n\n🧾 ID: {order_id}\n💰 {price} сум",
                    order_id,
                    o,
                    api_key,
                )
            continue

        if prev == status:
            continue

        if (
            prev == "DELIVERED_TO_CUSTOMER_DELIVERY_POINT"
            and status != "DELIVERED_TO_CUSTOMER_DELIVERY_POINT"
        ):
            db.clear_pickup_reminder(order_id)

        db.upsert_order(order_id, status, user_id)

        if status == "CANCELED":
            await send_order_notification(
                bot,
                chat_id,
                f"❌ Заказ отменён\n\n🧾 ID: {order_id}\n💰 {price} сум",
                order_id,
                o,
                api_key,
            )
        elif status == "RETURNED":
            await send_order_notification(
                bot,
                chat_id,
                f"🔁 Возврат по заказу\n\n🧾 ID: {order_id}\n💰 {price} сум",
                order_id,
                o,
                api_key,
            )
        else:
            old_h = STATUS_NAMES.get(prev, prev or "—")
            new_h = STATUS_NAMES.get(status, status or "—")
            await send_order_notification(
                bot,
                chat_id,
                f"🔄 Статус заказа изменился\n\n🧾 ID: {order_id}\n{old_h} → {new_h}",
                order_id,
                o,
                api_key,
            )


async def order_worker(app: Application) -> None:
    bot = app.bot
    while True:
        users = db.get_all_active_users()
        for user in users:
            chat_id = user["chat_id"]
            user_id = user["id"]
            try:
                await check_orders_for_user(bot, user)
                await check_overdue_pickups(bot, user)
            except Exception as e:
                logger.exception("Ошибка при опросе заказов user_id=%s", user_id)
                now = time.monotonic()
                last = _last_worker_error_notify_monotonic.get(user_id, 0.0)
                if now - last >= ERROR_NOTIFY_COOLDOWN_SEC:
                    _last_worker_error_notify_monotonic[user_id] = now
                    msg = str(e).strip() or type(e).__name__
                    if len(msg) > 400:
                        msg = msg[:397] + "…"
                    try:
                        await bot.send_message(
                            chat_id=chat_id,
                            text=(
                                f"⚠️ Ошибка опроса Uzum (далее не чаще 1 раза в "
                                f"{max(1, ERROR_NOTIFY_COOLDOWN_SEC // 60)} мин):\n{msg}"
                            ),
                        )
                    except Exception:
                        logger.exception("Не удалось отправить сообщение об ошибке для user_id=%s", user_id)
        await asyncio.sleep(POLL_SECONDS)


# ──────────────────────────── /register flow ─────────────────────────────────

async def register_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if _is_authenticated(chat_id):
        await update.message.reply_text(
            "✅ Вы уже авторизованы. Используйте /logout для выхода."
        )
        return ConversationHandler.END

    kb = ReplyKeyboardMarkup(
        [[KeyboardButton("📱 Поделиться номером телефона", request_contact=True)]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )
    await update.message.reply_text(
        "👋 Добро пожаловать!\n\n"
        "Для регистрации нажмите кнопку ниже, чтобы поделиться номером телефона.\n"
        "Это нужно для привязки аккаунта.",
        reply_markup=kb,
    )
    return REG_PHONE


async def reg_phone_received(update: Update, context: ContextTypes.DEFAULT_TYPE):
    contact = update.message.contact
    if not contact:
        await update.message.reply_text("Пожалуйста, используйте кнопку для отправки контакта.")
        return REG_PHONE

    phone = contact.phone_number
    # Нормализация: +998901234567
    if not phone.startswith("+"):
        phone = "+" + phone

    if db.phone_exists(phone):
        await update.message.reply_text(
            "📱 Этот номер уже зарегистрирован.\n"
            "Используйте /login для входа.",
            reply_markup=ReplyKeyboardRemove(),
        )
        return ConversationHandler.END

    context.user_data["reg_phone"] = phone
    await update.message.reply_text(
        f"✅ Номер получен: {phone}\n\n"
        "Придумайте логин (только латинские буквы и цифры, от 3 до 20 символов):",
        reply_markup=ReplyKeyboardRemove(),
    )
    return REG_LOGIN


async def reg_login_received(update: Update, context: ContextTypes.DEFAULT_TYPE):
    login = update.message.text.strip()
    if not re.match(r"^[a-zA-Z0-9_]{3,20}$", login):
        await update.message.reply_text(
            "❌ Логин должен быть от 3 до 20 символов, только латинские буквы, цифры и _\n"
            "Попробуйте ещё раз:"
        )
        return REG_LOGIN

    if db.login_exists(login):
        await update.message.reply_text(
            "❌ Этот логин уже занят. Придумайте другой:"
        )
        return REG_LOGIN

    context.user_data["reg_login"] = login
    await update.message.reply_text(
        f"✅ Логин: {login}\n\n"
        "Придумайте пароль (минимум 6 символов):"
    )
    return REG_PASSWORD


async def reg_password_received(update: Update, context: ContextTypes.DEFAULT_TYPE):
    password = update.message.text.strip()
    # Удаляем сообщение с паролем для безопасности
    try:
        await update.message.delete()
    except Exception:
        pass

    if len(password) < 6:
        await update.message.reply_text(
            "❌ Пароль слишком короткий. Минимум 6 символов. Попробуйте ещё раз:"
        )
        return REG_PASSWORD

    context.user_data["reg_password"] = password
    await update.message.reply_text("Повторите пароль для подтверждения:")
    return REG_PASSWORD_CONFIRM


async def reg_password_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    password2 = update.message.text.strip()
    try:
        await update.message.delete()
    except Exception:
        pass

    if password2 != context.user_data.get("reg_password"):
        await update.message.reply_text(
            "❌ Пароли не совпадают. Введите пароль заново:"
        )
        context.user_data.pop("reg_password", None)
        return REG_PASSWORD

    phone = context.user_data["reg_phone"]
    login = context.user_data["reg_login"]
    password = context.user_data["reg_password"]
    chat_id = update.effective_chat.id

    user_id = db.create_user(login, password, phone, chat_id=chat_id)

    context.user_data.clear()
    await update.message.reply_text(
        f"🎉 Регистрация прошла успешно!\n\n"
        f"👤 Логин: {login}\n"
        f"📱 Телефон: {phone}\n\n"
        "Теперь добавьте API ключ Uzum Seller для получения уведомлений.\n"
        "Используйте /setup_api"
    )
    return ConversationHandler.END


async def register_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text(
        "Регистрация отменена.",
        reply_markup=ReplyKeyboardRemove(),
    )
    return ConversationHandler.END


# ──────────────────────────── /login flow ────────────────────────────────────

async def login_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if _is_authenticated(chat_id):
        await update.message.reply_text(
            "✅ Вы уже авторизованы. Используйте /logout для выхода."
        )
        return ConversationHandler.END
    await update.message.reply_text("Введите ваш логин:")
    return LOGIN_LOGIN


async def login_login_received(update: Update, context: ContextTypes.DEFAULT_TYPE):
    login = update.message.text.strip()
    user = db.get_user_by_login(login)
    if not user:
        await update.message.reply_text(
            "❌ Логин не найден. Попробуйте ещё раз или /register для регистрации:"
        )
        return LOGIN_LOGIN
    context.user_data["login_user_login"] = login
    await update.message.reply_text("Введите пароль:")
    return LOGIN_PASSWORD


async def login_password_received(update: Update, context: ContextTypes.DEFAULT_TYPE):
    password = update.message.text.strip()
    try:
        await update.message.delete()
    except Exception:
        pass

    login = context.user_data.get("login_user_login")
    user = db.get_user_by_login(login)
    if not user or not db.verify_password(user, password):
        await update.message.reply_text(
            "❌ Неверный пароль. Попробуйте ещё раз:"
        )
        return LOGIN_PASSWORD

    db.link_chat_id(user["id"], update.effective_chat.id)
    context.user_data.clear()

    has_key = bool(user["uzum_api_key"])
    await update.message.reply_text(
        f"✅ Вход выполнен! Добро пожаловать, {login}!\n\n"
        + (
            "API ключ настроен. Бот следит за вашими заказами."
            if has_key
            else "⚠️ API ключ не настроен. Используйте /setup_api"
        )
    )
    return ConversationHandler.END


async def login_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Вход отменён.")
    return ConversationHandler.END


# ──────────────────────────── /setup_api flow ────────────────────────────────

async def setup_api_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not _is_authenticated(chat_id):
        await update.message.reply_text(
            "🔐 Сначала войдите: /login или зарегистрируйтесь: /register"
        )
        return ConversationHandler.END

    user = db.get_user_by_chat_id(chat_id)
    current = "✅ Ключ уже добавлен" if user["uzum_api_key"] else "❌ Ключ не добавлен"
    await update.message.reply_text(
        f"⚙️ Настройка Uzum API ключа\n{current}\n\n"
        "Введите API ключ из кабинета Uzum Seller:\n"
        "(Кабинет → Настройки → API → Создать токен)\n\n"
        "Для отмены отправьте /cancel"
    )
    return SETUP_API_KEY


async def setup_api_key_received(update: Update, context: ContextTypes.DEFAULT_TYPE):
    api_key = update.message.text.strip()
    try:
        await update.message.delete()
    except Exception:
        pass

    if len(api_key) < 10:
        await update.message.reply_text(
            "❌ Ключ слишком короткий. Введите корректный API ключ:"
        )
        return SETUP_API_KEY

    context.user_data["setup_api_key"] = api_key
    await update.message.reply_text(
        "Введите ID вашего магазина (числовой, например: 100657).\n"
        "Можно найти в URL кабинета Uzum Seller или в настройках.\n\n"
        "Если не знаете — отправьте 0 (бот попробует определить автоматически):"
    )
    return SETUP_SHOP_ID


async def setup_shop_id_received(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    try:
        shop_id = int(text)
    except ValueError:
        await update.message.reply_text(
            "❌ ID магазина должен быть числом. Попробуйте ещё раз:"
        )
        return SETUP_SHOP_ID

    api_key = context.user_data.get("setup_api_key")
    chat_id = update.effective_chat.id

    await update.message.reply_text("🔄 Проверяю API ключ...")

    effective_shop_id = shop_id if shop_id > 0 else SHOP_ID
    ok, err = await asyncio.to_thread(validate_api_key, api_key, effective_shop_id)

    if not ok:
        await update.message.reply_text(
            f"❌ API ключ не работает:\n{err[:300]}\n\n"
            "Проверьте ключ и попробуйте снова. Введите API ключ:"
        )
        context.user_data.pop("setup_api_key", None)
        return SETUP_API_KEY

    user = db.get_user_by_chat_id(chat_id)
    db.set_user_api_key(
        user["id"],
        api_key,
        effective_shop_id if shop_id > 0 else None,
    )
    context.user_data.clear()

    await update.message.reply_text(
        "✅ API ключ сохранён и проверен!\n\n"
        f"🏪 ID магазина: {effective_shop_id}\n\n"
        "Бот начнёт мониторить ваши заказы при следующем опросе.\n"
        "Используйте /orders для просмотра заказов."
    )
    return ConversationHandler.END


async def setup_api_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Настройка API отменена.")
    return ConversationHandler.END


# ──────────────────────────── /logout ────────────────────────────────────────

async def logout_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    user = db.get_user_by_chat_id(chat_id)
    if not user:
        await update.message.reply_text("Вы не авторизованы.")
        return
    db.unlink_chat_id(user["id"])
    await update.message.reply_text(
        "👋 Вы вышли из аккаунта.\n"
        "Для входа используйте /login"
    )


# ──────────────────────────── /profile ───────────────────────────────────────

async def profile_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    user = db.get_user_by_chat_id(chat_id)
    if not user:
        await update.message.reply_text(
            "🔐 Вы не авторизованы. /register или /login"
        )
        return

    api_status = "✅ Настроен" if user["uzum_api_key"] else "❌ Не настроен"
    shop = user["shop_id"] or SHOP_ID
    await update.message.reply_text(
        f"👤 Профиль\n\n"
        f"Логин: {user['login']}\n"
        f"Телефон: {user['phone'] or '—'}\n"
        f"API ключ: {api_status}\n"
        f"ID магазина: {shop}\n"
        f"Зарегистрирован: {user['created_at'][:10]}\n\n"
        "Команды:\n"
        "/setup_api — изменить API ключ\n"
        "/logout — выйти"
    )


# ──────────────────────────── Основные команды ───────────────────────────────

async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    chat_id = update.effective_chat.id

    if context.args and context.args[0].startswith("order_"):
        if not await _require_auth(update):
            return
        oid = context.args[0][6:].strip()
        if oid:
            api_key = _get_user_api_key(chat_id)
            try:
                data = await _fetch_order(oid, api_key)
                text = format_order_detail_message(oid, data)
                await update.message.reply_text(text, reply_markup=_notification_keyboard(oid))
            except Exception as e:
                await update.message.reply_text(f"Ошибка: {e}")
            return

    is_auth = _is_authenticated(chat_id)
    if is_auth:
        has_key = _has_api_key(chat_id)
        user = db.get_user_by_chat_id(chat_id)
        await update.message.reply_text(
            f"👋 Привет, {user['login']}!\n\n"
            "Uzum Seller — уведомления по заказам FBS.\n\n"
            "/orders — список по статусу\n"
            "/order <id> — детали заказа\n"
            "/status — API и настройки\n"
            "/profile — ваш профиль\n"
            "/ping — бот на связи\n"
            + ("" if has_key else "\n⚠️ API ключ не настроен: /setup_api")
        )
    else:
        await update.message.reply_text(
            "👋 Добро пожаловать в Uzum Seller Bot!\n\n"
            "Для начала работы:\n"
            "1. /register — зарегистрироваться\n"
            "2. /login — войти (если уже есть аккаунт)\n\n"
            "После входа добавьте API ключ через /setup_api"
        )


async def ping_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    await update.message.reply_text("✅ Бот работает")


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    if not await _require_auth(update):
        return

    chat_id = update.effective_chat.id
    api_key = _get_user_api_key(chat_id)
    shop_id = _get_user_shop_id(chat_id)

    try:
        await asyncio.to_thread(get_fbs_orders, None, 0, 1, api_key, shop_id)
        api_line = "Uzum API: ✅ отвечает"
    except Exception as e:
        logger.warning("status_cmd: API недоступен: %s", e)
        api_line = f"Uzum API: ❌ {e}"

    pickup = "вкл" if PICKUP_OVERDUE_ENABLED else "выкл"
    await update.message.reply_text(
        f"📡 Статус\n\n{api_line}\n"
        f"Магазин ID: {shop_id}\n"
        f"Интервал опроса: каждые {POLL_SECONDS} с\n"
        f"Просрочка выдачи: {pickup} "
        f"(повтор не чаще раз в {max(1, PICKUP_REMINDER_COOLDOWN_SEC // 3600)} ч)"
    )


async def orders_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    if not await _require_auth(update):
        return
    await update.message.reply_text(
        "Выберите статус заказов:",
        reply_markup=_status_selection_keyboard(),
    )


async def news_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    await update.message.reply_text(
        "📣 Уведомления из правой колонки кабинета Uzum Seller "
        "(вебинары, новости API, митапы) через Seller OpenAPI недоступны.\n\n"
        "Официальные каналы:\n"
        "https://t.me/MarketplaceUzum\n"
        "https://t.me/umarket_business_bot",
        disable_web_page_preview=False,
    )


async def order_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    if not await _require_auth(update):
        return
    if not context.args:
        await update.message.reply_text("Укажите номер заказа: /order 123456")
        return
    order_id = context.args[0].strip()
    api_key = _get_user_api_key(update.effective_chat.id)
    try:
        data = await _fetch_order(order_id, api_key)
        text = format_order_detail_message(order_id, data)
        await update.message.reply_text(text, reply_markup=_notification_keyboard(order_id))
    except Exception as e:
        logger.warning("order_cmd: %s", e)
        await update.message.reply_text(f"Не удалось получить заказ: {e}")


# ──────────────────────────── Callback handlers ──────────────────────────────

async def order_detail_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data or not query.data.startswith("od:"):
        return
    order_id = query.data[3:].strip()
    if not order_id:
        await query.answer("Некорректный ID", show_alert=False)
        return
    await query.answer()

    chat_id = update.effective_chat.id
    api_key = _get_user_api_key(chat_id)
    if not api_key:
        if query.message:
            await query.message.reply_text("🔐 Нет API ключа. Используйте /setup_api")
        return
    try:
        data = await _fetch_order(order_id, api_key)
        text = format_order_detail_message(order_id, data)
        if query.message:
            await query.message.reply_text(text, reply_markup=_notification_keyboard(order_id))
    except Exception as e:
        logger.warning("order_detail_callback: %s", e)
        if query.message:
            await query.message.reply_text(f"Не удалось загрузить заказ {order_id}: {e}")


async def orders_by_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    await query.answer()
    status = query.data or ""
    if status not in STATUS_NAMES:
        await query.edit_message_text("Неизвестный статус")
        return
    chat_id = update.effective_chat.id
    api_key = _get_user_api_key(chat_id)
    shop_id = _get_user_shop_id(chat_id)
    if not api_key:
        await query.edit_message_text("🔐 Нет API ключа. Используйте /setup_api")
        return
    try:
        await _show_orders_page(query, status, 0, api_key, shop_id)
    except Exception as e:
        logger.warning("orders_by_status: %s", e)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 К статусам", callback_data=ORDERS_MENU_CALLBACK)]])
        await query.edit_message_text(f"⚠️ Ошибка: {_orders_list_error_text(str(e))}", reply_markup=kb)


async def orders_page_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data:
        return
    m = re.match(ORDERS_PAGE_PATTERN, query.data)
    if not m:
        return
    status, page_s = m.group(1), m.group(2)
    page = int(page_s)
    await query.answer()
    if status not in STATUS_NAMES:
        await query.answer("Неизвестный статус", show_alert=True)
        return
    chat_id = update.effective_chat.id
    api_key = _get_user_api_key(chat_id)
    shop_id = _get_user_shop_id(chat_id)
    if not api_key:
        await query.edit_message_text("🔐 Нет API ключа. Используйте /setup_api")
        return
    try:
        await _show_orders_page(query, status, page, api_key, shop_id)
    except Exception as e:
        logger.warning("orders_page_callback: %s", e)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 К статусам", callback_data=ORDERS_MENU_CALLBACK)]])
        await query.edit_message_text(f"⚠️ Ошибка: {_orders_list_error_text(str(e))}", reply_markup=kb)


async def orders_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    await query.answer()
    await query.edit_message_text(
        "Выберите статус заказов:",
        reply_markup=_status_selection_keyboard(),
    )


async def noop_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if q:
        await q.answer()


# ──────────────────────────── Orders display ─────────────────────────────────

def _status_selection_keyboard() -> InlineKeyboardMarkup:
    keyboard = [
        [InlineKeyboardButton(STATUS_NAMES["CREATED"], callback_data="CREATED")],
        [InlineKeyboardButton(STATUS_NAMES["PACKING"], callback_data="PACKING")],
        [InlineKeyboardButton(STATUS_NAMES["PENDING_DELIVERY"], callback_data="PENDING_DELIVERY")],
        [InlineKeyboardButton(STATUS_NAMES["DELIVERED_TO_CUSTOMER_DELIVERY_POINT"], callback_data="DELIVERED_TO_CUSTOMER_DELIVERY_POINT")],
        [InlineKeyboardButton(STATUS_NAMES["CANCELED"], callback_data="CANCELED")],
        [InlineKeyboardButton(STATUS_NAMES["RETURNED"], callback_data="RETURNED")],
    ]
    return InlineKeyboardMarkup(keyboard)


def _orders_nav_keyboard(status: str, page: int, total: int | None, batch_len: int) -> InlineKeyboardMarkup:
    size = ORDERS_LIST_PAGE_SIZE
    back = page > 0
    if total is not None:
        forward = (page + 1) * size < total
        n_pages = max(1, (total + size - 1) // size)
        mid = f"{page + 1}/{n_pages}"
    else:
        forward = batch_len >= size
        mid = f"·{page + 1}·"
    nav: list[InlineKeyboardButton] = []
    if back:
        nav.append(InlineKeyboardButton("◀ Назад", callback_data=f"pg:{status}:{page - 1}"))
    if back or forward:
        nav.append(InlineKeyboardButton(mid, callback_data=NOP_CALLBACK))
    if forward:
        nav.append(InlineKeyboardButton("Вперёд ▶", callback_data=f"pg:{status}:{page + 1}"))
    rows: list[list[InlineKeyboardButton]] = []
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton("🔙 К статусам", callback_data=ORDERS_MENU_CALLBACK)])
    return InlineKeyboardMarkup(rows)


def _orders_list_error_text(err: str) -> str:
    if "429" in err or "Too Many Requests" in err:
        return (
            "Лимит запросов Uzum (429). Подождите минуту.\n"
            "В .env: ORDER_PAGE_DELAY_SEC=0.8, GET_ORDER_CONCURRENCY=1, ORDERS_LIST_PAGE_SIZE=10."
        )
    return err


async def _show_orders_page(query, status: str, page: int, api_key: str, shop_id: int) -> None:
    if status not in STATUS_NAMES:
        await query.edit_message_text("Неизвестный статус")
        return

    fallback_kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 К статусам", callback_data=ORDERS_MENU_CALLBACK)]])
    try:
        data = await asyncio.to_thread(get_fbs_orders, status, page, ORDERS_LIST_PAGE_SIZE, api_key, shop_id)
        orders, total = parse_fbs_orders_response(data)
    except Exception as e:
        logger.warning("orders list %s p=%s: %s", status, page, e)
        await query.edit_message_text(
            f"⚠️ Ошибка: {_orders_list_error_text(str(e))}",
            reply_markup=fallback_kb,
        )
        return

    if not orders:
        if page > 0:
            await _show_orders_page(query, status, 0, api_key, shop_id)
            return
        await query.edit_message_text("📦 Заказов нет", reply_markup=fallback_kb)
        return

    title = STATUS_NAMES.get(status, status)
    lines: list[str] = [f"{title}\n"]
    if total is not None:
        lines.append(f"Всего: {total} (по {ORDERS_LIST_PAGE_SIZE} в сообщении)\n")
    else:
        lines.append(f"Страница {page + 1}\n")

    row_orders = [o for o in orders if o.get("orderId") or o.get("id")]
    hints = await asyncio.gather(
        *[_product_hint_for_list(str(o.get("orderId") or o.get("id")), o, api_key) for o in row_orders]
    )
    for o, product in zip(row_orders, hints):
        order_id = o.get("orderId") or o.get("id")
        price = o.get("price", 0)
        date = _order_datetime_for_display(o)
        lines.append(
            f"🧾 ID: {order_id}\n"
            f"🛍 {product or '—'}\n"
            f"💰 {price} сум\n"
            f"📅 {date or '—'}\n"
        )

    text = "\n".join(lines)
    if len(text) > MessageLimit.MAX_TEXT_LENGTH - 64:
        text = text[:MessageLimit.MAX_TEXT_LENGTH - 120] + "\n…"

    kb = _orders_nav_keyboard(status, page, total, len(orders))
    await query.edit_message_text(text, reply_markup=kb)


# ──────────────────────────── post_init & main ───────────────────────────────

async def post_init(app: Application) -> None:
    await app.bot.set_my_commands(
        [
            BotCommand("start", "Главная"),
            BotCommand("register", "Регистрация"),
            BotCommand("login", "Войти"),
            BotCommand("logout", "Выйти"),
            BotCommand("profile", "Мой профиль"),
            BotCommand("setup_api", "Настроить API ключ Uzum"),
            BotCommand("orders", "Список заказов"),
            BotCommand("order", "Заказ по ID"),
            BotCommand("status", "Статус и API"),
            BotCommand("ping", "Бот на связи"),
            BotCommand("news", "Новости Uzum"),
        ]
    )
    asyncio.create_task(order_worker(app))
    logger.info("Uzum Seller Bot запущен (multi-tenant режим)")


def main() -> None:
    validate_config()
    app = Application.builder().token(TELEGRAM_TOKEN).post_init(post_init).build()

    # Регистрация
    reg_conv = ConversationHandler(
        entry_points=[CommandHandler("register", register_cmd)],
        states={
            REG_PHONE: [MessageHandler(filters.CONTACT, reg_phone_received)],
            REG_LOGIN: [MessageHandler(filters.TEXT & ~filters.COMMAND, reg_login_received)],
            REG_PASSWORD: [MessageHandler(filters.TEXT & ~filters.COMMAND, reg_password_received)],
            REG_PASSWORD_CONFIRM: [MessageHandler(filters.TEXT & ~filters.COMMAND, reg_password_confirm)],
        },
        fallbacks=[CommandHandler("cancel", register_cancel)],
    )

    # Вход
    login_conv = ConversationHandler(
        entry_points=[CommandHandler("login", login_cmd)],
        states={
            LOGIN_LOGIN: [MessageHandler(filters.TEXT & ~filters.COMMAND, login_login_received)],
            LOGIN_PASSWORD: [MessageHandler(filters.TEXT & ~filters.COMMAND, login_password_received)],
        },
        fallbacks=[CommandHandler("cancel", login_cancel)],
    )

    # Настройка API
    setup_conv = ConversationHandler(
        entry_points=[CommandHandler("setup_api", setup_api_cmd)],
        states={
            SETUP_API_KEY: [MessageHandler(filters.TEXT & ~filters.COMMAND, setup_api_key_received)],
            SETUP_SHOP_ID: [MessageHandler(filters.TEXT & ~filters.COMMAND, setup_shop_id_received)],
        },
        fallbacks=[CommandHandler("cancel", setup_api_cancel)],
    )

    app.add_handler(reg_conv)
    app.add_handler(login_conv)
    app.add_handler(setup_conv)

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("ping", ping_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("orders", orders_cmd))
    app.add_handler(CommandHandler("news", news_cmd))
    app.add_handler(CommandHandler("order", order_cmd))
    app.add_handler(CommandHandler("logout", logout_cmd))
    app.add_handler(CommandHandler("profile", profile_cmd))

    app.add_handler(CallbackQueryHandler(order_detail_callback, pattern=ORDER_DETAIL_CALLBACK_PATTERN))
    app.add_handler(CallbackQueryHandler(noop_callback, pattern=f"^{NOP_CALLBACK}$"))
    app.add_handler(CallbackQueryHandler(orders_menu_callback, pattern=f"^{ORDERS_MENU_CALLBACK}$"))
    app.add_handler(CallbackQueryHandler(orders_page_callback, pattern=ORDERS_PAGE_PATTERN))
    app.add_handler(CallbackQueryHandler(orders_by_status, pattern=CALLBACK_PATTERN))

    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
