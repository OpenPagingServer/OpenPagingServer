"""System-wide display formats for Open Paging Server."""

from dataclasses import dataclass
from datetime import date, datetime, time
import json


SETTING = "regional_time"
DATE_FORMATS = {
    "ymd": ("YYYY-MM-DD", "%Y-%m-%d"),
    "mdy": ("MM/DD/YYYY", "%m/%d/%Y"),
    "dmy": ("DD/MM/YYYY", "%d/%m/%Y"),
    "long": ("Month D, YYYY", None),
}


@dataclass(frozen=True)
class RegionalPreferences:
    date_format: str = "ymd"
    hour_format: str = "24"

    @classmethod
    def from_value(cls, value):
        if not value:
            return cls()
        try:
            data = json.loads(value)
            return cls.from_fields(data["date_format"], data["hour_format"])
        except (KeyError, TypeError, ValueError):
            return cls()

    @classmethod
    def from_fields(cls, date_format, hour_format):
        if date_format not in DATE_FORMATS or hour_format not in {"12", "24"}:
            raise ValueError("Choose a valid date format and clock format.")
        return cls(date_format, hour_format)

    def to_value(self):
        return json.dumps(vars(self))

    def date_text(self, value):
        if not isinstance(value, date):
            return ""
        _, pattern = DATE_FORMATS[self.date_format]
        return value.strftime(pattern) if pattern else f"{value:%B} {value.day}, {value.year}"

    def time_text(self, value, *, seconds=True):
        if not isinstance(value, (time, datetime)):
            return ""
        minutes = "%M:%S" if seconds else "%M"
        if self.hour_format == "12":
            return value.strftime("%I:" + minutes + " %p").lstrip("0")
        return value.strftime("%H:" + minutes)

    def datetime_text(self, value, *, seconds=True):
        if not isinstance(value, datetime):
            return ""
        return f"{self.date_text(value)} {self.time_text(value, seconds=seconds)}"
