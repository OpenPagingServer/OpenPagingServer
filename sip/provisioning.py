import importlib.util
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import struct
import threading
import time
from functools import lru_cache, partial
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

import pymysql
import psutil

from sip.tls_config import covered


MULTICAST_FIRST = ipaddress.IPv4Address("239.192.10.0")
MULTICAST_LAST = ipaddress.IPv4Address("239.192.19.255")
MULTICAST_BLOCKS = (int(MULTICAST_LAST) - int(MULTICAST_FIRST) + 1) // 256 * 254


PHONE_KEY_ACTIONS = {"page": "Paging", "message": "Send Message", "panic": "Panic Button",
           "manualbell": "Manual Bell", "#echotest": "Echo Test", "#testtone": "Test Tone"}
PHONE_KEY_MODES = {"Line": "Extension", "SpeedDial": "Speed dial", **PHONE_KEY_ACTIONS, "Unassigned": "Unused"}
PHONE_KEY_ADDRESS = re.compile(r"linekey([1-9][0-9]?)", re.I)
EXTRA_PHONE_KEY_DIAL_ADDRESS = re.compile(r"\*\*730([1-9][0-9]?)")
MESSAGE_LINE_LABEL = "Send Msg"
CONSOLE_KINDS = {"phone", "consoleata"}


def phone_key_address(slot):
    return f"linekey{slot}"


def extra_phone_key_dial_address(slot):
    return f"**730{slot}"


def default_phone_key_label(key, choices):
    label = MESSAGE_LINE_LABEL if key["type"] == "message" else PHONE_KEY_ACTIONS[key["type"]]
    if key["type"] == "panic":
        return label
    if key.get("group"):
        names = [choices[0].get(group, group) for group in key["group"].split(".")]
        label += ": " + ", ".join(names)
    if key.get("message"):
        label += " - " + choices[1].get(key["message"], key["message"])
    return " ".join(label.split())


def provision_phone_keys(config):
    choices = None
    for slot, key in enumerate(config["keys"], 1):
        if key["type"] not in PHONE_KEY_ACTIONS:
            continue
        legacy = key.get("number", "").startswith("**")
        key["number"] = phone_key_address(slot)
        if key["type"] == "panic":
            key["label"] = PHONE_KEY_ACTIONS["panic"]
        elif not key.get("label") or (legacy and key["label"] == PHONE_KEY_ACTIONS[key["type"]]):
            if choices is None:
                choices = phone_key_options()
            key["label"] = default_phone_key_label(key, choices)
        elif key["type"] == "message" and key["label"].startswith(PHONE_KEY_ACTIONS["message"] + ":"):
            key["label"] = MESSAGE_LINE_LABEL + key["label"].removeprefix(PHONE_KEY_ACTIONS["message"])


def resolve_phone_key(cur, origin, number):
    extra = EXTRA_PHONE_KEY_DIAL_ADDRESS.fullmatch(number)
    match = extra or PHONE_KEY_ADDRESS.fullmatch(number)
    if not match:
        return
    cur.execute("SELECT prov_config,prov_key_codes FROM `sip-trunks` WHERE id=%s AND device_kind='phone' "
                "AND prov_token IS NOT NULL AND auth='USERPASS'", (origin,))
    row = cur.fetchone()
    slot = int(match[1])
    if not row:
        return
    config = json.loads(row[0])
    if extra:
        key = config.get("extra_keys", {}).get(str(slot))
    else:
        keys = config.get("keys", [])
        key = keys[slot - 1] if slot <= len(keys) else None
    if not key:
        return
    action = key["type"]
    if action not in PHONE_KEY_ACTIONS:
        return
    trigger = "message:" + key["message"] if action == "message" else action
    if action == "manualbell":
        trigger += ":" + key["bell"]
    code = json.loads(row[1] or "{}").get(str(slot))
    return "found", trigger, code, key.get("group"), PHONE_KEY_ACTIONS[action]


def phone_key_codes(form, config, previous):
    from werkzeug.security import generate_password_hash
    existing = json.loads(previous or "{}")
    codes = {}
    config = json.loads(config)
    keys = [(str(slot), key) for slot, key in enumerate(config.get("keys", []), 1)]
    keys.extend(config.get("extra_keys", {}).items())
    for slot, key in keys:
        if key["type"] not in ("page", "message", "panic", "manualbell"):
            continue
        if not form.get(f"protect{slot}"):
            continue
        value = form.get(f"passcode{slot}", "").strip().upper()
        if not value and slot in existing:
            codes[slot] = existing[slot]
        elif re.fullmatch("[0-9A-D]{1,64}", value):
            codes[slot] = generate_password_hash(value, method="pbkdf2:sha256:1000000")
        else:
            raise ValueError(f"Enter a passcode using digits or A-D for key {slot}.")
    return json.dumps(codes) if codes else None


def phone_key_options():
    from endpoints import sip_fetch_groups, sip_fetch_messages
    return [{str(item["id"]): str(item.get("name") or item["id"]) for item in rows}
            for rows in (sip_fetch_groups(), sip_fetch_messages())]


def sip_registration_target(config, settings):
    tcp = str(settings.get("enable_insecure_sip", "1")) == "1"
    tls = str(settings.get("enable_secure_sip")) == "1" and (
        not tcp or covered(config["host"], settings.get("sip_tls_names", ()))
    )
    transport = "TLS" if tls else "TCP" if tcp else "UDP"
    default = 5061 if tls else 5060
    port = config.get("sip_port") or settings.get("secure_sip_port" if tls else "insecure_sip_port")
    try:
        port = int(port)
    except (ValueError, TypeError):
        port = default
    return transport, port if 1 <= port <= 65535 else default


phone_sip_target = sip_registration_target


def parse_sip_device(form, models, device="phone"):
    mac = re.sub(r"[:.\-]", "", form.get("mac", "").strip()).lower()
    if not re.fullmatch("[a-f0-9]{12}", mac) or not int(mac, 16) or int(mac[:2], 16) & 1:
        raise ValueError(f"Enter the {device}'s 12-digit unicast MAC address.")
    model = form.get("model")
    if model not in models:
        raise ValueError(f"Select a {device} model.")
    host = form.get("sip_host", "").strip()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", host):
        raise ValueError("Enter a SIP server hostname or IPv4 address.")
    config = dict(model=model, host=host)
    port = form.get("sip_port", "").strip()
    if port:
        if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
            raise ValueError("Enter a SIP port from 1 to 65535 or leave it blank.")
        config["sip_port"] = int(port)
    return mac, config


def parse_ata(form, models, *, line_voltage_drop=False):
    mac, config = parse_sip_device(form, models, "ATA")
    extensions = [form.get(f"ata_extension_{port}", "").strip()
                  for port in range(1, models[config["model"]] + 1)]
    assigned = [extension for extension in extensions if extension]
    if not assigned:
        raise ValueError("Enter an extension for at least one FXS port.")
    if any(not re.fullmatch(r"[0-9*#]{1,100}", extension) for extension in assigned):
        raise ValueError("Enter extensions using digits, * or #.")
    if len(set(assigned)) != len(assigned):
        raise ValueError("Give each FXS port a different extension.")
    config["extensions"] = extensions
    if line_voltage_drop:
        config["drop_line_voltage"] = form.get("drop_line_voltage", "1") == "1"
    return mac, json.dumps(config)


def ata_fields(request, row, choice, models, *, line_voltage_drop=False):
    config = json.loads(row.get("prov_config") or "{}")
    form = request.form
    locked = bool(row.get("prov_mac"))
    model = config["model"] if locked else form.get("model", next(iter(models)))
    if model not in models and not locked:
        model = next(iter(models))
    mac = escape(form.get("mac", row.get("prov_mac") or ""))
    host = escape(form.get("sip_host", config.get("host") or urlsplit(request.host_url).hostname or ""))
    sip_port = escape(str(form.get("sip_port", config.get("sip_port", ""))))
    options = "".join(f'<option value="{escape(name)}" data-ports="{count}"{" selected" if name == model else ""}>{escape(name)}</option>'
                      for name, count in models.items())
    saved_model = f'<input type="hidden" name="model" value="{escape(model)}">' if locked else ""
    extensions = config.get("extensions", [])
    ports = []
    max_ports = models[model] if locked else max(models.values())
    for port in range(1, max_ports + 1):
        value = escape(form.get(f"ata_extension_{port}", extensions[port - 1] if port <= len(extensions) else ""))
        inactive = port > models.get(model, 0)
        ports.append(
            f'<div class="row" data-ata-port="{port}"{" hidden" if inactive else ""}>'
            f'<label for="ataExtension{port}">FXS port {port} extension</label>'
            f'<input class="control" id="ataExtension{port}" name="ata_extension_{port}" value="{value}" '
            f'maxlength="100" pattern="[0-9*#]+"{" disabled" if inactive else ""}></div>'
        )
    voltage_control = ""
    if line_voltage_drop:
        default = "1" if config.get("drop_line_voltage", True) else "0"
        enabled = form.get("drop_line_voltage", default) == "1"
        voltage = choice("drop_line_voltage", "1", "Enabled (Recommended)", enabled)
        voltage_control = (
            '<div class="row"><span>Drop line voltage at end of calls (required for some hardware to end their page)</span>'
            f'{voltage}<input type="hidden" name="drop_line_voltage" value="0"></div>'
        )
    return f"""<style>[data-ata-port][hidden]{{display:none}}</style>
<div class="row"><label for="ataModel">Model</label>
<select class="control" name="model" id="ataModel"{" disabled" if locked else ""}>{options}</select>{saved_model}</div>
<div class="row"><label for="ataMac">MAC address</label><input class="control" name="mac" id="ataMac" value="{mac}" required></div>
<div class="row"><label for="ataHost">SIP server hostname or IPv4 address</label>
<input class="control" name="sip_host" id="ataHost" value="{host}" required></div>
<div class="row"><label for="ataSipPort">SIP server port (optional)</label>
<input class="control" type="number" name="sip_port" id="ataSipPort" value="{sip_port}" min="1" max="65535"></div>
<div class="hint">Enter at least one extension. Leave unused ports blank.</div>
{"".join(ports)}
{voltage_control}
<script>(()=>{{
const model=document.getElementById('ataModel');
function updatePorts(){{
  const count=Number(model.selectedOptions[0].dataset.ports);
  document.querySelectorAll('[data-ata-port]').forEach(row=>{{
    const input=row.querySelector('input');
    row.hidden=input.disabled=Number(row.dataset.ataPort)>count;
  }});
}}
model.addEventListener('change',updatePorts);updatePorts();
}})()</script>"""


def ata_template(models, *, label, render, line_voltage_drop=False, **options):
    """Build a SIP ATA provisioning template from a model-to-FXS-port mapping."""
    models = dict(models)
    if not models or any(not isinstance(model, str) or not model or type(count) is not int or not 1 <= count <= 255
                         for model, count in models.items()):
        raise ValueError("ATA models must have between 1 and 255 FXS ports.")
    return {
        "sip_target": sip_registration_target,
        **options,
        "kind": "ata",
        "label": label,
        "render": render,
        "parse": partial(parse_ata, models=models, line_voltage_drop=line_voltage_drop),
        "fields": partial(ata_fields, models=models, line_voltage_drop=line_voltage_drop),
        "port_extensions": True,
        "lock_model": True,
    }


def parse_phone_keys(form, models, *, extra_slots=()):
    mac, config = parse_sip_device(form, models)
    model = config["model"]
    keys = [{"type": "Line"}]
    extra_keys = {}
    choices = None
    for i in (*range(2, models[model][0] + 1), *extra_slots):
        mode = form.get(f"key{i}", "Unassigned")
        if mode not in PHONE_KEY_MODES or (i in extra_slots and mode == "Line"):
            raise ValueError("Invalid key type.")
        key = {"type": mode}
        if mode == "SpeedDial" or mode in PHONE_KEY_ACTIONS:
            number = phone_key_address(i) if mode in PHONE_KEY_ACTIONS else form.get(f"number{i}", "").strip()
            label = PHONE_KEY_ACTIONS["panic"] if mode == "panic" else form.get(f"label{i}", "").strip()
            if (mode == "SpeedDial" and not re.fullmatch(r"\+?[0-9*#]{1,64}", number)) or len(label) > 64 or any(ord(c)<32 for c in label):
                raise ValueError(f"Check the number and label for key {i}.")
            key.update(number=number, label=label or (number if mode == "SpeedDial" else ""))
        if mode in ("page", "message", "panic"):
            if choices is None:
                choices = phone_key_options()
            groups = list(dict.fromkeys(form.getlist(f"group{i}")))
            if not groups or not all(g in choices[0] for g in groups):
                raise ValueError(f"Choose at least one recipient group for key {i}.")
            key["group"] = ".".join(groups)
            if mode == "message":
                message = form.get(f"message{i}", "")
                if message not in choices[1]:
                    raise ValueError(f"Choose a message for key {i}.")
                key["message"] = message
        if mode == "manualbell":
            from endpoints import manual_bell_value
            from srv.web.app import current_user
            key["bell"] = manual_bell_value({name: form.get(f"{name}{i}", "") for name in
                                            ("bell_schedule", "bell_sound", "bell_loop")}, current_user())
        if mode in PHONE_KEY_ACTIONS and not key["label"]:
            key["label"] = default_phone_key_label(key, choices)
            key["auto_label"] = True
        if model == "1500":
            rank = {"Line": 0, "Unassigned": 2}
            if rank.get(mode, 1) < rank.get(keys[-1]["type"], 1):
                raise ValueError("On VVX 1500, place lines first, then speed dials and actions, then unused keys.")
        if i in extra_slots:
            extra_keys[str(i)] = key
        else:
            keys.append(key)
    config["keys"] = keys
    if extra_keys:
        config["extra_keys"] = extra_keys
    return mac, config


def phone_key_fields(request, row, models, display, extra="", *, extra_section=None, extra_key_fields=None):
    from endpoints import choice
    form = request.form
    config = json.loads(row.get("prov_config") or "{}")
    locked = config.get("model")
    selected = locked or form.get("model")
    model_options = "".join(f'<option value="{m}" data-count="{n}" data-wall="{int(bool(size))}"'
                            f'{" selected" if selected == m else ""}>{escape(display(m))}</option>'
                            for m,(n,size) in sorted(models.items(), key=lambda item:int(item[0])))
    mac = escape(form.get("mac", row.get("prov_mac") or ""))
    host = escape(form.get("sip_host", config.get("host") or urlsplit(request.host_url).hostname or ""))
    port = escape(str(form.get("sip_port", config.get("sip_port", ""))))
    hidden = f'<input type="hidden" name="model" value="{escape(locked)}">' if locked else ""
    body = f"""<div class="row"><label for="phoneModel">Model</label>
<select id="phoneModel" required class="control" name="model"{" disabled style='opacity:.6;cursor:not-allowed'" if locked else ""}>
<option value="">Select model</option>{model_options}</select>{hidden}</div>
<div class="row"><label>MAC address</label><input class="control" name="mac" required value="{mac}" maxlength="17"></div>
<div class="row"><label>SIP server</label><input class="control" name="sip_host" required value="{host}"></div>
{extra}
<details class="advanced"><summary>Advanced</summary><div class="advanced-body">
<div class="row"><label for="phoneSipPort">SIP port override</label>
<input class="control" type="number" id="phoneSipPort" name="sip_port" min="1" max="65535" placeholder="Use server port" value="{port}"></div>
</div></details>
<style>
.phone-key-section[open] > summary{{color:var(--ops-accent)}}
.phone-key-section [data-slot]:not([hidden]){{display:grid;gap:8px;align-items:end;grid-template-columns:repeat(auto-fit,minmax(min(135px,100%),1fr))}}
.phone-key-section{{overflow:visible}}
.phone-key-section[hidden],.phone-key-section [hidden]{{display:none!important}}
.phone-key-section [data-field]{{min-width:0}}
.phone-key-section summary{{overflow-wrap:anywhere}}
.phone-key-section .dropdown-panel{{position:absolute;top:calc(100% + 6px);bottom:auto;margin:0}}
.phone-key-section select:disabled{{opacity:.6;cursor:not-allowed}}
.phone-key-section [data-field=protect]{{display:grid;gap:6px}}
.phone-key-section label[data-field]{{display:grid;gap:6px}}
</style>
<details id="phoneKeys" class="advanced phone-key-section" hidden><summary>Line keys</summary><div class="advanced-body">
<div data-slot="1"><label data-field="key">Key 1<select class="control" disabled><option value="Line">Extension</option></select></label></div>"""
    keys = config.get("keys", [])
    groups, messages = phone_key_options()
    groups = dict(sorted(groups.items(), key=lambda item: item[1].casefold()))
    schedules, assets = row.get("bell_choices", ({}, []))
    protected = row.get("protected_keys", ())
    count = models[locked][0] if locked else max(n for n, _ in models.values())
    section_title, section_models, extra_slots = extra_section or ("", (), {})
    extra_keys = config.get("extra_keys", {})
    for i in (*range(2, count + 1), *extra_slots):
        if extra_slots and i == next(iter(extra_slots)):
            body += f"""</div></details>
<details id="phoneExtraKeys" class="advanced phone-key-section" data-models="{escape(' '.join(section_models))}" hidden>
<summary>{escape(section_title)}</summary><div class="advanced-body">"""
        key = extra_keys.get(str(i), {}) if i in extra_slots else keys[i-1] if len(keys) >= i else {}
        def select(field, label, items, default):
            value = form.get(field+str(i), default)
            choices = "".join(f'<option value="{escape(k)}"{" selected" if k==value else ""}>{escape(v)}</option>' for k,v in items.items())
            return f'<label data-field="{field}">{label}<select class="control" name="{field}{i}">{choices}</select></label>'
        modes = {mode: label for mode, label in PHONE_KEY_MODES.items() if mode != "Line"} if i in extra_slots else PHONE_KEY_MODES
        body += f'<div data-slot="{i}">' + select("key", extra_slots.get(i, f"Key {i}"), modes, key.get("type","Unassigned"))
        selected_groups = form.getlist(f"group{i}") if form else key.get("group", "").split(".")
        checks = "".join(choice(f"group{i}", gid, name, gid in selected_groups) for gid, name in groups.items())
        body += f"""<div data-field="group">Recipient groups<details class="dropdown-checklist sip-partitions">
<summary>Select groups</summary><div class="dropdown-panel">{checks or "No groups configured."}</div></details></div>"""
        body += select("message","Message",{"":"Choose a message",**messages},key.get("message",""))
        schedule, loop, sound = key.get("bell", ":0:").split(":", 2)
        body += select("bell_schedule", "Bell schedule", {"":"Choose a schedule", **schedules}, schedule)
        body += select("bell_sound", "Sound", {"":"Default Bell Sound", **{a:a for a in assets}}, sound)
        looping = bool(form.get(f"bell_loop{i}")) if form else loop == "1"
        body += f'<div data-field="bell_loop">{choice(f"bell_loop{i}",1,"Loop until hangup",looping)}</div>'
        saved = str(i) in protected
        enabled = bool(form.get(f"protect{i}")) if form else saved
        placeholder = "Enter a new passcode" if saved else "Enter a passcode"
        body += f"""<div data-field="protect">{choice(f"protect{i}",1,"Passcode",enabled)}
<input class="control" type="password" name="passcode{i}" aria-label="Key {i} passcode" autocomplete="new-password"
 pattern="[0-9A-Da-d]+" maxlength="64" placeholder="{placeholder}" data-saved="{int(saved)}"></div>"""
        for field, label in (("number","Dial number"),("label","Label")):
            default = "" if field == "number" and key.get("type") in PHONE_KEY_ACTIONS else key.get(field,"")
            if field == "label" and (key.get("auto_label") or
                    (key.get("number", "").startswith("**") and default == PHONE_KEY_ACTIONS.get(key.get("type")))):
                default = ""
            value = escape(form.get(field+str(i),default))
            body += f'<label data-field="{field}">{label}<input class="control" name="{field}{i}" value="{value}" maxlength="64"></label>'
        if i in extra_slots and extra_key_fields:
            body += f'<div data-field="extra">{extra_key_fields(i, key)}</div>'
        body += "</div>"
    return body + """</div></details><script>
(()=>{
 const model=document.getElementById('phoneModel'), keys=document.getElementById('phoneKeys'), wall=document.getElementById('vvx-wall');
 const extraKeys=document.getElementById('phoneExtraKeys');
 const sections=extraKeys?[keys,extraKeys]:[keys];
 function refresh(){
   const option=model.selectedOptions[0], count=Number(option.dataset.count||0);
   if(wall) wall.hidden=wall.querySelector('input').disabled=option.dataset.wall!=='1';
   keys.hidden=count<1;
   if(extraKeys) extraKeys.hidden=!extraKeys.dataset.models.split(' ').includes(model.value);
   sections.forEach(section=>section.querySelectorAll('[data-slot]').forEach(row=>{
     const mode=row.querySelector('select').value;
     row.hidden=section.hidden||(section===keys&&Number(row.dataset.slot)>count);
     if(row.dataset.slot==='1') return;
     const bell=mode==='manualbell';
     const visible={bell_schedule:bell,bell_sound:bell,bell_loop:bell,protect:bell||['page','message','panic'].includes(mode),key:true,group:['page','message','panic'].includes(mode),message:mode==='message',number:mode==='SpeedDial',label:!['Line','Unassigned','panic'].includes(mode),extra:true};
     row.querySelectorAll('[data-field]').forEach(field=>{
       field.hidden=row.hidden||!visible[field.dataset.field];
       field.querySelectorAll('input,select').forEach(control=>control.disabled=field.hidden);
       if(field.dataset.field==='protect'){
         const code=field.querySelector('input[type=password]');
         code.hidden=code.disabled=field.hidden||!field.querySelector('input[type=checkbox]').checked;
         code.required=!code.disabled&&code.dataset.saved==='0';
       }
       if(field.dataset.field==='group'){
         if(field.hidden) field.querySelector('details').open=false;
         const names=Array.from(field.querySelectorAll('input:checked'),input=>input.closest('label').textContent.trim());
         field.querySelector('summary').textContent=names.join(', ')||'Select groups';
       }
     });
   }));
 }
 document.addEventListener('click',event=>{
   sections.forEach(section=>section.querySelectorAll('.dropdown-checklist[open]').forEach(menu=>{
     if(!menu.contains(event.target)) menu.open=false;
   }));
 });
 model.addEventListener('change',refresh);
 sections.forEach(section=>section.addEventListener('change',refresh));
 refresh();
})();
</script>"""


def reserved_multicast(ip):
    return ip.version == 4 and MULTICAST_FIRST <= ip <= MULTICAST_LAST


def multicast_block(block):
    if not 0 <= block < MULTICAST_BLOCKS:
        raise ValueError("Invalid provisioning multicast block")
    subnet, host = divmod(block, 254)
    return str(MULTICAST_FIRST + (subnet * 256 + host + 1))


def dial_patterns(db, access):
    from sip import routes
    with db.cursor(pymysql.cursors.Cursor) as cur:
        cur.execute("SELECT DISTINCT extension FROM `endpoints-input-siptrunk` "
                    "WHERE (%s='' OR FIND_IN_SET(partition_id,%s)) AND `trigger` NOT LIKE 'nightringer:%%'", (access, access))
        patterns = {str(number).replace("%23", "#") for number, in cur.fetchall() if number}
        for _, _, rules, _ in routes.choices(cur, access):
            patterns.update(rules)
        return sorted(patterns)


def invalid_digit_patterns(patterns, max_size=None):
    digits = "0123456789"
    rules = {rule.upper() for rule in patterns if re.fullmatch(r"\+?[0-9X*#]+\.?|\.", rule, re.I)}
    pending = [("", rules)]
    invalid = []
    size = 0

    while pending:
        prefix, suffixes = pending.pop()
        if not suffixes and prefix:
            invalid.append(prefix)
            size += len(prefix) + 1
            if max_size is not None and size > max_size:
                break
            continue

        continuations = suffixes - {""}
        if prefix and (not continuations or continuations == {"."}):
            continue

        wildcard = {suffix[1:] for suffix in continuations if suffix[0] == "X"}
        if "." in continuations:
            wildcard.add(".")
        branches = {digit: set(wildcard) for digit in digits}
        for suffix in continuations:
            first = suffix[0]
            if first not in "X.":
                branches.setdefault(first, set()).add(suffix[1:])

        if branches["0"] and all(branches[digit] == branches["0"] for digit in digits):
            branches["X"] = branches["0"]
            for digit in digits:
                del branches[digit]

        pending.extend((prefix + digit, remaining) for digit, remaining in sorted(branches.items(), reverse=True))

    return invalid


def console_dial_patterns(db, row, max_size=None):
    patterns = dial_patterns(db, row["partition_ids"] or "")
    try:
        config = json.loads(row["prov_config"] or "{}")
    except json.JSONDecodeError:
        config = {}
    extra_addresses = []
    if isinstance(config, dict):
        keys = config.get("keys")
        if isinstance(keys, list):
            patterns.extend(key["number"] for key in keys if isinstance(key, dict)
                            and key.get("type") == "SpeedDial" and isinstance(key.get("number"), str))
        extra_keys = config.get("extra_keys")
        if isinstance(extra_keys, dict):
            extra_addresses = [extra_phone_key_dial_address(slot) for slot, key in extra_keys.items()
                               if re.fullmatch(r"[1-9][0-9]?", slot) and isinstance(key, dict)
                               and key.get("type") in (*PHONE_KEY_ACTIONS, "SpeedDial")]
    patterns.extend(invalid_digit_patterns([*patterns, *extra_addresses], max_size))
    return sorted(set(patterns))


def compact_digit_patterns(patterns):
    groups = {}
    fixed = []
    for pattern in patterns:
        if pattern and pattern[-1] in "0123456789":
            groups.setdefault(pattern[:-1], set()).add(pattern[-1])
        else:
            fixed.append(pattern)
    for prefix, digits in groups.items():
        suffixes = [prefix + digit for digit in sorted(digits)]
        if len(digits) == 10:
            fixed.append(prefix + "x")
        elif sum(map(len, suffixes)) + len(suffixes) - 1 > len(prefix) + len(digits) + 2:
            fixed.append(prefix + "[" + "".join(sorted(digits)) + "]")
        else:
            fixed.extend(suffixes)
    return sorted(fixed)


def uses_dial_patterns(template):
    return template.get("kind") in CONSOLE_KINDS or template.get("dialplan")


def private_address(value):
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    if ip.version == 6:
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        else:
            return ip in ipaddress.ip_network("fc00::/7")
    return any(ip in ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


@lru_cache(maxsize=64)
def load_templates(path, stamp):
    spec = importlib.util.spec_from_file_location("ops_provisioning_" + path.parent.parent.name, path)
    provider = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(provider)
    return provider.TEMPLATES


def templates():
    import endpoints
    packages = endpoints.discover_endpoint_modules(extract_if_trusted=True)
    if not packages:
        return {}
    try:
        enabled = endpoints.sip_query_all("SELECT dir,enabled FROM endpointmodulesloaded")
    except pymysql.err.ProgrammingError as exc:
        if exc.args[0] != 1146:
            raise
        endpoints.ensure_module_registry_table()
        enabled = []
    states = {r["dir"]: str(r["enabled"]).lower() == "true" for r in enabled}
    result = {}
    for name, info in packages.items():
        if not endpoints.endpoint_module_can_load(info) or not states.get(name, not states):
            continue
        path = Path(info["web_path"]) / "provisioning.py"
        if not path.is_file() or path.is_symlink():
            continue
        try:
            for key, template in load_templates(path, path.stat().st_mtime_ns).items():
                if not re.fullmatch("[a-zA-Z0-9_-]{1,48}", key) or template["kind"] not in CONSOLE_KINDS | {"speaker", "ata"}:
                    continue
                template_id = f"prov_{name}_{key}"
                if template_id in result:
                    raise ValueError("Duplicate provisioning template identifier")
                result[template_id] = dict(template, module=name)
        except Exception:
            logging.exception("Cannot load provisioning templates for %s", name)
    return result


def urls(request, template):
    host = urlsplit(request.host_url).hostname
    if ":" in host:
        host = f"[{host}]"
    path = "phoneprov/" + template.get("profile_filename", "")
    label = escape(template.get("profile_label", "Phone provisioning URL"))
    instructions = escape(template.get("profile_instructions", "Use this directory as the provisioning server address."))
    return f"""<div class="grid"><span class="hint">{instructions}</span>
<label>{label}<input class="control" readonly onclick="this.select()" value="{escape(request.host_url + path)}"></label>
<label>TFTP {label}<input class="control" readonly onclick="this.select()" value="tftp://{escape(host)}:69/{escape(path)}"></label></div>"""


def neighbor_mac(peer):
    try:
        with open("/proc/net/arp") as entries:
            for line in entries:
                fields = line.split()
                if len(fields) >= 4 and fields[0] == peer and int(fields[2], 16) & 2:
                    return fields[3].replace(":", "").lower()
    except (OSError, ValueError):
        pass
    return ""


def fetch(connect, path, peer, head=False, web_root=None):
    match = re.fullmatch(r"/?(?:phoneprov/(?:([0-9a-f]{32})/)?)?([a-zA-Z0-9_-][a-zA-Z0-9._-]{0,190})", path)
    if not match:
        return
    token, filename = match.groups()
    shared = not token
    profile_base = (web_root or "").rstrip("/") + "/phoneprov/"
    mac = None
    if shared:
        if not private_address(peer):
            return
        found = re.search(r"[0-9a-f]{12}(?=[._-]|$)", filename, re.I)
        if not found:
            for template in templates().values():
                if template.get("bootstrap"):
                    result = template["bootstrap"](filename, profile_base)
                    if result:
                        return result
            return
        mac = found.group().lower()
        neighbor = neighbor_mac(peer)
        if neighbor and neighbor != mac:
            return
    with connect() as db, db.cursor(pymysql.cursors.DictCursor) as cur:
        lookup = "prov_mac" if shared else "prov_token"
        cur.execute(f"SELECT prov_template,prov_slot,prov_token FROM `sip-trunks` WHERE {lookup}=%s",
                    (mac if shared else token,))
        ref = cur.fetchone()
        if not ref or not ref["prov_token"]:
            return
        token = ref["prov_token"]
        db.commit()
        template = templates().get(ref["prov_template"])
        if not template:
            return
        cur.execute("SELECT parameter,value FROM systemsettings WHERE parameter IN "
                    "('enable_secure_sip','enable_insecure_sip','secure_sip_port','insecure_sip_port','sidebar_logo_light','product_name')")
        settings = {item["parameter"]: item["value"] for item in cur.fetchall()}
        if str(settings.get("enable_secure_sip")) == "1":
            from sip.tls_config import installed_names
            settings["sip_tls_names"] = installed_names(cur)
        limit = template.get("slots", 0)
        if limit and ref["prov_slot"] is None:
            cur.execute("SELECT GET_LOCK('ops-provision-slot',10) AS acquired")
            if not cur.fetchone()["acquired"]:
                raise RuntimeError("Provisioning allocation busy")
        db.begin()
        cur.execute("SELECT id,name,username,password,partition_ids,answer_method,prov_mac,prov_config,prov_grace,prov_slot,prov_rotate_after,"
                    "prov_push AS push_secret,prov_root AS root_url,prov_peer,connected_server,prov_key_codes FROM `sip-trunks` "
                    "WHERE prov_token=%s AND prov_template=%s FOR UPDATE", (token, ref["prov_template"]))
        row = cur.fetchone()
        if not row:
            return
        if shared and not neighbor:
            bound = row["connected_server"] or row["prov_peer"]
            if bound and peer != bound:
                return
        if limit and row["prov_slot"] is None:
            cur.execute("SELECT prov_slot FROM `sip-trunks` WHERE prov_template=%s AND prov_slot IS NOT NULL", (ref["prov_template"],))
            used = {item["prov_slot"] for item in cur.fetchall()}
            row["prov_slot"] = next((slot for slot in range(limit) if slot not in used), None)
        accounts = {1: row}
        if template.get("port_extensions"):
            extensions = json.loads(row["prov_config"])["extensions"]
            cur.execute("SELECT id,name,username,password,prov_grace,prov_rotate_after,prov_port "
                        "FROM `sip-trunks` WHERE prov_parent=%s ORDER BY prov_port FOR UPDATE", (row["id"],))
            accounts.update({account["prov_port"]: account for account in cur.fetchall()})
            active = {port: extension for port, extension in enumerate(extensions, 1) if extension}
            if not active.keys() <= accounts.keys():
                raise ValueError("Missing SIP account for a configured ATA port.")
            row["ata_ports"] = {
                port: {"name": accounts[port]["name"], "username": accounts[port]["username"], "extension": extension}
                for port, extension in active.items()
            }
            accounts = {port: accounts[port] for port in active}
            if 1 not in accounts:
                for field in ("password", "prov_rotate_after", "prov_grace"):
                    row.pop(field)
        credentials = {}
        for line, account in accounts.items():
            credentials[line] = (account.pop("password"), account.pop("prov_rotate_after"),
                                 json.loads(account.pop("prov_grace") or "{}"))
        row["peer"] = peer
        row["root_url"] = row["root_url"] or ""
        root = row["root_url"] if not web_root or web_root.startswith("tftp:") else web_root
        row["file_base"] = root.rstrip("/") + "/phoneprov/"
        row["profile_base"] = profile_base if web_root else row["file_base"]
        if not shared:
            row["file_base"] += token + "/"
        if template.get("port_extensions"):
            row["profile_url_base"] = row["file_base"]
            if web_root and web_root.startswith("tftp:"):
                row["profile_url_base"] = profile_base if shared else f"{profile_base}{token}/"
        row["push_secret"] = row["push_secret"] or secrets.token_hex(16)
        if uses_dial_patterns(template):
            max_size = template.get("dial_pattern_limit")
            row["dial_patterns"] = console_dial_patterns(db, row, max_size)
        generated = {}
        now = time.time()

        def password(line=1):
            if line not in generated:
                previous, rotate_after, _ = credentials[line]
                rotate = not previous or (rotate_after is not None and now >= rotate_after)
                generated[line] = (secrets.token_hex(16) if rotate else previous, rotate)
            return generated[line][0]

        result = template["render"](row, filename, settings, password)
        if result and generated and not head:
            audio = row.get("provisioned_audio")
            target = profile_target(template, row["prov_config"], settings)
            cur.execute("UPDATE `sip-trunks` SET prov_peer=%s,prov_slot=%s,prov_audio=%s,prov_sip_target=%s,"
                        "prov_sync_user=NULL,prov_sync_due=NULL WHERE id=%s",
                        (peer,row["prov_slot"],json.dumps(audio) if audio else None,target,row["id"]))
            for line, (secret, rotate) in generated.items():
                previous, rotate_after, grace = credentials[line]
                grace = {value: expiry for value, expiry in grace.items() if expiry > now}
                if previous and rotate:
                    expires = min(now + 120, rotate_after + 86400)
                    if expires > now:
                        grace[previous] = expires
                cur.execute("UPDATE `sip-trunks` SET password=%s,prov_grace=%s,prov_grace_until=%s,prov_push=%s,"
                            "prov_rotate_after=%s WHERE id=%s",
                            (secret, json.dumps(grace) if grace else None, int(max(grace.values()))+1 if grace else None,
                             row["push_secret"] if line == 1 else None,
                             int(now)+86400 if rotate or rotate_after is None else rotate_after, accounts[line]["id"]))
        db.commit()
        return result


def transfer(connect, stop, packet, peer, slots):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(peer)
            sock.settimeout(1)
            parts = packet[2:].split(b"\0")
            if packet[:2] != b"\0\1" or len(parts) < 3 or parts[1].lower() != b"octet":
                sock.send(b"\0\5\0\4Read only, octet mode\0")
                return
            result = fetch(connect, parts[0].decode("ascii", "replace"), peer[0],
                           web_root=f"tftp://{sock.getsockname()[0]}:69/")
            if not result:
                sock.send(b"\0\5\0\1Not found\0")
                return
            data = result[0]
            for block in range(1, len(data)//512 + 2):
                chunk = struct.pack("!HH", 3, block) + data[(block-1)*512:block*512]
                for attempt in range(4):
                    if stop.is_set():
                        return
                    sock.send(chunk)
                    try:
                        if sock.recv(516) == struct.pack("!HH", 4, block):
                            break
                    except socket.timeout:
                        continue
                else:
                    return
    except OSError:
        return
    except Exception:
        logging.exception("Phone provisioning failed")
    finally:
        slots.release()


def serve_tftp(connect, stop, address=("0.0.0.0", 69)):
    slots = threading.BoundedSemaphore(12)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener:
        try:
            listener.bind(address)
        except OSError:
            logging.exception("Cannot listen for phone provisioning on UDP %s", address[1])
            return
        listener.settimeout(.5)
        while not stop.is_set():
            try:
                packet, peer = listener.recvfrom(1024)
            except socket.timeout:
                continue
            if packet[:2] in (b"\0\1", b"\0\2") and slots.acquire(False):
                threading.Thread(target=transfer, args=(connect, stop, packet, peer, slots), daemon=True).start()

def local_interfaces():
    networks = []
    stats = psutil.net_if_stats()
    for name, addresses in psutil.net_if_addrs().items():
        if name not in stats or not stats[name].isup:
            continue
        for addr in addresses:
            if addr.family != socket.AF_INET or not addr.netmask or addr.ptp:
                continue
            interface = ipaddress.IPv4Interface((addr.address, addr.netmask))
            if not interface.ip.is_loopback:
                networks.append(interface)
    return sorted(networks, key=lambda item: item.network.prefixlen, reverse=True)


def audio_groups(rows, modules, peers):
    unicast, groups = [], {}
    interfaces = None
    providers = None
    for row in rows:
        if not row.get("prov_audio"):
            unicast.append(row)
            continue
        if providers is None:
            providers = templates()
        template = providers.get(row["prov_template"], {})
        provider = template.get("module")
        plan = json.loads(row["prov_audio"])
        mode = plan.get("delivery")
        if mode not in ("auto", "multicast"):
            unicast.append(row)
            continue
        if not hasattr(modules.get(provider), "start_provisioned_audio"):
            if mode == "auto":
                unicast.append(row)
            continue
        if interfaces is None:
            try:
                interfaces = local_interfaces()
            except (OSError, ValueError, psutil.Error):
                interfaces = []
        address = peers.get(row["username"])
        if not address:
            continue
        peer = ipaddress.ip_address(address)
        interface = next((item for item in interfaces if peer in item.network and
                          peer not in (item.network.network_address,item.network.broadcast_address)), None)
        if interface is None and mode == "auto":
            unicast.append(row)
            continue
        groups.setdefault(provider, []).append(dict(plan, id=row["id"], interface=str(interface.ip) if interface else None))
    return unicast, groups


def dialplan_snapshot(db):
    with db.cursor(pymysql.cursors.Cursor) as cur:
        cur.execute("SELECT id,prov_token,username,partition_ids,prov_template FROM `sip-trunks` "
                    "WHERE prov_token IS NOT NULL AND password IS NOT NULL ORDER BY id")
        phones = cur.fetchall()
    if not phones:
        return {}
    providers = templates()
    patterns = {}
    result = {}
    for key, token, username, access, provider in phones:
        template = providers.get(provider, {})
        if not (uses_dial_patterns(template) and template.get("check_sync")):
            continue
        access = access or ""
        if access not in patterns:
            patterns[access] = dial_patterns(db, access)
        result[key, token] = username, patterns[access]
    return result


def profile_target(template, raw, settings):
    if not template.get("sip_target"):
        return None
    config = json.loads(raw)
    transport, port = template["sip_target"](config, settings)
    matched = transport == "TLS" and covered(config.get("host"), settings.get("sip_tls_names", ()))
    return f"{transport}:{port}:{int(matched)}"


def queue_sip_changes(server, settings):
    providers = templates()
    if not providers:
        return
    with server.connect_db() as db, db.cursor(pymysql.cursors.DictCursor) as cur:
        cur.execute("SELECT id,prov_template,prov_config,prov_token,prov_sip_target FROM `sip-trunks` "
                    "WHERE prov_token IS NOT NULL AND ((password IS NOT NULL AND password<>'') "
                    "OR (prov_port=0 AND prov_sip_target IS NOT NULL))")
        for row in cur.fetchall():
            template = providers.get(row["prov_template"], {})
            if not template.get("check_sync"):
                continue
            try:
                target = profile_target(template, row["prov_config"], settings)
            except (ValueError, TypeError, KeyError):
                logging.warning("Invalid provisioning settings for device %s", row["id"])
                continue
            if target and target != row["prov_sip_target"]:
                cur.execute("UPDATE `sip-trunks` SET prov_sync_due=0,prov_sync_user=COALESCE(prov_sync_user,username) "
                            "WHERE id=%s AND prov_token=%s AND NOT (prov_sip_target <=> %s)",
                            (row["id"], row["prov_token"], target))
        db.commit()


def provisioning_registrations(server):
    now = time.time()
    with server.lock:
        return {username for username in server.registration_peers if server.registrations.get(username, 0) > now}


def sync_device(server, template, username):
    handler = template.get("sync_device")
    if handler is not None:
        handler(server, username)
    else:
        server.notify_check_sync(username, template.get("sync_event", "check-sync"))


def sync_dialplans(server):
    online = provisioning_registrations(server)
    if not online:
        return
    targets = []
    with server.connect_db() as db, db.cursor(pymysql.cursors.Cursor) as cur:
        cur.execute("SELECT t.id,t.username,t.prov_sync_user,t.prov_token,t.prov_template,t.prov_port FROM `sip-trunks` t "
                    "WHERE t.prov_sync_due<=UNIX_TIMESTAMP() AND t.prov_token IS NOT NULL "
                    "AND NOT EXISTS (SELECT 1 FROM `sip-trunks` other "
                    "WHERE other.username=t.prov_sync_user AND other.id<>t.id AND t.username<>t.prov_sync_user)")
        for key, username, previous, token, provider, port in cur.fetchall():
            target = username if username in online else previous
            if port is not None:
                cur.execute("SELECT username FROM `sip-trunks` WHERE prov_parent=%s ORDER BY prov_port", (key,))
                target = next((child for (child,) in cur.fetchall() if child in online), target)
            if target not in online:
                continue
            cur.execute("UPDATE `sip-trunks` SET prov_sync_due=UNIX_TIMESTAMP()+60 "
                        "WHERE id=%s AND prov_token=%s AND prov_sync_due<=UNIX_TIMESTAMP()", (key, token))
            if cur.rowcount:
                targets.append((key, target, provider))
            if len(targets) >= 32:
                break
        if targets:
            db.commit()
    providers = templates() if targets else {}
    for key, username, provider in targets:
        try:
            template = providers.get(provider, {})
            if template.get("check_sync"):
                sync_device(server, template, username)
        except (ValueError, OSError):
            logging.warning("Could not send dialplan check-sync to device %s", key)


def request_sync(key, *, device_action=None):
    from endpoints import connect_endpoint_ipc, recv_line
    from srv.plugin_sip import TOKEN_ENV
    token = os.getenv(TOKEN_ENV)
    if not token:
        raise ValueError("SIP runtime unavailable.")
    try:
        with connect_endpoint_ipc(timeout=5) as conn:
            operation = f" {device_action}" if device_action else ""
            conn.sendall(f"PROVISION_SYNC {token} {int(key)}{operation}\n".encode())
            result = json.loads(recv_line(conn))
    except (OSError, ValueError) as exc:
        raise ValueError("Could not reach the SIP runtime.") from exc
    if not result.get("ok"):
        raise ValueError(result.get("error") or "Could not notify the device.")


def handle_sync(conn, parts):
    from endpoints import send_ipc_json, sip_query_all
    from srv.plugin_sip import runtime_token
    from sip.index import sip_server
    if not runtime_token or len(parts) not in (3, 4) or not secrets.compare_digest(runtime_token, parts[1]):
        send_ipc_json(conn, {"ok":False})
        return
    try:
        key = int(parts[2])
        rows = sip_query_all("SELECT username,prov_template FROM `sip-trunks` WHERE id=%s AND speaker_delay IS NOT NULL", (key,))
        template = templates().get(rows[0]["prov_template"], {}) if rows else {}
        device_action = None
        if len(parts) == 4:
            device_action = template.get("device_actions", {}).get(parts[3])
            if device_action is None:
                raise ValueError("Unsupported device action.")
        elif not template.get("check_sync"):
            raise ValueError("This device does not support reprovisioning.")
        username = rows[0]["username"]
        if template.get("port_extensions"):
            online = provisioning_registrations(sip_server)
            if username not in online:
                ports = sip_query_all("SELECT username FROM `sip-trunks` WHERE prov_parent=%s ORDER BY prov_port", (key,))
                username = next((port["username"] for port in ports if port["username"] in online), username)
        if device_action is None:
            sync_device(sip_server, template, username)
        else:
            device_action["run"](sip_server, username)
    except (ValueError,OSError) as exc:
        send_ipc_json(conn, {"ok":False, "error":str(exc)})
    else:
        send_ipc_json(conn, {"ok":True})
