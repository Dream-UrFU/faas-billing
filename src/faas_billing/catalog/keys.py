"""API-ключи функций.

Ключ показывается один раз в ответе POST /v1/functions. В БД хранится только sha256 от него,
поэтому получить ключ повторно нельзя, а утечка таблицы не раскрывает ключи.
"""

import hashlib
import secrets

API_KEY_PREFIX = "fb_live_"


def new_api_key() -> str:
    """Случайный ключ: префикс и 32 шестнадцатеричных символа (128 бит)."""
    return API_KEY_PREFIX + secrets.token_hex(16)


def hash_api_key(api_key: str) -> bytes:
    return hashlib.sha256(api_key.encode("utf-8")).digest()
