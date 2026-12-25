"""Validate bearer tokens before sending a request."""


def auth_headers(key):
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        raise ValueError("请检查 API 密钥格式")
    return {"Authorization": "Bearer " + key}
