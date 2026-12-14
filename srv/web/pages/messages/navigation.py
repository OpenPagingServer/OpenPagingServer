from urllib.parse import unquote, urlencode

from flask import request


DEFAULT_RETURN_PATH = "/messages/"


def message_return_path(value=None):
    if value is None:
        value = request.args.get("returnto", DEFAULT_RETURN_PATH)
    decoded = unquote(value)
    if (
        not decoded.startswith("/") or not value.startswith("/") or decoded.startswith("//")
        or "\\" in decoded or any(ord(char) < 32 or ord(char) == 127 for char in decoded)
    ):
        return DEFAULT_RETURN_PATH
    return value


def message_url(path, return_path, **params):
    if return_path != DEFAULT_RETURN_PATH:
        params["returnto"] = return_path
    return f"{path}?{urlencode(params)}" if params else path
