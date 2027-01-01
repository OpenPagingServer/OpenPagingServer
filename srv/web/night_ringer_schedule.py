import calendar
import json
from html import escape

from sip import night_ringer_schedule as schedule


def options(choices):
    return "".join(f'<option value="{escape(str(key))}">{escape(label)}</option>' for key, label in choices)


def schedule_editor(settings):
    holiday_choices = {key: rule[0] for key, rule in schedule.HOLIDAYS.items()}
    holiday_choices.update(schedule.CUSTOM_HOLIDAYS)
    holidays = options(sorted(holiday_choices.items(), key=lambda item: item[1].casefold()))
    days = options((key, name) for key, (name, _) in schedule.DAY_CHOICES.items())
    weekdays = options(enumerate(schedule.DAY_NAMES))
    months = options(enumerate(calendar.month_name[1:], 1))
    ordinals = options(((1, "First"), (2, "Second"), (3, "Third"), (4, "Fourth"), (5, "Fifth"), (-1, "Last")))
    checked = " checked" if settings["enabled"] else ""
    hidden = "" if checked else " hidden disabled"
    values = escape(json.dumps(settings), quote=True)
    remove = '<button type="button" class="ringer-rule-remove" data-remove-rule aria-label="Remove rule"><i class="fa-solid fa-trash" aria-hidden="true"></i></button>'
    times = """
<label class="row" data-for="time">Start<input data-key="start" class="control" type="time" value="00:00" required></label>
<label class="row" data-for="time">End<input data-key="end" class="control" type="time" value="23:59" required></label>"""
    return f"""<style>
.ringer-schedule{{min-width:0;margin:0;padding:12px;border:1px solid light-dark(#e6e8eb,#555);border-radius:6px}}
.ringer-schedule[hidden],.ringer-schedule [hidden]{{display:none}}
.ringer-schedule-rule{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(115px,100%),1fr));gap:10px;padding:10px 0;border-bottom:1px solid light-dark(#e6e8eb,#555);align-items:end}}
.ringer-schedule-rule .wide{{grid-column:1/-1}}
.ringer-schedule .ringer-rule-remove{{color:inherit;background:transparent}}
</style>
<div class="row">
<label class="md-checkbox-container">
  <input type="checkbox" name="schedule_enabled" value="1" aria-describedby="ringerScheduleDescription" aria-controls="ringerSchedule"{checked}>
  <span class="md-checkmark" aria-hidden="true"></span><span class="md-checkbox-text">Active Schedule</span>
</label>
<span id="ringerScheduleDescription" class="hint">When enabled, this Night Ringer will only ring during the set schedule</span>
</div>
<input type="hidden" name="night_ringer_schedule" value="{values}">
<fieldset id="ringerSchedule" class="grid ringer-schedule"{hidden}>
  <div class="grid">
    <strong>Schedule</strong>
    <div data-rules="weekly"></div>
    <button type="button" data-add-rule="weekly">Add time window</button>
  </div>
  <div class="grid">
    <strong>Holiday exceptions</strong>
    <div data-rules="holidays"></div>
    <button type="button" data-add-rule="holidays">Add holiday exception</button>
  </div>
</fieldset>
<template id="ringer-weekly-template">
  <div class="ringer-schedule-rule">
    <label class="row">Day of week<select class="control" data-key="days">{days}</select></label>
    <label class="row">Day of month<input class="control" type="number" min="1" max="31" placeholder="Any" data-key="day"></label>
    {times}{remove}
  </div>
</template>
<template id="ringer-holidays-template">
  <div class="ringer-schedule-rule">
    <label class="row wide">Holiday<select class="control" data-key="holiday">{holidays}</select></label>
    <label class="row wide" data-for="custom">Name<input class="control" data-key="name" maxlength="100" required></label>
    <label class="row" data-for="custom-date">Date<input class="control" data-key="date" type="date" required></label>
    <label class="row" data-for="annual">Month<select class="control" data-key="month">{months}</select></label>
    <label class="row" data-for="custom-fixed">Day<input class="control" data-key="day" type="number" min="1" max="31" value="1" required></label>
    <label class="row" data-for="custom-weekday">Weekday<select class="control" data-key="weekday">{weekdays}</select></label>
    <label class="row" data-for="custom-weekday">Occurrence<select class="control" data-key="ordinal">{ordinals}</select></label>
    <label class="row" data-for="preset">Day offset<input class="control" data-key="offset" type="number" min="-7" max="7" value="0" required></label>
    <label class="md-checkbox-container wide">
      <input type="checkbox" data-key="off"><span class="md-checkmark" aria-hidden="true"></span><span class="md-checkbox-text">Do not ring</span>
    </label>
    {times}{remove}
  </div>
</template>
<script src="/assets/night-ringer-schedule.js" defer></script>"""
