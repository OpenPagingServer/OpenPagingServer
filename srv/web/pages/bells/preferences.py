from srv.web.app import *
from srv.web.pages.bells.bell_helpers import bells_demo_return, bells_page, schedule_or_404, schedule_settings_card
from srv.web.pages.bells.lists import audio_files


def handle_request():
    user = require_non_receiver()
    if not isinstance(user, dict):
        return user
    ensure_bell_schema()
    sid = request.values.get("schedule_id", type=int)
    schedule = schedule_or_404(sid)
    files = audio_files()
    if request.method == "POST":
        if demo_mode_enabled():
            return bells_demo_return()
        sound = request.form.get("default_sound")
        if sound not in files:
            abort(400)
        execute("UPDATE bell_schedules SET default_sound=%s WHERE id=%s", (sound, sid))
        return redirect(f"/bells/preferences?schedule_id={sid}")
    options = "".join(f'<option value="{h(file)}"{" selected" if file == schedule["default_sound"] else ""}>{h(file)}</option>'
                      for file in files)
    body = schedule_settings_card(schedule, "preferences") + f"""
<form class="card" method="post">
    <input type="hidden" name="schedule_id" value="{sid}">
    <div class="field"><label for="sound">Default Bell Sound</label>
    <select required id="sound" name="default_sound">{options}</select></div>
    <button class="btn" type="submit">Save Preferences</button>
</form>"""
    return bells_page("Bell Preferences", schedule["name"], "", body, user)
