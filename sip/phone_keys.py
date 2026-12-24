import json
import re
from html import escape
from urllib.parse import urlsplit

from sip.tls_config import covered


ACTIONS = {"page": "Paging", "message": "Send Message", "panic": "Panic Button",
           "manualbell": "Manual Bell", "#echotest": "Echo Test", "#testtone": "Test Tone"}
MODES = {"Line": "Extension", "SpeedDial": "Speed dial", **ACTIONS, "Unassigned": "Unused"}
ADDRESS = re.compile(r"linekey([1-9][0-9]?)", re.I)


def address(slot):
    return f"linekey{slot}"


def default_label(key, choices):
    label = ACTIONS[key["type"]]
    if key.get("group"):
        names = [choices[0].get(group, group) for group in key["group"].split(".")]
        label += ": " + ", ".join(names)
    if key.get("message"):
        label += " - " + choices[1].get(key["message"], key["message"])
    return " ".join(label.split())


def provision_keys(config):
    choices = None
    for slot, key in enumerate(config["keys"], 1):
        if key["type"] not in ACTIONS:
            continue
        legacy = key.get("number", "").startswith("**")
        key["number"] = address(slot)
        if not key.get("label") or (legacy and key["label"] == ACTIONS[key["type"]]):
            if choices is None:
                choices = options()
            key["label"] = default_label(key, choices)


def resolve(cur, origin, number):
    match = ADDRESS.fullmatch(number)
    if not match:
        return
    cur.execute("SELECT prov_config,prov_key_codes FROM `sip-trunks` WHERE id=%s AND device_kind='phone' "
                "AND prov_token IS NOT NULL AND auth='USERPASS'", (origin,))
    row = cur.fetchone()
    slot = int(match[1])
    if not row:
        return
    keys = json.loads(row[0]).get("keys", [])
    if slot > len(keys):
        return
    key = keys[slot-1]
    action = key["type"]
    if action not in ACTIONS:
        return
    trigger = "message:" + key["message"] if action == "message" else action
    if action == "manualbell":
        trigger += ":" + key["bell"]
    code = json.loads(row[1] or "{}").get(str(slot))
    return "found", trigger, code, key.get("group"), ACTIONS[action]


def key_codes(form, config, previous):
    from werkzeug.security import generate_password_hash
    existing = json.loads(previous or "{}")
    codes = {}
    for slot, key in enumerate(json.loads(config).get("keys", []), 1):
        if key["type"] not in ("page", "message", "panic", "manualbell"):
            continue
        if not form.get(f"protect{slot}"):
            continue
        value = form.get(f"passcode{slot}", "").strip().upper()
        if not value and str(slot) in existing:
            codes[str(slot)] = existing[str(slot)]
        elif re.fullmatch("[0-9A-D]{1,64}", value):
            codes[str(slot)] = generate_password_hash(value, method="pbkdf2:sha256:1000000")
        else:
            raise ValueError(f"Enter a passcode using digits or A-D for key {slot}.")
    return json.dumps(codes) if codes else None


def options():
    from endpoints import sip_fetch_groups, sip_fetch_messages
    return [{str(item["id"]): str(item.get("name") or item["id"]) for item in rows}
            for rows in (sip_fetch_groups(), sip_fetch_messages())]


def sip_target(config, settings):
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


def parse(form, models):
    mac = re.sub(r"[:.\-]", "", form.get("mac", "").strip()).lower()
    if not re.fullmatch("[a-f0-9]{12}", mac) or not int(mac, 16) or int(mac[:2], 16) & 1:
        raise ValueError("Enter the phone's 12-digit unicast MAC address.")
    model = form.get("model")
    if model not in models:
        raise ValueError("Select a phone model.")
    host = form.get("sip_host", "").strip()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", host):
        raise ValueError("Enter a SIP server hostname or IPv4 address.")
    keys = [{"type": "Line"}]
    choices = None
    for i in range(2, models[model][0] + 1):
        mode = form.get(f"key{i}", "Unassigned")
        if mode not in MODES:
            raise ValueError("Invalid key type.")
        key = {"type": mode}
        if mode == "SpeedDial" or mode in ACTIONS:
            number = address(i) if mode in ACTIONS else form.get(f"number{i}", "").strip()
            label = form.get(f"label{i}", "").strip()
            if (mode == "SpeedDial" and not re.fullmatch(r"\+?[0-9*#]{1,64}", number)) or len(label) > 64 or any(ord(c)<32 for c in label):
                raise ValueError(f"Check the number and label for key {i}.")
            key.update(number=number, label=label or (number if mode == "SpeedDial" else ""))
        if mode in ("page", "message", "panic"):
            if choices is None:
                choices = options()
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
        if mode in ACTIONS and not key["label"]:
            key["label"] = default_label(key, choices)
            key["auto_label"] = True
        if model == "1500":
            rank = {"Line": 0, "Unassigned": 2}
            if rank.get(mode, 1) < rank.get(keys[-1]["type"], 1):
                raise ValueError("On VVX 1500, place lines first, then speed dials and actions, then unused keys.")
        keys.append(key)
    config = dict(model=model, host=host, keys=keys)
    port = form.get("sip_port", "").strip()
    if port:
        if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
            raise ValueError("Enter a SIP port from 1 to 65535 or leave it blank.")
        config["sip_port"] = int(port)
    return mac, config


def fields(request, row, models, display, extra=""):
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
#phoneKeys[open] > summary{{color:var(--ops-accent)}}
#phoneKeys [data-slot]:not([hidden]){{display:grid;gap:8px;align-items:end;grid-template-columns:repeat(auto-fit,minmax(min(135px,100%),1fr))}}
#phoneKeys{{overflow:visible}}
#phoneKeys[hidden],#phoneKeys [hidden]{{display:none!important}}
#phoneKeys [data-field]{{min-width:0}}
#phoneKeys summary{{overflow-wrap:anywhere}}
#phoneKeys .dropdown-panel{{position:absolute;top:calc(100% + 6px);bottom:auto;margin:0}}
#phoneKeys select:disabled{{opacity:.6;cursor:not-allowed}}
#phoneKeys [data-field=protect]{{display:grid;gap:6px}}
#phoneKeys label[data-field]{{display:grid;gap:6px}}
</style>
<details id="phoneKeys" class="advanced" hidden><summary>Line keys</summary><div class="advanced-body">
<div data-slot="1"><label data-field="key">Key 1<select class="control" disabled><option value="Line">Extension</option></select></label></div>"""
    keys = config.get("keys", [])
    groups, messages = options()
    groups = dict(sorted(groups.items(), key=lambda item: item[1].casefold()))
    schedules, assets = row.get("bell_choices", ({}, []))
    protected = row.get("protected_keys", ())
    count = models[locked][0] if locked else max(n for n, _ in models.values())
    for i in range(2, count + 1):
        key = keys[i-1] if len(keys) >= i else {}
        def select(field, label, items, default):
            value = form.get(field+str(i), default)
            choices = "".join(f'<option value="{escape(k)}"{" selected" if k==value else ""}>{escape(v)}</option>' for k,v in items.items())
            return f'<label data-field="{field}">{label}<select class="control" name="{field}{i}">{choices}</select></label>'
        body += f'<div data-slot="{i}">' + select("key", f"Key {i}", MODES, key.get("type","Unassigned"))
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
            default = "" if field == "number" and key.get("type") in ACTIONS else key.get(field,"")
            if field == "label" and (key.get("auto_label") or
                    (key.get("number", "").startswith("**") and default == ACTIONS.get(key.get("type")))):
                default = ""
            value = escape(form.get(field+str(i),default))
            body += f'<label data-field="{field}">{label}<input class="control" name="{field}{i}" value="{value}" maxlength="64"></label>'
        body += "</div>"
    return body + """</div></details><script>
(()=>{
 const model=document.getElementById('phoneModel'), keys=document.getElementById('phoneKeys'), wall=document.getElementById('vvx-wall');
 function refresh(){
   const option=model.selectedOptions[0], count=Number(option.dataset.count||0);
   if(wall) wall.hidden=wall.querySelector('input').disabled=option.dataset.wall!=='1';
   keys.hidden=count<1;
   keys.querySelectorAll('[data-slot]').forEach(row=>{
     const mode=row.querySelector('select').value;
     row.hidden=Number(row.dataset.slot)>count;
     if(row.dataset.slot==='1') return;
     const bell=mode==='manualbell';
     const visible={bell_schedule:bell,bell_sound:bell,bell_loop:bell,protect:bell||['page','message','panic'].includes(mode),key:true,group:['page','message','panic'].includes(mode),message:mode==='message',number:mode==='SpeedDial',label:!['Line','Unassigned'].includes(mode)};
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
   });
 }
 document.addEventListener('click',event=>{
   keys.querySelectorAll('.dropdown-checklist[open]').forEach(menu=>{
     if(!menu.contains(event.target)) menu.open=false;
   });
 });
 model.onchange=keys.onchange=refresh;
 refresh();
})();
</script>"""
