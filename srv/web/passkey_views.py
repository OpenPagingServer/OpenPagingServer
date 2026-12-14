"""Shared passkey list and deletion confirmation for account editors."""

from base64 import urlsafe_b64encode

from srv.web.app import h
from srv.web.login_style import versioned_asset_url
from srv.web.passkeys import passkey_list


PASSKEY_DIALOG_STYLE = """
.passkey-dialog { box-sizing:border-box; width:min(460px, calc(100% - 32px)); border:0; color:inherit; }
.passkey-dialog:not([open]) { display:none; }
.passkey-dialog::backdrop { background:rgba(0,0,0,0.55); }
.passkey-dialog-backdrop { position:fixed; inset:0; z-index:2200; background:rgba(0,0,0,0.55); }
.passkey-dialog-fallback[open] {
    display:block; position:fixed; inset:0; z-index:2201; margin:auto;
    height:fit-content; max-height:calc(100vh - 32px); overflow:auto;
}
.passkey-dialog .error { margin:12px 0 0; }
.passkey-dialog .error:empty { display:none; }
.passkey-list { list-style:none; margin:12px 0; padding:0; }
.passkey-list li { padding:10px 0; overflow-wrap:anywhere; }
.passkey-list li + li { border-top:1px solid var(--ops-border, #8885); }
.passkey-list .token-meta { display:block; margin-top:4px; }
.passkey-list-item { display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:10px 16px; }
.passkey-delete-button {
    display:inline-grid; place-items:center; width:36px; height:36px; padding:0;
    border:0; border-radius:50%; background:transparent; color:#dc404a; cursor:pointer; font-size:1em;
}
.passkey-delete-button:hover { background:rgba(220,64,74,.12); }
.passkey-delete-button:focus-visible { outline:2px solid currentColor; outline-offset:2px; }
.passkey-list button[hidden] { display:none; }
.passkey-delete-label { overflow-wrap:anywhere; }
"""


def passkey_script():
    return f'<script defer src="{h(versioned_asset_url("passkeys.js"))}"></script>'


def render_passkey_list(user_id, format_datetime, *, delete_url="", return_url="", delete_action="delete"):
    rows = passkey_list(user_id)
    if not rows:
        return '<p class="muted">No passkeys added yet.</p>'

    items = []
    for row in rows:
        label = row["label"]
        action = ""
        if delete_url:
            key_id = urlsafe_b64encode(row["credential_id"]).decode("ascii")
            action = (
                f'<button class="passkey-delete-button" type="button" aria-label="Delete passkey {h(label)}" title="Delete passkey" '
                f'aria-haspopup="dialog" aria-controls="delete-passkey-dialog" data-passkey-delete="{key_id}" '
                f'data-rp-id="{h(row["rp_id"])}" data-label="{h(label)}" hidden>'
                '<i class="fa-solid fa-trash" aria-hidden="true"></i></button>'
            )
        items.append(
            f'<li class="passkey-list-item"><div><strong>{h(label)}</strong>'
            f'<span class="token-meta">{h(row["rp_id"])} · Added {h(format_datetime(row["created_at"]))} · '
            f'Last used {h(format_datetime(row["last_used_at"]))}</span></div>{action}</li>'
        )
    listing = '<ul class="passkey-list">' + "".join(items) + '</ul>'
    if not delete_url:
        return listing

    return listing + f"""
    <dialog id="delete-passkey-dialog" class="token-modal passkey-dialog" role="dialog" aria-modal="true"
            aria-labelledby="delete-passkey-title" aria-describedby="delete-passkey-description">
        <h3 id="delete-passkey-title">Delete passkey</h3>
        <p id="delete-passkey-description">Confirm your password to delete <strong class="passkey-delete-label"></strong>.</p>
        <form action="{h(delete_url)}" method="post" data-action="{h(delete_action)}" data-return-url="{h(return_url)}">
            <input type="hidden" name="credential_id">
            <input type="hidden" name="rp_id">
            <div class="field">
                <label for="delete-passkey-password">Your current password</label>
                <input id="delete-passkey-password" name="password" type="password" autocomplete="current-password" required autofocus>
            </div>
            <div class="token-actions">
                <button class="btn-secondary" type="button">Cancel</button>
                <button class="btn-primary" type="submit">Delete Passkey</button>
            </div>
            <div class="error" role="status"></div>
        </form>
    </dialog>"""
