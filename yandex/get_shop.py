"""Скрипт проверки FBS orders API (токены только в .env)."""

import json

from config import validate_config
from uzum_api import get_fbs_orders

if __name__ == "__main__":
    validate_config()
    data = get_fbs_orders(page=0, size=10)
    txt = json.dumps(data, ensure_ascii=False, indent=2)
    print(txt[:4000])
    if len(txt) > 4000:
        print("\n… обрезано")
