import calendar
import json
import re
from datetime import date, timedelta
from functools import lru_cache

DAY_NAMES = tuple(calendar.day_name)
DAY_CHOICES = {
    "daily": ("Every day", range(7)),
    "weekdays": ("Monday–Friday", range(5)),
    "weekend": ("Saturday–Sunday", (5, 6)),
    **{str(day): (name, (day,)) for day, name in enumerate(DAY_NAMES)},
}

HOLIDAY_GROUPS = {
    "Christian": {
        "christmas": ("Christmas", "fixed", 12, 25),
        "christmas-eve": ("Christmas Eve", "fixed", 12, 24),
        "orthodox-christmas": ("Orthodox Christmas (January 7)", "fixed", 1, 7),
        "epiphany": ("Epiphany", "fixed", 1, 6),
        "ash-wednesday": ("Ash Wednesday", "easter", -46),
        "palm-sunday": ("Palm Sunday", "easter", -7),
        "maundy-thursday": ("Maundy Thursday", "easter", -3),
        "good-friday": ("Good Friday", "easter", -2),
        "easter": ("Easter Sunday", "easter", 0),
        "easter-monday": ("Easter Monday", "easter", 1),
        "ascension": ("Ascension Day", "easter", 39),
        "pentecost": ("Pentecost", "easter", 49),
        "whit-monday": ("Whit Monday", "easter", 50),
        "corpus-christi": ("Corpus Christi", "easter", 60),
        "orthodox-palm-sunday": ("Orthodox Palm Sunday", "orthodox", -7),
        "orthodox-good-friday": ("Orthodox Good Friday", "orthodox", -2),
        "orthodox-easter": ("Orthodox Easter", "orthodox", 0),
        "orthodox-easter-monday": ("Orthodox Easter Monday", "orthodox", 1),
        "orthodox-pentecost": ("Orthodox Pentecost", "orthodox", 49),
        "assumption": ("Assumption of Mary", "fixed", 8, 15),
        "reformation": ("Reformation Day", "fixed", 10, 31),
        "all-saints": ("All Saints’ Day", "fixed", 11, 1),
        "all-souls": ("All Souls’ Day", "fixed", 11, 2),
        "immaculate-conception": ("Immaculate Conception", "fixed", 12, 8),
    },
    "Muslim": {
        "islamic-new-year": ("Islamic New Year", "hijri", 1, 1, 1),
        "ashura": ("Ashura", "hijri", 1, 10, 1),
        "mawlid": ("Mawlid (12 Rabi al-Awwal)", "hijri", 3, 12, 1),
        "isra-miraj": ("Isra and Mi’raj", "hijri", 7, 27, 1),
        "mid-shaban": ("Mid-Sha’ban", "hijri", 8, 15, 1),
        "ramadan": ("Ramadan", "ramadan"),
        "laylat-al-qadr": ("Laylat al-Qadr (27 Ramadan)", "hijri", 9, 27, 1),
        "eid-al-fitr": ("Eid al-Fitr", "hijri", 10, 1, 3),
        "arafah": ("Day of Arafah", "hijri", 12, 9, 1),
        "eid-al-adha": ("Eid al-Adha", "hijri", 12, 10, 4),
    },
    "Jewish": {
        "rosh-hashanah": ("Rosh Hashanah", "hebrew", 7, 1, 2),
        "yom-kippur": ("Yom Kippur", "hebrew", 7, 10, 1),
        "sukkot": ("Sukkot", "hebrew", 7, 15, 7),
        "shemini-atzeret": ("Shemini Atzeret", "hebrew", 7, 22, 1),
        "simchat-torah": ("Simchat Torah (Diaspora)", "hebrew", 7, 23, 1),
        "hanukkah": ("Hanukkah", "hebrew", 9, 25, 8),
        "tu-bishvat": ("Tu BiShvat", "hebrew", 11, 15, 1),
        "purim": ("Purim", "hebrew", 0, 14, 1),
        "passover": ("Passover (Diaspora)", "hebrew", 1, 15, 8),
        "passover-israel": ("Passover (Israel)", "hebrew", 1, 15, 7),
        "lag-baomer": ("Lag BaOmer", "hebrew", 2, 18, 1),
        "shavuot": ("Shavuot (Diaspora)", "hebrew", 3, 6, 2),
        "shavuot-israel": ("Shavuot (Israel)", "hebrew", 3, 6, 1),
        "tisha-bav": ("Tisha B’Av", "hebrew-fast", 5, 9, 1),
    },
    "Civic and secular": {
        "new-years-day": ("New Year’s Day", "fixed", 1, 1),
        "new-years-eve": ("New Year’s Eve", "fixed", 12, 31),
        "valentines-day": ("Valentine’s Day", "fixed", 2, 14),
        "international-womens-day": ("International Women’s Day", "fixed", 3, 8),
        "earth-day": ("Earth Day", "fixed", 4, 22),
        "mothers-day": ("Mother’s Day (second Sunday in May)", "weekday", 5, 6, 2),
        "fathers-day": ("Father’s Day (third Sunday in June)", "weekday", 6, 6, 3),
        "mlk-day": ("Martin Luther King Jr. Day (US)", "weekday", 1, 0, 3),
        "presidents-day": ("Presidents’ Day (US)", "weekday", 2, 0, 3),
        "international-workers-day": ("International Workers’ Day", "fixed", 5, 1),
        "memorial-day": ("Memorial Day (US)", "weekday", 5, 0, -1),
        "juneteenth": ("Juneteenth (US)", "fixed", 6, 19),
        "canada-day": ("Canada Day", "fixed", 7, 1),
        "independence-day": ("Independence Day (US)", "fixed", 7, 4),
        "bastille-day": ("Bastille Day (France)", "fixed", 7, 14),
        "labor-day": ("Labor Day (US and Canada)", "weekday", 9, 0, 1),
        "canada-truth-reconciliation": ("National Day for Truth and Reconciliation (Canada)", "fixed", 9, 30),
        "thanksgiving-ca": ("Thanksgiving (Canada)", "weekday", 10, 0, 2),
        "indigenous-peoples-day": ("Indigenous Peoples’ Day / Columbus Day (US)", "weekday", 10, 0, 2),
        "halloween": ("Halloween", "fixed", 10, 31),
        "veterans-day": ("Veterans Day / Remembrance Day", "fixed", 11, 11),
        "thanksgiving-us": ("Thanksgiving (US)", "weekday", 11, 3, 4),
        "black-friday": ("Black Friday", "weekday-offset", 11, 3, 4, 1),
        "boxing-day": ("Boxing Day", "fixed", 12, 26),
        "early-may-bank-holiday": ("Early May bank holiday (UK)", "weekday", 5, 0, 1),
        "spring-bank-holiday": ("Spring bank holiday (UK)", "weekday", 5, 0, -1),
        "summer-bank-holiday": ("Summer bank holiday (England, Wales and Northern Ireland)", "weekday", 8, 0, -1),
        "anzac-day": ("ANZAC Day", "fixed", 4, 25),
        "australia-day": ("Australia Day", "fixed", 1, 26),
        "waitangi-day": ("Waitangi Day", "fixed", 2, 6),
    },
}
HOLIDAYS = {key: rule for group in HOLIDAY_GROUPS.values() for key, rule in group.items()}
CUSTOM_HOLIDAYS = {
    "custom-fixed": "Custom annual date",
    "custom-weekday": "Custom weekday of month",
    "custom-date": "Custom one-time date",
}


def defaults():
    return {
        "enabled": False,
        "weekly": [
            {"days": days, "day": "", "start": start, "end": end}
            for days, start, end in (
                ("weekdays", "00:00", "06:00"),
                ("weekdays", "21:00", "23:59"),
                ("5", "00:00", "07:00"),
                ("5", "20:00", "23:59"),
                ("6", "12:00", "17:00"),
            )
        ],
        "holidays": [
            {"holiday": holiday, "start": start, "end": end}
            for holiday, start, end in (
                ("christmas", "00:00", "23:59"),
                ("christmas-eve", "00:00", "06:00"),
                ("christmas-eve", "19:00", "23:59"),
                ("new-years-eve", "00:00", "09:00"),
                ("new-years-eve", "16:00", "23:59"),
                ("new-years-day", "00:00", "23:59"),
            )
        ],
    }


def minute(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value, re.ASCII):
        raise ValueError("Enter valid start and end times.")
    return int(value[:2]) * 60 + int(value[3:])


def integer(value, low, high):
    if not re.fullmatch(r"-?[0-9]{1,3}", str(value)):
        raise ValueError("Enter a valid schedule date.")
    number = int(value)
    if not low <= number <= high:
        raise ValueError("Enter a valid schedule date.")
    return number


def clean_schedule(value, enabled):
    try:
        data = json.loads(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid Active Schedule.") from exc
    if not isinstance(data, dict):
        raise ValueError("Invalid Active Schedule.")
    result = {"enabled": enabled}
    for kind in ("weekly", "holidays"):
        rules = data.get(kind)
        if not isinstance(rules, list) or len(rules) > 250 or not all(isinstance(rule, dict) for rule in rules):
            raise ValueError("Invalid Active Schedule.")
        result[kind] = []
        for rule in rules:
            if kind == "weekly":
                days = str(rule.get("days", ""))
                if days not in DAY_CHOICES:
                    raise ValueError("Choose a day of the week.")
                day = rule.get("day", "")
                clean = {"days": days, "day": integer(day, 1, 31) if day != "" else ""}
            else:
                clean = clean_holiday(rule)
            if not clean.get("off"):
                for field in ("start", "end"):
                    minute(rule.get(field))
                    clean[field] = rule[field]
            result[kind].append(clean)
    return result


def clean_holiday(rule):
    holiday = str(rule.get("holiday", ""))
    if holiday not in HOLIDAYS and holiday not in CUSTOM_HOLIDAYS:
        raise ValueError("Choose a holiday.")
    clean = {"holiday": holiday, "off": rule.get("off") is True}
    if holiday in HOLIDAYS:
        clean["offset"] = integer(rule.get("offset", 0), -7, 7)
        return clean
    name = str(rule.get("name", "")).strip()
    if not name or len(name) > 100:
        raise ValueError("Enter a custom holiday name.")
    clean["name"] = name
    if holiday == "custom-date":
        try:
            clean["date"] = date.fromisoformat(rule.get("date", "")).isoformat()
        except (TypeError, ValueError) as exc:
            raise ValueError("Enter a valid custom holiday date.") from exc
        return clean
    month = integer(rule.get("month"), 1, 12)
    clean["month"] = month
    if holiday == "custom-fixed":
        clean["day"] = integer(rule.get("day"), 1, calendar.monthrange(2000, month)[1])
    else:
        clean["weekday"] = integer(rule.get("weekday"), 0, 6)
        clean["ordinal"] = integer(rule.get("ordinal"), -1, 5)
        if clean["ordinal"] == 0:
            raise ValueError("Choose which weekday of the month.")
    return clean


def load(value):
    if not value:
        return defaults()
    data = json.loads(value)
    return data


def nth_weekday(year, month, weekday, ordinal):
    last_day = calendar.monthrange(year, month)[1]
    if ordinal == -1:
        last = date(year, month, last_day)
        return last - timedelta(days=(last.weekday() - weekday) % 7)
    first = date(year, month, 1)
    day = 1 + (weekday - first.weekday()) % 7 + (ordinal - 1) * 7
    return date(year, month, day) if day <= last_day else None


@lru_cache(maxsize=512)
def preset_matches(key, day):
    _, calendar_type, *rule = HOLIDAYS[key]
    if calendar_type == "fixed":
        return (day.month, day.day) == tuple(rule)
    if calendar_type in {"weekday", "weekday-offset"}:
        match = nth_weekday(day.year, *rule[:3])
        return day == (match + timedelta(days=rule[3]) if len(rule) == 4 else match)
    if calendar_type in {"easter", "orthodox"}:
        from dateutil.easter import EASTER_ORTHODOX, EASTER_WESTERN, easter

        method = EASTER_ORTHODOX if calendar_type == "orthodox" else EASTER_WESTERN
        return day == easter(day.year, method) + timedelta(days=rule[0])

    from convertdate import hebrew, islamic

    converter = islamic if calendar_type in {"hijri", "ramadan"} else hebrew
    year, month, _ = converter.from_gregorian(day.year, day.month, day.day)
    if calendar_type == "ramadan":
        return month == 9
    month, start_day, duration = rule
    if month == 0:
        month = 13 if hebrew.leap(year) else 12
    start = date(*converter.to_gregorian(year, month, start_day))
    if calendar_type == "hebrew-fast" and start.weekday() == 5:
        start += timedelta(days=1)
    return 0 <= (day - start).days < duration


def holiday_matches(rule, day):
    kind = rule["holiday"]
    if kind == "custom-date":
        return day.isoformat() == rule["date"]
    if kind == "custom-fixed":
        return (day.month, day.day) == (rule["month"], rule["day"])
    if kind == "custom-weekday":
        return day == nth_weekday(day.year, rule["month"], rule["weekday"], rule["ordinal"])
    return preset_matches(kind, day - timedelta(days=rule.get("offset", 0)))


def rules_for(schedule, day):
    exceptions = [rule for rule in schedule["holidays"] if holiday_matches(rule, day)]
    if exceptions:
        return exceptions, True
    return [
        rule for rule in schedule["weekly"]
        if day.weekday() in DAY_CHOICES[rule["days"]][1] and rule["day"] in ("", day.day)
    ], False


def allows(schedule, now):
    if not schedule["enabled"]:
        return True
    now_minute = now.hour * 60 + now.minute
    today, exception = rules_for(schedule, now.date())
    if any(rule.get("off") for rule in today):
        return False
    for rule in today:
        start, end = minute(rule["start"]), minute(rule["end"])
        if now_minute >= start and (start > end or now_minute <= end):
            return True
    if exception:
        return False
    yesterday, _ = rules_for(schedule, now.date() - timedelta(days=1))
    return not any(rule.get("off") for rule in yesterday) and any(
        now_minute <= minute(rule["end"]) < minute(rule["start"]) for rule in yesterday
    )
