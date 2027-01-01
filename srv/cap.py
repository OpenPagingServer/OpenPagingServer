"""Common Alerting Protocol 1.2 message handling."""

import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

from broadcasts import filter_message_markdown, public_message_values


MODULE = "cap"
NAMESPACE = "urn:oasis:names:tc:emergency:cap:1.2"
NS = {"": NAMESPACE}
CONTENT_TYPE = "application/common-alerting-protocol+xml"
MAX_BODY = 8 * 1024 * 1024
SEVERITY_TO_PRIORITY = {
    "Extreme": "Emergency", "Severe": "High", "Moderate": "Normal",
    "Minor": "Low", "Unknown": "Normal",
}
PRIORITY_TO_SEVERITY = {"Emergency": "Extreme", "High": "Severe", "Normal": "Moderate", "Low": "Minor"}
CAP_ID = re.compile(r"[^\s,<>]{1,255}")
INVALID_XML_CHAR = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:\d{2}|Z)")


class NoDoctype(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ValueError("CAP XML must not contain a document type declaration")


def timestamp(value):
    if not TIMESTAMP.fullmatch(value):
        raise ValueError("CAP timestamps must include a date, time and UTC offset")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ValueError("Invalid CAP timestamp") from None


def cap_identity(sender, identifier, sent):
    if not CAP_ID.fullmatch(sender) or not CAP_ID.fullmatch(identifier):
        raise ValueError("CAP sender and identifier are required and may not contain whitespace or commas")
    return sender, identifier, timestamp(sent).isoformat()


def parse_xml(data):
    try:
        return ET.fromstring(data, parser=ET.XMLParser(target=NoDoctype()))
    except (ET.ParseError, LookupError):
        raise ValueError("Invalid CAP XML") from None


class FilteredAlert(ValueError):
    pass


def parse_alert(data, filters=None, load_audio=None):
    alert = parse_xml(data) if isinstance(data, bytes) else data
    if alert.tag != f"{{{NAMESPACE}}}alert":
        raise ValueError("Expected a CAP 1.2 alert")

    def field(element, name):
        fields = element.findall(name, NS)
        if len(fields) > 1 or (fields and len(fields[0])):
            raise ValueError(f"Invalid CAP {name} field")
        return (fields[0].text or "").strip() if fields else ""

    identity = cap_identity(field(alert, "sender"), field(alert, "identifier"), field(alert, "sent"))
    filters = filters or {}
    if filters.get("senders") and identity[0] not in filters["senders"]:
        raise FilteredAlert("CAP sender is outside the endpoint filter")
    if field(alert, "status") != "Actual" or field(alert, "scope") != "Public":
        raise ValueError("CAP paging requires Actual status and Public scope")
    kind = field(alert, "msgType")
    if kind not in {"Alert", "Update", "Cancel"}:
        raise ValueError("CAP message type must be Alert, Update or Cancel")
    references = []
    if kind != "Alert":
        reference_fields = field(alert, "references").split()
        if not 1 <= len(reference_fields) <= 100:
            raise ValueError("CAP Update and Cancel require 1 to 100 references")
        for reference in reference_fields:
            parts = reference.split(",")
            if len(parts) != 3:
                raise ValueError("Invalid CAP reference")
            references.append(cap_identity(*parts))
        if identity in references:
            raise ValueError("A CAP message cannot reference itself")
    if kind == "Cancel":
        return kind, identity, references, None, None

    blocks = alert.findall("info", NS)
    if not blocks:
        raise ValueError("CAP Alert and Update require an info block")
    severities = ["Unknown", "Minor", "Moderate", "Severe", "Extreme"]

    def eligible(block):
        language = (field(block, "language") or "en-US").lower()
        configured_language = filters.get("language", "")
        if configured_language and language != configured_language and not language.startswith(configured_language + "-"):
            return False
        if filters.get("events") and not set(filters["events"]).intersection(
            field(code, "value").upper() for code in block.findall("eventCode", NS)
        ):
            return False
        if filters.get("geocodes") and not set(filters["geocodes"]).intersection(
            field(code, "value") for code in block.findall("area/geocode", NS)
        ):
            return False
        minimum = filters.get("severity")
        return not minimum or field(block, "severity") in severities[severities.index(minimum):]

    info = next((block for block in blocks if eligible(block)), None)
    if info is None:
        if kind == "Update":
            return kind, identity, references, None, None
        raise FilteredAlert("CAP alert is outside the endpoint filters")
    event = field(info, "event")
    severity = field(info, "severity")
    if (not event or severity not in SEVERITY_TO_PRIORITY
            or field(info, "urgency") not in {"Immediate", "Expected", "Future", "Past", "Unknown"}
            or field(info, "certainty") not in {"Observed", "Likely", "Possible", "Unlikely", "Unknown"}
            or not info.findall("category", NS)):
        raise ValueError("CAP info requires category, event, urgency, severity and certainty")
    now = datetime.now(timezone.utc)
    effective = timestamp(field(info, "effective") or identity[2])
    expires = field(info, "expires")
    expires_at = timestamp(expires) if expires else now + timedelta(hours=1)
    if effective > now:
        raise ValueError("CAP alert is not yet effective")
    if expires_at <= now:
        raise FilteredAlert("CAP alert has expired")

    long_text = "\n\n".join(filter(None, (field(info, "description"), field(info, "instruction"))))

    markdown_text = re.sub(r"([\\`*_{}\[\]()#+.!<>|~&-])", r"\\\1", long_text)
    if len(markdown_text.encode("utf-8")) > 65535:
        raise ValueError("CAP description and instructions are too long")
    values = {
        "type": "text", "name": event[:100], "shortmessage": (field(info, "headline") or event)[:160],
        "longmessage": markdown_text, "priority": SEVERITY_TO_PRIORITY[severity], "source_module": MODULE,
    }
    if load_audio:
        audio = load_audio([
            (field(resource, "mimeType").lower(), field(resource, "uri"), field(resource, "derefUri"))
            for resource in info.findall("resource", NS)
        ])
        if audio:
            values.update(type="text+audio", audio=audio)
    try:
        local_expiry = expires_at.astimezone().replace(tzinfo=None)
    except (ValueError, OverflowError):
        raise ValueError("Invalid CAP expiration") from None
    return kind, identity, references, values, local_expiry


def format_timestamp(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "-00:00")


def encode_alert(payload, identifier, sender, status):
    public = public_message_values(payload.get("public_message"))
    text = public or payload
    headline = str(text.get("shortmessage") or "").strip()
    description = filter_message_markdown(text.get("longmessage")).strip()
    if not headline and not description:
        return None

    alert = ET.Element("alert", xmlns=NAMESPACE)

    def add(parent, **fields):
        for name, value in fields.items():
            ET.SubElement(parent, name).text = INVALID_XML_CHAR.sub("", value)

    sent = payload.get("issued") or datetime.now(timezone.utc)
    add(alert, identifier=identifier, sender=sender, sent=format_timestamp(sent), status=status,
        msgType="Alert", scope="Public")
    info = ET.SubElement(alert, "info")
    priority = payload.get("priority")
    event = headline or "Open Paging Server broadcast"
    add(info, category="Other", event=event, urgency="Immediate" if priority == "Emergency" else "Unknown",
        severity=PRIORITY_TO_SEVERITY.get(priority, "Unknown"), certainty="Unknown")
    if payload.get("expires"):
        add(info, expires=format_timestamp(payload["expires"]))
    add(info, headline=event[:160])
    if description:
        add(info, description=description)
    return ET.tostring(alert, encoding="utf-8", xml_declaration=True)
