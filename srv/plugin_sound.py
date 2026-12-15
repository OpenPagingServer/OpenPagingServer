"""Plugin client for the endpoint manager's shared PCM audio paths."""
import base64
import hmac
import json
import os


MAX_FRAMES = 8
TOKEN_ENV = "OPS_PLUGIN_SOUND_TOKEN"
runtime_token = ""


def authorized_request(parts):
    return (len(parts) == 3 and runtime_token
            and hmac.compare_digest(parts[1].encode(), runtime_token.encode()))


def sound_call(command):
    from srv.web.app import endpoint_ipc

    secret = os.environ.get(TOKEN_ENV)
    if not secret:
        raise ValueError("The plugin sound card runtime is unavailable.")
    payload = {"op": command["op"]}
    if command["op"] != "sound.list":
        payload["id"] = command.get("id")
    if command["op"] == "sound.record":
        payload["frames"] = command.get("frames", 1)
    elif command["op"] == "sound.play":
        payload["base64"] = command.get("base64")
    token = base64.b64encode(json.dumps(payload).encode()).decode("ascii")
    if len(token) > 60000:
        raise ValueError("The sound card request is too large.")
    response = endpoint_ipc(f"PLUGIN_SOUND {secret} {token}")
    if not response.get("ok"):
        raise ValueError(response.get("error") or "The sound card operation failed.")
    return response["result"]
