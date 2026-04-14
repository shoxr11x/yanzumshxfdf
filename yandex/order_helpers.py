"""Разбор ответов Uzum по заказам: позиции, дедлайн выдачи, текст деталки."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

MAX_DETAIL_TEXT = 3900

_DEADLINE_KEYS = (
    "customerPickupDeadline",
    "pickupDeadline",
    "deliveryDeadline",
    "customerMustPickupBefore",
    "dateCustomerMustPickupBefore",
    "pickupBefore",
    "storageDeadline",
    "pickupExpirationDate",
    "maxStorageDate",
    "issueDeadline",
)

_ITEM_LIST_KEYS = (
    "items",
    "orderItems",
    "lines",
    "orderLines",
    "products",
    "orderProducts",
    "skuItems",
    "basketItems",
    "fbsOrderItems",
    "purchaseItems",
    "lineItems",
)

_ITEM_MARKER_KEYS = frozenset(
    (
        "quantity",
        "qty",
        "sku",
        "productName",
        "title",
        "offerId",
        "productId",
        "article",
        "vendorCode",
        "barcode",
        "nmId",
        "characteristic",
    )
)


def unwrap_order_dict(data: Any) -> dict | None:
    """Достаёт объект заказа из ответа API (список или деталка)."""
    if not isinstance(data, dict):
        return None
    payload = data.get("payload")
    if isinstance(payload, dict):
        inner = payload.get("order") or payload.get("orderDto") or payload.get("data")
        if isinstance(inner, dict):
            return inner
        if any(k in payload for k in ("orderId", "id", "status", "items")):
            return payload
    inner = data.get("order") or data.get("data")
    if isinstance(inner, dict):
        return inner
    if any(k in data for k in ("orderId", "id", "status")):
        return data
    return None


def _iter_item_dicts(order: dict, seen: set[int] | None = None):
    if seen is None:
        seen = set()
    if not isinstance(order, dict):
        return
    basket = order.get("basket")
    if isinstance(basket, dict):
        yield from _iter_item_dicts(basket, seen)
    delivery = order.get("delivery")
    if isinstance(delivery, dict):
        yield from _iter_item_dicts(delivery, seen)

    for key in _ITEM_LIST_KEYS:
        val = order.get(key)
        if isinstance(val, list):
            for it in val:
                if isinstance(it, dict):
                    i = id(it)
                    if i not in seen:
                        seen.add(i)
                        yield it
    for key, val in order.items():
        if key in _ITEM_LIST_KEYS or not isinstance(val, list) or not val:
            continue
        if not isinstance(val[0], dict):
            continue
        d0 = val[0]
        if not any(k in d0 for k in _ITEM_MARKER_KEYS):
            continue
        for it in val:
            if isinstance(it, dict):
                i = id(it)
                if i not in seen:
                    seen.add(i)
                    yield it


def _item_name(it: dict) -> str:
    pr = it.get("product")
    if isinstance(pr, dict):
        for k in ("name", "title", "productName", "productTitle"):
            v = pr.get(k)
            if v and str(v).strip():
                return str(v).strip()
    return str(
        it.get("productName")
        or it.get("productTitle")
        or it.get("title")
        or it.get("name")
        or it.get("offerTitle")
        or it.get("itemName")
        or ""
    ).strip()


def _item_code(it: dict) -> str:
    off = it.get("offer")
    if isinstance(off, dict):
        for k in ("sku", "vendorCode", "article", "offerId", "productSku"):
            v = off.get(k)
            if v and str(v).strip():
                return str(v).strip()
    return str(
        it.get("sku")
        or it.get("article")
        or it.get("vendorCode")
        or it.get("productSku")
        or it.get("offerId")
        or it.get("barcode")
        or ""
    ).strip()


def _item_qty(it: dict) -> Any:
    return (
        it.get("quantity")
        or it.get("qty")
        or it.get("count")
        or it.get("amount")
        or it.get("productQuantity")
        or 1
    )


def _qty_str(q: Any) -> str:
    try:
        return str(int(q))
    except (TypeError, ValueError):
        return str(q)


def format_item_line(it: dict) -> str:
    """Одна позиция: наименование, артикул/SKU, количество."""
    name = _item_name(it)
    code = _item_code(it)
    q_str = _qty_str(_item_qty(it))
    if name and code and code.lower() not in name.lower():
        return f"{name} ({code}) — {q_str} шт"
    if name:
        return f"{name} — {q_str} шт"
    if code:
        return f"{code} — {q_str} шт"
    return f"— — {q_str} шт"


def format_items_preview(order: dict | None, max_lines: int = 2) -> str:
    """Кратко состава для уведомления (несколько позиций с названиями)."""
    if not order:
        return ""
    chunks: list[str] = []
    for it in _iter_item_dicts(order):
        chunks.append(format_item_line(it))
        if len(chunks) >= max_lines:
            break
    return "\n".join(chunks) if chunks else ""


def _hint_from_composition_fields(order: dict) -> str:
    for key in (
        "composition",
        "compositionDescription",
        "itemsDescription",
        "orderComposition",
        "productComposition",
    ):
        v = order.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip().replace("\n", " ")[:200]
    return ""


def order_short_product_hint(order: dict | None) -> str:
    """Одна строка для списка заказов: первый товар (+ещё N)."""
    if not order:
        return ""
    comp = _hint_from_composition_fields(order)
    if comp:
        return comp
    items = list(_iter_item_dicts(order))
    if items:
        first = format_item_line(items[0])
        if len(items) == 1:
            return first[:200]
        return f"{first[:120]} (+ещё {len(items) - 1})"
    for key in (
        "productTitle",
        "productName",
        "title",
        "orderTitle",
        "firstProductTitle",
        "skuTitle",
        "firstSkuTitle",
    ):
        v = order.get(key)
        if v and str(v).strip():
            return str(v).strip()[:200]
    for key in (
        "sku",
        "productSku",
        "vendorCode",
        "article",
        "offerSku",
        "firstSku",
        "mainSku",
    ):
        v = order.get(key)
        if v and str(v).strip():
            return str(v).strip()[:120]
    for k, v in order.items():
        if not isinstance(k, str) or not isinstance(v, str):
            continue
        lk = k.lower()
        if ("sku" in lk or "article" in lk or "vendor" in lk) and len(v.strip()) > 2:
            return v.strip()[:120]
    return ""


def parse_datetime_utc(value: Any) -> datetime | None:
    """Парсит дату/время в timezone-aware UTC."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OSError, ValueError, OverflowError):
            return None
    if not isinstance(value, str):
        value = str(value)
    s = value.strip()
    if not s:
        return None
    s_iso = s.replace("Z", "+00:00")
    if "," in s and "T" not in s and s[0].isdigit():
        part = s.replace(",", " ", 1).strip()
        for fmt in ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M"):
            try:
                dt_naive = datetime.strptime(part[:19], fmt)
                return dt_naive.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
    try:
        dt = datetime.fromisoformat(s_iso)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def pickup_deadline_utc(order: dict) -> datetime | None:
    for key in _DEADLINE_KEYS:
        if key in order and order[key] not in (None, ""):
            dt = parse_datetime_utc(order[key])
            if dt:
                return dt
    nested = order.get("delivery")
    if isinstance(nested, dict):
        d = pickup_deadline_utc(nested)
        if d:
            return d
    for k, v in order.items():
        if not isinstance(k, str):
            continue
        lk = k.lower()
        if "deadline" in lk and v not in (None, ""):
            dt = parse_datetime_utc(v)
            if dt:
                return dt
    return None


def format_order_detail_message(order_id: str, api_response: dict) -> str:
    """Человекочитаемая деталка заказа для Telegram."""
    o = unwrap_order_dict(api_response) or {}
    parts: list[str] = [f"📄 Заказ {order_id}", ""]
    for key in ("status", "price", "orderId", "id"):
        if key in o and o[key] is not None:
            parts.append(f"{key}: {o[key]}")
    dl = pickup_deadline_utc(o)
    if dl:
        local = dl.astimezone()
        parts.append(f"⏰ Срок выдачи: {local.strftime('%d.%m.%Y %H:%M')}")
    comp = format_items_preview(o, max_lines=25)
    if comp:
        parts.extend(["", "🛍 Товары:", comp])
    text = "\n".join(parts)
    if len(text) > MAX_DETAIL_TEXT:
        text = text[: MAX_DETAIL_TEXT - 3] + "…"
    return text
