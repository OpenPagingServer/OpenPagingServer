from datetime import datetime, timezone
import hmac
import secrets

from endpoints import ensure_siptrunks_schema, wakeup_routes
from sip import wakeup
from srv.web.app import (
    abort, can_schedule_wakeup_calls, db, demo_mode_enabled, h, legacy_page,
    legacy_user_context, locale_datetime_text, query_all, redirect, request, require_user, session,
    wakeup_feature_available,
)
from srv.web.pages.broadcasts.index import BROADCASTS_STYLE


STYLE = BROADCASTS_STYLE + """
.wakeup-page-header { display:flex; align-items:center; justify-content:space-between; gap:12px; }
.wakeup-schedule-button { display:inline-flex; align-items:center; gap:8px; }
.wakeup-dialog { width:min(520px,calc(100vw - 32px)); border:1px solid #d0d0d0; border-radius:14px; padding:0; background:#fff; color:inherit; box-shadow:0 18px 50px rgba(0,0,0,.28); }
.wakeup-dialog::backdrop { background:rgba(32,33,36,.55); }
.wakeup-dialog-header { display:flex; align-items:center; justify-content:space-between; gap:12px; padding:16px 18px; border-bottom:1px solid #e0e0e0; }
.wakeup-dialog-header h2 { margin:0; }
.wakeup-dialog-close { width:36px; height:36px; padding:0; border:none; border-radius:50%; background:transparent; color:inherit; cursor:pointer; }
.wakeup-dialog-close:hover { background:#8882; }
.wakeup-dialog-body { padding:18px; }
.wakeup-card { border:1px solid #e0e0e0; border-radius:12px; padding:16px; margin:0 0 20px; background:#fff; }
.wakeup-heading { margin:0 0 12px; font-size:1.1rem; font-weight:500; }
.wakeup-form { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,190px),1fr)); gap:12px; align-items:end; }
.wakeup-form label { display:grid; gap:6px; font-size:.9rem; }
.wakeup-form input,.wakeup-form select,.wakeup-form button { box-sizing:border-box; font:inherit; padding:8px; border:1px solid #aaa; border-radius:8px; min-width:0; }
.wakeup-form button { color:#fff; background:var(--ops-accent-hover); border-color:transparent; cursor:pointer; }
.wakeup-dialog-actions { grid-column:1/-1; display:flex; justify-content:flex-end; gap:8px; margin-top:4px; }
.wakeup-results .broadcast-row { align-items:center; }
.wakeup-delete { margin:0; }
.wakeup-delete button { font:inherit; color:inherit; background:transparent; border:1px solid currentColor; border-radius:8px; padding:6px 10px; cursor:pointer; }
@media(min-width:768px){
  .wakeup-results .broadcast-head,.wakeup-results .broadcast-row { grid-template-columns:minmax(0,1fr) minmax(0,1fr) 8rem; }
}
@media(prefers-color-scheme:dark){
  .wakeup-card { background:#1e1e1e; border-color:#333; }
  .wakeup-form input,.wakeup-form select { color:#eee; background:#222; border-color:#555; }
  .wakeup-dialog { background:#1e1e1e; border-color:#444; }
  .wakeup-dialog-header { border-bottom-color:#444; }
}
"""


def handle_request():
    user = require_user()
    if not isinstance(user, dict):
        return user
    ctx = legacy_user_context(user)
    config = ctx["settings"]
    if not wakeup_feature_available(config):
        abort(404)
    if not can_schedule_wakeup_calls(user, config):
        abort(403)
    demo = demo_mode_enabled()
    wakeup.ensure_schema(db)
    ensure_siptrunks_schema()
    trunks = wakeup_routes()
    csrf = session.setdefault("wakeup_csrf", secrets.token_urlsafe(32))
    error = ""
    when_value = destination = trunk = ""
    action = request.form.get("action", "schedule")
    if request.method == "POST":
        if demo or not hmac.compare_digest(csrf.encode(), request.form.get("csrf", "").encode()):
            abort(403)
        if action == "delete":
            call_id = request.form.get("call_id", "")
            if not call_id.isascii() or not call_id.isdecimal() or len(call_id) > 20 or int(call_id) > 2**64 - 1:
                abort(400)
            result = "deleted" if wakeup.delete_pending(db, int(call_id)) else "missing"
            return redirect(f"/wake-up-calls/?result={result}", code=303)
        if action != "schedule":
            abort(400)
        when_value = request.form.get("when", "")
        destination = request.form.get("destination", "").strip()
        trunk = request.form.get("trunk", "")
        try:
            if trunk not in trunks:
                raise ValueError("Choose a partition or direct trunk.")
            try:
                local = datetime.strptime(when_value, "%Y-%m-%dT%H:%M")
            except ValueError:
                raise ValueError("Enter a valid date and time.") from None
            wakeup.schedule(db, trunk, destination, wakeup.to_utc(local))
        except ValueError as exc:
            error = f'<p role="alert">{h(exc)}</p>'
        else:
            return redirect("/wake-up-calls/?result=scheduled", code=303)
    options = "".join(f'<option value="{h(key)}"{" selected" if key == trunk else ""}>{h(name)}</option>'
                      for key, name in trunks.items())
    rows = query_all("""
        SELECT id, scheduled_at, trunk_id, destination FROM ops_wakeup_calls
        WHERE status='pending' ORDER BY scheduled_at, id
    """)
    table_rows = []
    for row in rows:
        local = row["scheduled_at"].replace(tzinfo=timezone.utc).astimezone()
        trunk_name = trunks.get(str(row["trunk_id"]), row["trunk_id"])
        delete = "" if demo else f"""
        <form class="wakeup-delete" method="post" onsubmit="return confirm('Delete this scheduled wake-up call?')">
          <input type="hidden" name="csrf" value="{h(csrf)}">
          <input type="hidden" name="call_id" value="{h(row["id"])}">
          <button type="submit" name="action" value="delete" aria-label="Delete wake-up call to {h(row["destination"])}">
            <i class="fa-solid fa-trash" aria-hidden="true"></i> Delete
          </button>
        </form>"""
        table_rows.append(f"""
        <div class="broadcast-row" role="row">
          <div class="broadcast-cell" role="cell" data-label="Date/Time">{h(locale_datetime_text(local, seconds=False))} {h(local.tzname())}</div>
          <div class="broadcast-cell" role="cell" data-label="Destination">{h(row["destination"])} · {h(trunk_name)}</div>
          <div class="broadcast-cell" role="cell">{delete}</div>
        </div>""")
    results = f"""
    <div class="broadcast-table wakeup-results" role="table" aria-label="Scheduled wake-up calls">
      <div class="broadcast-head" role="row">
        <div role="columnheader">Date/Time</div><div role="columnheader">Destination</div><div role="columnheader">Actions</div>
      </div>
      {"".join(table_rows)}
    </div>""" if table_rows else '<div class="broadcast-table"><p class="empty-state">No wake-up calls scheduled.</p></div>'
    notice = {
        "scheduled": "Wake-up call scheduled.",
        "deleted": "Wake-up call deleted.",
        "missing": "This wake-up call is no longer scheduled.",
    }.get(request.args.get("result", ""))
    status = f'<p role="status">{h(notice)}</p>' if notice else ""
    form = f"""
      {error}
      <form class="wakeup-form" method="post">
        <input type="hidden" name="csrf" value="{h(csrf)}">
        <label>Date/Time (server time)<input type="datetime-local" name="when" value="{h(when_value)}" required></label>
        <label>Callback route<select name="trunk" required><option value="">Choose a partition or direct trunk</option>{options}</select></label>
        <label>Destination<input type="tel" name="destination" maxlength="33" value="{h(destination)}" required></label>
        <div class="wakeup-dialog-actions">
          <button type="button" class="btn secondary" onclick="closeWakeupDialog()">Cancel</button>
          <button type="submit">Schedule</button>
        </div>
      </form>""" if trunks and not demo else ""
    if not trunks:
        form = "<p>Configure a partition or trunk to schedule wake-up calls.</p>"
    schedule_button = (
        '<button type="button" class="btn wakeup-schedule-button" '
        'onclick="openDemoModePopup(\'wake-up-calls\')">'
        '<i class="fa-solid fa-plus" aria-hidden="true"></i>Schedule</button>'
        if demo else
        '<button type="button" class="btn wakeup-schedule-button" '
        'onclick="openWakeupDialog()">'
        '<i class="fa-solid fa-plus" aria-hidden="true"></i>Schedule</button>'
    )
    dialog = f"""
    <dialog id="wakeup-schedule-dialog" class="wakeup-dialog" aria-labelledby="wakeup-schedule-title">
      <div class="wakeup-dialog-header">
        <h2 id="wakeup-schedule-title">Schedule a wake-up call</h2>
        <button type="button" class="wakeup-dialog-close" onclick="closeWakeupDialog()" aria-label="Close">
          <i class="fa-solid fa-xmark" aria-hidden="true"></i>
        </button>
      </div>
      <div class="wakeup-dialog-body">{form}</div>
    </dialog>"""
    script = """
    <script>
      function openWakeupDialog() {
        const dialog = document.getElementById('wakeup-schedule-dialog');
        if (dialog && !dialog.open) dialog.showModal();
      }
      function closeWakeupDialog() {
        const dialog = document.getElementById('wakeup-schedule-dialog');
        if (dialog && dialog.open) dialog.close();
      }
      const wakeupDialog = document.getElementById('wakeup-schedule-dialog');
      if (wakeupDialog) {
        wakeupDialog.addEventListener('click', event => {
          if (event.target === wakeupDialog) closeWakeupDialog();
        });
      }
    </script>
    """
    content = f"""
    <header class="page-header wakeup-page-header"><h1>Wake Up Calls</h1>{schedule_button}</header>
    {status}
    {dialog}
    <h2 class="wakeup-heading">Scheduled wake-up calls</h2>
    {results}"""
    extra_after = script
    if error:
        extra_after += "<script>openWakeupDialog();</script>"
    return legacy_page("Wake Up Calls", ctx, "wake-up-calls", STYLE, content, extra_after=extra_after)
