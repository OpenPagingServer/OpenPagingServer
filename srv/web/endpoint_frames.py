import re
from html import escape

from flask import Response

from srv.web.branding import ACCENT_COLORS, accent_color_key


ENDPOINT_FRAME_SCRIPT = '<script src="/assets/endpoint-frame.js" defer></script>'
STYLE_BLOCK = re.compile(r"(<style\b[^>]*>)(.*?)(</style\s*>)", re.IGNORECASE | re.DOTALL)


def endpoint_frame_response(title, body, active="endpoints", user=None, status=200, *, head=""):
    from srv.web.app import resolve_color_scheme_css

    user = user or {}
    theme = str(user.get("theme") or "system").strip().lower()
    if theme not in {"light", "dark"}:
        theme = "system"
    scheme = "light dark" if theme == "system" else theme
    accent, hover, on_accent = ACCENT_COLORS[accent_color_key(user.get("accent_color"))]

    def themed_style(match):
        return match[1] + resolve_color_scheme_css(match[2], theme) + match[3]

    head = STYLE_BLOCK.sub(themed_style, head)
    body = STYLE_BLOCK.sub(themed_style, body)
    return Response(
        f"""<!DOCTYPE html>
<html lang="en" data-theme="{theme}" style="color-scheme:{scheme};--ops-accent:{accent};--ops-accent-hover:{hover};--ops-on-accent:{on_accent}">
<head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(str(title or ""))}</title>
<link rel="stylesheet" href="/assets/theme.css?theme={theme}">
<link rel="stylesheet" href="/assets/fontawesome/css/all.min.css">
<style>
body{{margin:0;font-family:var(--ops-ui-font, Tahoma,sans-serif);background:light-dark(#fff,#1e1e1e);color:light-dark(#202124,#e0e0e0)}}
#ops-endpoint-frame-content{{display:flow-root}}
</style>
{head}{ENDPOINT_FRAME_SCRIPT}
</head>
<body><div id="ops-endpoint-frame-content">{body}</div></body>
</html>""",
        status=status,
        mimetype="text/html",
    )
