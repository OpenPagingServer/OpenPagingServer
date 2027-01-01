from calendar import monthrange
from datetime import date, datetime, timedelta

from srv.web.app import h


PICKER_SCRIPT = '<script defer src="/assets/schedule-picker.js"></script>'
PICKER_STYLE = """
.review-actions .schedule-button,#scheduleDialog .schedule-button{display:inline-flex;align-items:center;justify-content:center;gap:8px;min-height:40px;padding:10px 16px;background:#1565c0;color:white;font:500 14px/20px var(--ops-ui-font);border:0}
.review-actions .schedule-button{min-width:126px}
#scheduleDialog{box-sizing:border-box;width:min(380px,calc(100% - 24px));padding:22px;border:0;border-radius:28px;background:Canvas;color:CanvasText;box-shadow:0 12px 48px #0003}
#scheduleDialog::backdrop{background:#0006}
#scheduleDialog h2{font-size:1.35rem;font-weight:500;margin:0 0 16px}
#scheduleDialog form{margin:0}
#scheduleDialog button:not(.schedule-button){background:transparent;color:inherit;border:0;padding:0;display:inline-grid;place-items:center;min-width:0}
#scheduleDialog :is(.schedule-month,.schedule-time,.schedule-controls){display:flex;align-items:center;justify-content:space-between;gap:8px}
#scheduleDialog .schedule-month button{width:40px;height:40px}
#scheduleDialog .schedule-days{display:grid;grid-template-columns:repeat(7,1fr);justify-items:center;gap:3px 0;margin:6px 0 16px}
#scheduleDialog .schedule-days span{font-size:.8rem;opacity:.75;padding:6px 0}
#scheduleDialog .schedule-days button{width:min(40px,100%);aspect-ratio:1;font-size:.9rem}
#scheduleDialog button:disabled{opacity:.32;cursor:default}
#scheduleDialog button[aria-current=date]{border:1px solid var(--ops-accent)}
#scheduleDialog button[aria-pressed=true]{background:var(--ops-accent);color:var(--ops-on-accent)}
#scheduleDialog .schedule-time{border-top:1px solid #8885;padding-top:14px}
#scheduleDialog input[type=time]{width:auto;font:inherit;padding:9px 12px;background:color-mix(in srgb,var(--ops-accent) 10%,transparent);border:1px solid #8886;border-radius:12px;color:inherit;accent-color:var(--ops-accent)}
#scheduleDialog [role=alert]:not(:empty){margin-top:10px;font-size:.9rem}
#scheduleDialog .schedule-controls{justify-content:flex-end;margin-top:20px}
#scheduleDialog button[data-cancel]{color:var(--ops-accent);padding:10px 16px}
"""


def scheduled_time(form):
    when = datetime.strptime(form.get("send_date", "") + " " + form.get("send_time", ""), "%Y-%m-%d %H:%M")
    if when <= datetime.now() or datetime.fromtimestamp(when.timestamp()) != when:
        raise ValueError
    return when


def _monthly_time(when, offset):
    years, month_index = divmod(when.month - 1 + offset, 12)
    year, month = when.year + years, month_index + 1
    return when.replace(year=year, month=month, day=min(when.day, monthrange(year, month)[1]))


def scheduled_times(form):
    when = scheduled_time(form)
    repeat = form.get("repeat", "once")
    if repeat == "once":
        return (when,)
    until = date.fromisoformat(form.get("repeat_until", ""))
    if repeat == "monthly":
        months = (until.year - when.year) * 12 + until.month - when.month
        if _monthly_time(when, months).date() > until:
            months -= 1
        if months < 1:
            raise ValueError
        return (_monthly_time(when, offset) for offset in range(months + 1))
    if repeat == "weekly":
        weekdays = {int(day) for day in form.getlist("repeat_weekday")}
        if not weekdays or not weekdays <= set(range(7)):
            raise ValueError
        offsets = sorted((day - when.isoweekday()) % 7 for day in weekdays)
    elif repeat == "daily":
        offsets = range(7)
    else:
        raise ValueError
    days = (until - when.date()).days
    if days < (offsets[1] if len(offsets) > 1 else offsets[0] + 7):
        raise ValueError
    return (when + timedelta(days=offset) for offset in range(days + 1) if offset % 7 in offsets)


def schedule_dialog(token=None, error=""):
    label = "Schedule" if token else "Reschedule"
    fields = (f'<input type="hidden" name="review" value="{h(token)}"><input type="hidden" name="action" value="schedule">'
              if token else '<input type="hidden" name="action" value="reschedule">')
    weekdays = "".join(
        f'<label>{day}<br><input type="checkbox" name="repeat_weekday" value="{index}" disabled></label>'
        for index, day in enumerate(("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"))
    )
    repeat_fields = f"""
            <label class="schedule-time">Repeat
                <select name="repeat">
                    <option value="once">Once</option>
                    <optgroup label="Recurring">
                        <option value="daily">Daily</option>
                        <option value="weekly">Weekly</option>
                        <option value="monthly">Monthly</option>
                    </optgroup>
                </select>
            </label>
            <div class="schedule-days" data-weekdays role="group" aria-label="Weekdays" hidden>{weekdays}</div>
            <label class="schedule-time" hidden>Repeat until
                <input type="date" name="repeat_until" required disabled>
            </label>""" if token else ""
    now = datetime.now()
    initial = now + timedelta(minutes=5)
    return f"""
    <dialog id="scheduleDialog" aria-labelledby="scheduleTitle" data-today="{now.date()}" data-now="{now:%H:%M:%S}">
        <form method="post" action="{'/messages/send' if token else ''}">
            {fields}
            <input type="hidden" name="send_date" value="{initial.date()}">
            <h2 id="scheduleTitle">{label} broadcast</h2>
            <div class="schedule-month">
                <button type="button" aria-label="Previous month" data-step="-1"><i class="fa-solid fa-chevron-left"></i></button>
                <strong aria-live="polite"></strong>
                <button type="button" aria-label="Next month" data-step="1"><i class="fa-solid fa-chevron-right"></i></button>
            </div>
            <div class="schedule-days"></div>
            <label class="schedule-time"><span><i class="fa-regular fa-clock"></i> Server time</span>
                <input type="time" name="send_time" required value="{initial:%H:%M}">
            </label>
            {repeat_fields}
            <div role="alert">{h(error)}</div>
            <div class="schedule-controls">
                <button type="button" data-cancel>Cancel</button>
                <button type="submit" class="schedule-button">{label}</button>
            </div>
        </form>
    </dialog>"""
