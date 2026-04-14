from collections.abc import Iterator
import logging
import time

import requests
from config import (
    BASE_URL,
    MAX_ORDER_PAGES,
    ORDER_PAGE_DELAY_SEC,
    ORDER_PAGE_SIZE,
    REQUEST_TIMEOUT,
    SHOP_ID,
    UZUM_API_KEY,
    UZUM_RETRY_BASE_SEC,
    UZUM_RETRY_MAX,
)

_session = requests.Session()
logger = logging.getLogger(__name__)


def _auth_header(api_key: str | None = None) -> str:
    key = api_key or UZUM_API_KEY
    if not key:
        raise RuntimeError("UZUM_API_KEY не задан")
    key = key.strip()
    if key.lower().startswith("bearer "):
        return key
    return key


def _retry_after_seconds(response: requests.Response) -> float | None:
    h = response.headers.get("Retry-After")
    if not h:
        return None
    try:
        return float(h)
    except ValueError:
        return None


def _get_with_retry(url: str, *, headers: dict, params: dict | None, label: str):
    """GET с ожиданием при 429 / 503 (Too Many Requests / лимит)."""
    last: requests.Response | None = None
    for attempt in range(UZUM_RETRY_MAX + 1):
        r = _session.get(url, headers=headers, params=params, timeout=REQUEST_TIMEOUT)
        last = r
        if r.status_code not in (429, 503):
            return r
        if attempt >= UZUM_RETRY_MAX:
            break
        wait = _retry_after_seconds(r)
        if wait is None:
            wait = UZUM_RETRY_BASE_SEC * (2**attempt)
        wait = max(0.5, min(wait, 120.0))
        logger.warning(
            "Uzum %s → HTTP %s, пауза %.1f c (повтор %s/%s)",
            label,
            r.status_code,
            wait,
            attempt + 1,
            UZUM_RETRY_MAX,
        )
        time.sleep(wait)
    return last


def _check_response(r: requests.Response, label: str) -> None:
    if not r.ok:
        snippet = (r.text or "")[:800].replace("\n", " ")
        logger.error(
            "Uzum %s %s → %s: %s",
            label,
            r.url,
            r.status_code,
            snippet or "(пустой body)",
        )
        r.raise_for_status()


def get_fbs_orders(
    status=None,
    page=0,
    size=50,
    api_key: str | None = None,
    shop_id: int | None = None,
):
    url = f"{BASE_URL}/v2/fbs/orders"

    headers = {
        "Authorization": _auth_header(api_key),
        "Content-Type": "application/json",
    }

    params = {
        "shopIds": shop_id or SHOP_ID,
        "page": page,
        "size": size,
    }

    if status:
        params["status"] = status

    r = _get_with_retry(url, headers=headers, params=params, label="fbs/orders")
    _check_response(r, "fbs/orders")
    return r.json()


def parse_fbs_orders_response(data: dict) -> tuple[list[dict], int | None]:
    """Заказы из ответа v2/fbs/orders и общее число (если API отдало)."""
    p = data.get("payload") or {}
    orders = p.get("orders") or []
    if not isinstance(orders, list):
        orders = []
    total: int | None = None
    for key in ("totalElements", "totalCount", "total", "totalItems"):
        v = p.get(key)
        if isinstance(v, int):
            total = v
            break
    if total is None and isinstance(p.get("page"), dict):
        pg = p["page"]
        for key in ("totalElements", "total"):
            v = pg.get(key)
            if isinstance(v, int):
                total = v
                break
    return orders, total


def iter_fbs_orders_pages(
    status=None,
    page_size: int | None = None,
    api_key: str | None = None,
    shop_id: int | None = None,
) -> Iterator[dict]:
    """Все заказы по страницам (для мониторинга и синхронизации)."""
    size = page_size if page_size is not None else ORDER_PAGE_SIZE
    for page in range(MAX_ORDER_PAGES):
        data = get_fbs_orders(
            status=status, page=page, size=size, api_key=api_key, shop_id=shop_id
        )
        orders, _ = parse_fbs_orders_response(data)
        yield from orders
        if len(orders) < size:
            break
        if ORDER_PAGE_DELAY_SEC > 0:
            time.sleep(ORDER_PAGE_DELAY_SEC)


def get_order(
    order_id,
    api_key: str | None = None,
):
    url = f"{BASE_URL}/v1/fbs/order/{order_id}"

    headers = {
        "Authorization": _auth_header(api_key),
        "Content-Type": "application/json",
    }

    r = _get_with_retry(
        url, headers=headers, params=None, label=f"order/{order_id}"
    )
    _check_response(r, "fbs/order")
    return r.json()


def validate_api_key(api_key: str, shop_id: int | None = None) -> tuple[bool, str]:
    """Проверяет API ключ — делает тестовый запрос. Возвращает (ok, error_message)."""
    try:
        get_fbs_orders(page=0, size=1, api_key=api_key, shop_id=shop_id)
        return True, ""
    except Exception as e:
        return False, str(e)