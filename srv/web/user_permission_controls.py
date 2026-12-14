"""Shared user permission controls for account and identity settings."""

from srv.bell_feature import bells_enabled
from srv.web import app as web


ACCOUNT_ROLES = (("admin", "Administrator"), ("user", "User"), ("receiver", "Receiver"))
REGISTRATION_ROLES = tuple((key, label) for key, label in ACCOUNT_ROLES if key != "admin")

STYLE = """
.permission-disclosure { border:none; background:transparent; }
.permission-disclosure summary { list-style:none; display:flex; align-items:center; justify-content:space-between; gap:12px; cursor:pointer; color:#5f6368; font-size:1.02em; font-weight:500; }
.permission-disclosure summary::-webkit-details-marker { display:none; }
.permission-disclosure summary i { transition:transform .2s ease; color:#5f6368; }
.permission-disclosure[open] summary i { transform:rotate(180deg); }
.permission-disclosure-body { margin-top:14px; }
.permission-stack { display:flex; flex-direction:column; gap:12px; }
.permission-stack + .permission-stack { margin-top:12px; }
.permission-block { border:1px solid #d8dee6; border-radius:12px; background:#f8f9fa; padding:12px; }
.permission-block-title { font-size:.82em; font-weight:600; letter-spacing:.04em; text-transform:uppercase; color:#5f6368; margin-bottom:10px; }
.permission-choice-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(190px,100%),1fr)); gap:10px; }
.permission-choice { display:flex; align-items:flex-start; gap:12px; padding:10px 12px; border:1px solid #dadce0; border-radius:10px; background:#fff; color:#3c4043; }
@media (prefers-color-scheme:dark) {
    .permission-block { border-color:#333; background:#1b1d20; }
    .permission-block-title { color:#bbb; }
    .permission-disclosure summary, .permission-disclosure summary i { color:#e0e0e0; }
    .permission-choice { border-color:#3c4043; background:#202124; color:#e0e0e0; }
}
"""


def role_options(choices, selected):
    return "".join(
        f'<option value="{web.h(key)}" data-permission-mode="{web.role_permission_mode(key)}"'
        f'{" selected" if key == selected else ""}{" hidden" if hidden else ""}>{web.h(label)}</option>'
        for key, label, hidden in choices
    )


def builtin_sections():
    labels = dict(web.USER_PERMISSION_LABELS)
    sections = (
        ("Features", ("paging", "messages", "history", "bells", "wake-up-calls", "assets")),
        ("Message Administration", ("messages-add", "messages-edit", "messages-delete")),
        ("Management", ("asset-edit", "groups-manage", "broadcasts-manage", "call-recordings")),
    )
    return [(title, [(key, labels[key]) for key in keys]) for title, keys in sections]


def unavailable_permissions(settings):
    return {
        key for key, available in (
            ("bells", bells_enabled(settings)),
            ("wake-up-calls", web.wakeup_feature_available(settings)),
            ("call-recordings", web.call_recording_available(settings)),
        ) if not available
    }


def plugin_choices(package):
    scope = f"{package.key}/{package.digest}"
    return [(f"{scope}/{key}", label) for key, label in package.user_permissions.items()]


def plugin_permission_section(blocks):
    if not blocks:
        return ""
    return f'<div class="permission-stack"><div class="info-label">Plugin Permissions</div>{blocks}</div>'


def permission_block(title, choices, selected=(), *, name=None, data_attribute=None, hidden=(), extra=""):
    def checkbox(key, label):
        attr = f' name="{web.h(name)}"' if name else ""
        if data_attribute:
            attr += f' {data_attribute}="{web.h(key)}"'
        checked = " checked" if key in selected or "all" in selected else ""
        visibility = ' hidden style="display:none"' if key in hidden else ""
        return (f'<label class="permission-choice md-checkbox-container"{visibility}>'
                f'<input type="checkbox" value="{web.h(key)}"{attr}{checked}>'
                f'<span class="md-checkmark"></span><span class="md-checkbox-text">{web.h(label)}</span></label>')

    items = "".join(checkbox(key, label) for key, label in choices)
    return (f'<div class="permission-block"><div class="permission-block-title">{web.h(title)}</div>'
            f'{extra}<div class="permission-choice-grid">{items}</div></div>') if items else ""


def builtin_blocks(selected=(), *, name=None, data_attribute=None, hidden=(), omit_hidden=False):
    return "".join(
        permission_block(title, [(key, label) for key, label in choices if not omit_hidden or key not in hidden],
                         selected, name=name, data_attribute=data_attribute, hidden=hidden)
        for title, choices in builtin_sections()
    )
