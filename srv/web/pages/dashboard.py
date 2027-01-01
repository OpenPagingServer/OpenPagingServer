from srv.web.app import *
from active_broadcast_store import broadcast_waiting_for_delivery
from group_features import record_is_immediate
from srv.broadcast_engagement import activity_for
from srv.web.pages.broadcast_engagement import actions_html, is_audio_only
import base64
import hashlib
import json
import mimetypes
import re
from srv.web.pages.dashboard_widgets import WIDGET_STYLE, widgets_html
from urllib.parse import quote
from broadcasts import render_message_markdown
from srv.web.pages.messages.form_common import MARKDOWN_STYLESHEET
from srv.web.font_support import CSS_GENERIC_FONTS, font_css_string, font_face_css, normalize_message_font, system_fonts
from srv import is_disk_full_error

LATEST_BROADCAST_COUNT = 3
ICON_DATA_URI_CACHE = {}
STORAGE_FULL_WARNING = (
    '<div class="flash error" role="alert">Server storage is full. '
    'Some dashboard data is unavailable, and broadcasts cannot be sent until storage is available. '
    'Contact your system administrator.</div>'
)


def _icon_data_uri(icon_name):
    name = str(icon_name or "").strip()
    if not name:
        return ""
    path = ASSET_DIR / name
    try:
        if not path.is_file():
            return ""
        stat = path.stat()
        cache_key = (str(path), int(stat.st_mtime_ns), int(stat.st_size))
        cached = ICON_DATA_URI_CACHE.get(name)
        if cached and cached.get("key") == cache_key:
            return cached.get("data") or ""
        raw = path.read_bytes()
    except Exception:
        return ""
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    data_uri = f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")
    ICON_DATA_URI_CACHE[name] = {"key": cache_key, "data": data_uri}
    if len(ICON_DATA_URI_CACHE) > 256:
        ICON_DATA_URI_CACHE.pop(next(iter(ICON_DATA_URI_CACHE)), None)
    return data_uri


def _text_color_for(background):
    token = str(background or "").lstrip("#")
    try:
        r, g, b = int(token[0:2], 16), int(token[2:4], 16), int(token[4:6], 16)
    except (ValueError, IndexError):
        return "#FFFFFF"
    luminance = (0.299 * r + 0.587 * g + 0.114 * b) / 255
    return "#1A1A1A" if luminance > 0.6 else "#FFFFFF"


def _active_records_for(user_id, *, received=False):
    now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    records = []
    for record in list_active_broadcasts(limit=500):
        if record.get("delivery_partitioned") or broadcast_waiting_for_delivery(record):
            continue
        if str(record.get("delivery") or "") == "failed":
            continue
        if str(record.get("runtime_kind") or "").strip().lower() in {"livepage", "linein"} and str(record.get("delivery") or "").strip().lower() not in {"live", "pending"} and not str(record.get("delivery") or "").strip().lower().startswith("sending"):
            continue
        expires = str(record.get("expires") or "").strip()
        if expires and expires <= now_text:
            continue
        if not user_in_broadcast(user_id, record):
            continue
        records.append(record)
    activity = activity_for((record.get("source_broadcast_id") or record["id"] for record in records), user_id)
    result = []
    for record in records:
        state = activity.get(record.get("source_broadcast_id") or record["id"], {})
        seen = bool(state.get("seen_at")) if state else str(user_id) in {str(item) for item in record.get("seen_user_ids") or []}
        if not received and (
            state.get("acknowledged_at") or (seen and (record_is_immediate(record) or is_audio_only(record)))
        ):
            continue
        result.append(dict(record, recipient_state=state, recipient_controls=str(user_id).isdigit()))
    return result



def _has_audio(record):
    return bool(first_audio_name(record) or str(record.get("runtime_recording") or "").strip())


def _resolved_name(record):
    runtime_kind = str(record.get("runtime_kind") or "").strip().lower()
    msg_type = str(record.get("type") or "").strip().lower()
    if runtime_kind == "bell":
        return "Bell"
    if runtime_kind == "livepage" or msg_type == "page":
        return "Live Page"
    return str(record.get("name") or "").strip()


def _compact_message_text(value):
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    return re.sub(r"\n{3,}", "\n\n", text)


def message_audio_button(behavior):
    return f"""<button type="button" class="msg-audio-btn" {behavior} data-state="stopped" aria-label="Play audio">
        <svg class="msg-audio-play" viewBox="0 0 24 24" aria-hidden="true"><path d="M8 5v14l11-7z"/></svg>
        <svg class="msg-audio-stop" viewBox="0 0 24 24" aria-hidden="true" style="display:none;"><path d="M6 6h12v12H6z"/></svg>
    </button>"""


def _message_card(record, *, image_url=None, audio_preview=None, expand_image=True, received=False):
    color_raw = str(record.get("color") or "").strip()
    color = normalize_color(color_raw) if color_raw else ""
    text_color = _text_color_for(color) if color else ""
    icon_uri = _icon_data_uri(record.get("icon"))
    icon_html = f'<img class="msg-icon" src="{h(icon_uri)}" alt="">' if icon_uri else ""
    longmessage = str(record.get("longmessage") or "")
    shortmessage = _compact_message_text(record.get("shortmessage"))
    name = _compact_message_text(_resolved_name(record))
    body = ""
    font_name = normalize_message_font(record.get("font"))
    font_family = font_name if font_name in CSS_GENERIC_FONTS else font_css_string(font_name)
    font_style = f' style="font-family:{h(font_family)},sans-serif;"' if font_name else ""
    if name:
        body += f'<div class="msg-name"{font_style}>{h(name)}</div>'
    if shortmessage:
        body += f'<div class="msg-short"{font_style}>{h(shortmessage)}</div>'
    if longmessage.strip():
        rendered_message = render_message_markdown(longmessage)
        if low_data_mode_enabled():
            rendered_message = re.sub(
                r"<img\b[^>]*>",
                lambda match: media_preview_html(match.group(), "Show image"),
                rendered_message,
            )
        body += f'<div class="msg-long markdown-body"{font_style}>{rendered_message}</div>'
    broadcast_id = str(record.get("id") or "")
    audio_html = ""
    if audio_preview is not None:
        audio_html = audio_preview
    elif _has_audio(record) and broadcast_id:
        audio_html = (
            f'<div class="msg-audio" data-bid="{h(broadcast_id)}">'
            + message_audio_button('onclick="toggleDashAudio(this)"')
            + '</div>'
        )
    state = record.get("recipient_state", {})
    actions = actions_html(record, state, received) if record.get("recipient_controls") else ""
    seen_attr = ""
    if record.get("recipient_controls") and not state.get("seen_at"):
        seen_kind = "audio" if is_audio_only(record) else "visual"
        if record_is_immediate(record) or seen_kind == "audio":
            seen_attr = f' data-engage-seen="{seen_kind}"'
    issued = str(record.get("issued") or "").strip()
    expires = str(record.get("expires") or "").strip()
    sender = str(record.get("sender") or "").strip() or "Unknown"
    meta_parts = []
    if issued:
        meta_parts.append(f'Issued <span class="msg-ts" data-ts="{h(issued)}">{h(issued)}</span>')
    if expires:
        meta_parts.append(f'Expires <span class="msg-ts" data-ts="{h(expires)}">{h(expires)}</span>')
    if str(record.get("runtime_kind") or "").strip().lower() != "linein":
        meta_parts.append(f"Sent by {h(sender)}")
    meta = ' <span class="msg-dot">&middot;</span> '.join(meta_parts)
    style = f' style="background:{h(color)};color:{h(text_color)};"' if color else ""
    default_cls = " msg-card-default" if not color else ""
    image_html = ""
    if record.get("image") and broadcast_id:
        image_url = image_url or "/dashboard/broadcast-image?bid=" + quote(broadcast_id, safe="")
        image_html = f'<img class="msg-image" src="{h(image_url)}" alt="Message image" loading="lazy" onerror="this.hidden=true">'
        if expand_image:
            image_html = (
                f'<a class="msg-image-link" href="{h(image_url)}" target="_blank" rel="noopener" '
                f'aria-label="Expand message image">{image_html}</a>'
            )
        image_html = media_preview_html(image_html, "Show image")
    return (
        f'<div class="msg-card{default_cls}" data-bid="{h(broadcast_id)}"{style}{seen_attr}>'
        f'{icon_html}{body}{image_html}<div class="msg-footer"><div class="ops-engage-actions">{audio_html}{actions}</div><div class="msg-meta">{meta}</div></div></div>'
    )


def _cards_html(records, *, preview=False, image_url=None, audio_preview=None, received=False):
    if not records:
        return ""
    fonts = system_fonts()
    used = {normalize_message_font(record.get("font")) for record in records}
    faces = []
    for name in sorted(font for font in used if font in fonts):
        faces.append(font_face_css(name, fonts[name], preview=preview))
    style = f'<style>{"".join(faces)}</style>' if faces else ""
    return style + "\n".join(
        _message_card(record, image_url=image_url, audio_preview=audio_preview, expand_image=not preview, received=received)
        for record in records
    )


def _records_digest(records):
    normalized = []
    for record in records or []:
        normalized.append(
            {
                "id": str(record.get("id") or ""),
                "issued": str(record.get("issued") or ""),
                "expires": str(record.get("expires") or ""),
                "delivery": str(record.get("delivery") or ""),
                "recipient_state": {key: str(value or "") for key, value in record.get("recipient_state", {}).items()},
                "response_form": record.get("response_form") or "",
                "name": str(record.get("name") or ""),
                "shortmessage": str(record.get("shortmessage") or ""),
                "longmessage": str(record.get("longmessage") or ""),
                "priority": str(record.get("priority") or ""),
                "sender": str(record.get("sender") or ""),
                "color": str(record.get("color") or ""),
                "font": str(record.get("font") or ""),
                "icon": str(record.get("icon") or ""),
                "image": str(record.get("image") or ""),
                "audio": str(record.get("audio") or ""),
                "runtime_recording": str(record.get("runtime_recording") or ""),
                "runtime_kind": str(record.get("runtime_kind") or ""),
                "type": str(record.get("type") or ""),
            }
        )
    payload = json.dumps(normalized, sort_keys=True, separators=(",", ":"))
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


DASHBOARD_STYLE = (
    ".msg-card{position:relative;border-radius:10px;padding:18px 88px 16px 18px;margin:0 0 16px;"
    "box-shadow:0 1px 4px rgba(0,0,0,0.18);}"
    ".msg-card-default{background:#FFFFFF;color:#1A1A1A;}"
    "@media (prefers-color-scheme: dark){.msg-card-default{background:#3A3A3A;color:#F5F5F5;}}"
    ".msg-image{max-width:100%;height:auto;margin:12px 0 0;display:block;}"
    ".msg-image[hidden]{display:none;}"
    "#dash-messages .msg-image-link{display:inline-block;max-width:100%;cursor:zoom-in;}"
    "#dash-messages .msg-image-link:has(img[hidden]){display:none;}"
    "#dash-messages .msg-image,#dash-messages .msg-long img{max-width:min(100%,320px);max-height:240px;width:auto;height:auto;object-fit:contain;}"
    "#dash-messages .msg-long img{cursor:zoom-in;}"
    ".msg-image-dialog{max-width:calc(100vw - 32px);max-height:calc(100vh - 32px);"
    "box-sizing:border-box;border:0;border-radius:12px;padding:12px;background:Canvas;color:CanvasText;}"
    ".msg-image-dialog::backdrop{background:rgba(0,0,0,.75);}"
    ".msg-image-dialog form{text-align:right;margin-bottom:8px;}"
    ".msg-image-dialog img{display:block;width:auto;height:auto;max-width:calc(100vw - 56px);max-height:calc(100vh - 110px);object-fit:contain;}"
    ".msg-icon{position:absolute;top:16px;right:16px;width:48px;height:48px;object-fit:contain;}"
    ".msg-name{font-family:var(--ops-ui-font, 'Roboto',Arial,sans-serif);font-size:0.95em;opacity:0.9;margin-bottom:8px;"
    "white-space:pre-line;overflow-wrap:anywhere;word-break:break-word;}"
    ".msg-short{font-family:var(--ops-ui-font, 'Roboto',Arial,sans-serif);font-size:1.55em;line-height:1.3;font-weight:500;"
    "white-space:pre-line;overflow-wrap:anywhere;word-break:break-word;}"
    ".msg-long{font-family:var(--ops-ui-font, 'Roboto',Arial,sans-serif);font-size:1em;font-weight:400;line-height:1.45;margin-top:6px;opacity:0.95;"
    "overflow-wrap:anywhere;}"
    ".msg-long strong{font-weight:700;}"
    ".msg-footer{display:flex;align-items:flex-end;justify-content:space-between;gap:10px;margin-top:12px;}"
    ".msg-audio{position:static;display:flex;align-items:center;justify-content:center;min-width:40px;flex:0 0 auto;order:2;margin-left:auto;}"
    ".msg-audio-btn{width:40px;height:40px;border:none;border-radius:999px;background:transparent;color:inherit;"
    "display:inline-flex;align-items:center;justify-content:center;cursor:pointer;padding:0;transition:background 120ms ease;}"
    ".msg-audio-btn:hover{background:rgba(127,127,127,0.35);}"
    ".msg-audio-btn svg{width:28px;height:28px;fill:currentColor;}"
    ".msg-meta{position:static;font-size:0.82em;opacity:0.85;text-align:left;padding-right:0;flex:1 1 auto;min-width:0;order:1;}"
    ".msg-dot{margin:0 4px;}"
    ".no-messages{color:#666;font-size:1.05em;margin-top:8px;}"
)

DASHBOARD_SCRIPT = r"""
document.getElementById("dash-messages").addEventListener("click", function(event) {
  const attachment = event.target.closest(".msg-image-link");
  const image = attachment ? attachment.querySelector("img") : event.target.closest(".msg-long img");
  if (!image || event.defaultPrevented || event.button !== 0 ||
      event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  const link = image.closest("a");
  if (link && !link.classList.contains("msg-image-link")) return;

  const dialog = document.createElement("dialog");
  if (typeof dialog.showModal !== "function") return;
  event.preventDefault();
  dialog.className = "msg-image-dialog";
  dialog.setAttribute("aria-label", "Expanded broadcast image");
  dialog.innerHTML = '<form method="dialog"><button type="submit" autofocus>Close</button></form>';
  const fullImage = document.createElement("img");
  fullImage.src = image.currentSrc || image.src;
  fullImage.alt = image.alt;
  dialog.append(fullImage);
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) dialog.close();
  });
  dialog.addEventListener("close", () => dialog.remove(), {once: true});
  document.body.append(dialog);
  dialog.showModal();
});

function formatDashTimestamps(root) {
  (root || document).querySelectorAll('.msg-ts[data-ts]').forEach(function(el) {
    var raw = el.getAttribute('data-ts');
    if (!raw) return;
    var iso = raw.replace(' ', 'T');
    var date = new Date(iso);
    if (isNaN(date.getTime())) return;
    el.textContent = OpsRegionalTime.dateTime(date, {seconds: false});
  });
}
var dashHash = window.__DASH_HASH__;
var dashAudio = null;
var dashAudioButton = null;
var dashLiveBid = '';
var dashLivePaused = false;
var dashLiveAudio = window.OpsBroadcastAudio ? new window.OpsBroadcastAudio() : null;
var dashWs = null;
var dashWsToken = '';
var dashWsPingTimer = null;
var dashBroadcastMeta = {};
var dashNotificationEnabled = false;
var dashLastPollAt = 0;
var dashPollInFlight = false;
var dashLiveManuallyPaused = {};
var DASH_NOTIFY_SEEN_KEY = 'ops-dashboard-notified-v1';
var dashSeenNotificationBids = {};
try {
  var dashSeenRaw = localStorage.getItem(DASH_NOTIFY_SEEN_KEY);
  if (dashSeenRaw) {
    JSON.parse(dashSeenRaw).forEach(function(item) {
      var bid = String(item || '').trim();
      if (bid) dashSeenNotificationBids[bid] = true;
    });
  }
} catch (_e) {}
function rememberDashNotifiedBid(bid) {
  var token = String(bid || '').trim();
  if (!token || dashSeenNotificationBids[token]) return;
  dashSeenNotificationBids[token] = true;
  try {
    var keys = Object.keys(dashSeenNotificationBids);
    if (keys.length > 400) keys = keys.slice(keys.length - 400);
    localStorage.setItem(DASH_NOTIFY_SEEN_KEY, JSON.stringify(keys));
  } catch (_e) {}
}
function setDashButton(button, playing) {
  if (!button) return;
  button.setAttribute('data-state', playing ? 'playing' : 'stopped');
  var play = button.querySelector('.msg-audio-play');
  var stop = button.querySelector('.msg-audio-stop');
  if (play) play.style.display = playing ? 'none' : '';
  if (stop) stop.style.display = playing ? '' : 'none';
}
function stopDashRecordingAudio() {
  if (dashAudio) {
    try { dashAudio.pause(); } catch (_e) {}
    dashAudio = null;
  }
  if (dashAudioButton) setDashButton(dashAudioButton, false);
  dashAudioButton = null;
}
function stopDashLiveAudio() {
  if (dashLiveBid) dashLiveManuallyPaused[dashLiveBid] = true;
  dashLivePaused = true;
  if (dashLiveAudio) dashLiveAudio.stop();
  updateAllDashButtons();
}
function tryUnlockAudio() {
  if (dashLiveAudio) dashLiveAudio.unlock();
}
function installAudioUnlockHooks() {
  ['click', 'keydown', 'touchstart', 'pointerdown'].forEach(function(name) {
    window.addEventListener(name, function() { tryUnlockAudio(name); }, {passive: true});
  });
  document.addEventListener('visibilitychange', function() {
    if (document.visibilityState === 'visible') tryUnlockAudio('visible');
  });
}
function isDesktopBridge() {
  return !!(window.__OPS_DESKTOP_CLIENT__ || window.pywebview);
}
function desktopApi() {
  if (!window.pywebview || !window.pywebview.api) return null;
  return window.pywebview.api;
}
function isLiveAudioMode(mode) {
  var token = String(mode || '').trim().toLowerCase();
  return token === 'live' || token === 'websocket' || token === 'mulaw' || token === 'ulaw' || token === 'rtp';
}
function updateAllDashButtons() {
  if (isDesktopBridge()) return;
  document.querySelectorAll('.msg-audio').forEach(function(wrapper) {
    var bid = wrapper.getAttribute('data-bid');
    var button = wrapper.querySelector('.msg-audio-btn');
    var playing = (!!bid && bid === dashLiveBid && !dashLivePaused) || (button && button === dashAudioButton && button.getAttribute('data-state') === 'playing');
    setDashButton(button, playing);
  });
}
window.__opsUpdateAudioState = function(bid, playing) {
  document.querySelectorAll('.msg-audio-btn').forEach(function(btn) {
    var wrapper = btn.closest('.msg-audio');
    var btnBid = wrapper ? wrapper.getAttribute('data-bid') : '';
    setDashButton(btn, !!(playing && btnBid && btnBid === bid));
  });
};
function playDashboardRecording(button, bid) {
  if (!bid) return;
  if (dashAudio) stopDashRecordingAudio();
  dashAudio = new Audio('/dashboard/broadcast-audio?bid=' + encodeURIComponent(bid));
  dashAudioButton = button;
  dashAudio.addEventListener('ended', function() { window.opsBroadcastEngagement?.audioFinished(bid); setDashButton(button, false); dashAudio = null; dashAudioButton = null; });
  dashAudio.addEventListener('error', function() { setDashButton(button, false); dashAudio = null; dashAudioButton = null; });
  dashAudio.play().then(function() {
    setDashButton(button, true);
  }).catch(function() {
    setDashButton(button, false);
  });
}
function toggleBrowserDashAudio(button, bid) {
  if (!bid) return;
  var isLive = !!(dashBroadcastMeta[bid] && dashBroadcastMeta[bid].live);
  if (isLive) {
    stopDashRecordingAudio();
    if (dashLiveBid === bid && !dashLivePaused) {
      stopDashLiveAudio();
      setDashButton(button, false);
      return;
    }
    if (dashLiveBid !== bid && dashLiveAudio) dashLiveAudio.stop();
    dashLiveBid = bid;
    dashLiveManuallyPaused[bid] = false;
    dashLivePaused = false;
    tryUnlockAudio('manual-live');
    setDashButton(button, true);
    return;
  }
  stopDashLiveAudio();
  playDashboardRecording(button, bid);
}
function toggleDashAudio(button) {
  if (!button) return;
  var wrapper = button.closest('.msg-audio');
  var bid = wrapper ? wrapper.getAttribute('data-bid') : '';
  if (!bid) return;
  if (isDesktopBridge()) {
    var api = desktopApi();
    if (!api) return;
    var requestedState = button.getAttribute('data-state') !== 'playing';
    document.querySelectorAll('.msg-audio-btn').forEach(function(item) { setDashButton(item, false); });
    setDashButton(button, requestedState);
    api.dashboard_toggle_audio(bid).then(function(state) {
      var playing = !!(state && state.playing);
      document.querySelectorAll('.msg-audio-btn').forEach(function(item) { setDashButton(item, false); });
      setDashButton(button, playing);
    }).catch(function() {
      setDashButton(button, false);
    });
    return;
  }
  toggleBrowserDashAudio(button, bid);
  updateAllDashButtons();
}
function scheduleDashboardPoll() {
  var now = Date.now();
  if (now - dashLastPollAt < 300) return;
  dashLastPollAt = now;
  pollDashboard();
}
function pollDashboard() {
  if (dashPollInFlight) return;
  dashPollInFlight = true;
  var url = window.__DASH_POLL_PATH__ + '?poll=1&hash=' + encodeURIComponent(String(dashHash || ''));
  fetch(url, {credentials: 'same-origin'})
    .then(function(resp) { return resp.json(); })
    .then(function(data) {
      if (data && data.hash && data.hash !== dashHash) {
        dashHash = data.hash;
        var container = document.getElementById('dash-messages');
        container.innerHTML = data.html;
        formatDashTimestamps(container);
        updateAllDashButtons();
      }
    })
    .catch(function() {})
    .then(function() {
      dashPollInFlight = false;
    });
}
function notificationBody(payload) {
  var shortmessage = String(payload.shortmessage || '').trim();
  var longmessage = String(payload.longmessage || '').trim();
  if (shortmessage && longmessage) return shortmessage + '\n' + longmessage;
  return longmessage || shortmessage;
}
function notifyBroadcast(payload) {
  if (!dashNotificationEnabled || !payload) return;
  var bid = String(payload.broadcast_id || '').trim();
  if (bid) {
    if (dashSeenNotificationBids[bid]) return;
    rememberDashNotifiedBid(bid);
    if (payload.late) return;
  }
  var title = String(payload.shortmessage || payload.name || 'Broadcast').trim() || 'Broadcast';
  var body = notificationBody(payload);
  if (!body) return;
  var options = { body: body };
  if (bid) options.icon = '/dashboard/broadcast-icon?bid=' + encodeURIComponent(bid);
  try {
    new Notification(title, options);
  } catch (_e) {}
}
function parseWsBinary(packet) {
  if (!packet || packet.length < 33) return null;
  var packetType = String.fromCharCode(packet[0] || 0);
  var bidBytes = packet.slice(1, 33);
  var bid = '';
  for (var i = 0; i < bidBytes.length; i += 1) {
    if (bidBytes[i] === 32) continue;
    bid += String.fromCharCode(bidBytes[i]);
  }
  return { type: packetType, bid: bid.trim(), payload: packet.slice(33) };
}
function startDashLive(bid, codec) {
  var meta = dashBroadcastMeta[bid] || (dashBroadcastMeta[bid] = {});
  meta.live = true;
  meta.codec = codec;
  if (dashLiveManuallyPaused[bid]) return;
  if (dashLiveBid && dashLiveBid !== bid && dashLiveAudio) dashLiveAudio.stop();
  dashLiveBid = bid;
  dashLivePaused = false;
  tryUnlockAudio();
  updateAllDashButtons();
}
function finishDashLive(bid) {
  if (dashBroadcastMeta[bid]?.live) window.opsBroadcastEngagement?.audioFinished(bid);
  if (dashBroadcastMeta[bid]) dashBroadcastMeta[bid].live = false;
  delete dashLiveManuallyPaused[bid];
  if (dashLiveBid === bid) {
    dashLiveBid = '';
    dashLivePaused = true;
  }
  updateAllDashButtons();
}
function onBroadcastMeta(payload) {
  var bid = String(payload.broadcast_id || '').trim();
  if (!bid) return;
  notifyBroadcast(payload);
  scheduleDashboardPoll();
  if (!payload.late && payload.has_audio && isLiveAudioMode(payload.audio_mode)) {
    startDashLive(bid, payload.audio_codec);
  }
}
function onRtpStreamControl(message) {
  var bid = String(message.broadcast_id || '').trim();
  if (!bid) return;
  if (message.command === 'start') startDashLive(bid, message.audio_codec);
  if (message.command === 'end') finishDashLive(bid);
}
function onBroadcastFrame(decoded) {
  if (!decoded || !decoded.bid) return;
  if (decoded.type === 'A' && dashLiveBid === decoded.bid && !dashLivePaused && dashLiveAudio) {
    dashLiveAudio.push(decoded.payload, dashBroadcastMeta[decoded.bid].codec);
  }
  if (decoded.type === 'E') {
    finishDashLive(decoded.bid);
    scheduleDashboardPoll();
  }
}
function connectDashboardWebSocket() {
  if (dashWs) {
    try { dashWs.close(); } catch (_e) {}
    dashWs = null;
  }
  if (dashWsPingTimer) {
    clearInterval(dashWsPingTimer);
    dashWsPingTimer = null;
  }
  fetch('/dashboard/ws-session', {credentials: 'same-origin'})
    .then(function(resp) { return resp.ok ? resp.json() : null; })
    .then(function(info) {
      if (!info || !info.token || !info.websocket_path) return;
      dashWsToken = String(info.token);
      var proto = window.location.protocol === 'https:' ? 'wss://' : 'ws://';
      var url = proto + window.location.host + info.websocket_path + '?token=' + encodeURIComponent(dashWsToken) + '&source=web&audio_codec=pcm_s16le_48k_stereo';
      dashWs = new WebSocket(url);
      dashWs.binaryType = 'arraybuffer';
      dashWs.onopen = function() {
        if (dashWsPingTimer) clearInterval(dashWsPingTimer);
        dashWsPingTimer = setInterval(function() {
          try {
            if (dashWs && dashWs.readyState === WebSocket.OPEN) {
              dashWs.send(JSON.stringify({type: 'ping'}));
            }
          } catch (_e) {}
        }, 20000);
      };
      dashWs.onmessage = function(event) {
        if (typeof event.data === 'string') {
          try {
            var message = JSON.parse(event.data);
            if (message && message.type === 'broadcast') onBroadcastMeta(message);
            if (message && message.type === 'rtp_stream') onRtpStreamControl(message);
          } catch (_e) {}
          return;
        }
        var view = new Uint8Array(event.data || new ArrayBuffer(0));
        onBroadcastFrame(parseWsBinary(view));
      };
      dashWs.onclose = function() {
        if (dashWsPingTimer) {
          clearInterval(dashWsPingTimer);
          dashWsPingTimer = null;
        }
        dashWs = null;
        Object.keys(dashBroadcastMeta).forEach(function(bid) { dashBroadcastMeta[bid].live = false; });
        dashLiveBid = '';
        dashLivePaused = true;
        updateAllDashButtons();
        setTimeout(connectDashboardWebSocket, 1500);
      };
      dashWs.onerror = function() {};
    })
    .catch(function() {
      setTimeout(connectDashboardWebSocket, 2500);
    });
}
function setupNotifications() {
  if (!('Notification' in window)) return;
  if (Notification.permission === 'granted') {
    dashNotificationEnabled = true;
    return;
  }
  if (Notification.permission !== 'default') return;
  Notification.requestPermission().then(function(result) {
    dashNotificationEnabled = (result === 'granted');
  }).catch(function() {});
}
formatDashTimestamps(document);
updateAllDashButtons();
if (isDesktopBridge() || window.__OPS_GUEST_BROADCAST_POLL__) {
  scheduleDashboardPoll();
  setInterval(scheduleDashboardPoll, 2000);
} else {
  setupNotifications();
  installAudioUnlockHooks();
  tryUnlockAudio('load');
  connectDashboardWebSocket();
}
"""


def handle_request():
    user = current_user()
    guest = not (isinstance(user, dict) and user)
    if not guest:
        guarded = require_user()
        if not isinstance(guarded, dict):
            return guarded
        ctx = legacy_user_context(guarded)
        user_id = guarded.get("id")
    else:
        if not guest_receiver_enabled():
            return redirect("/login")
        ctx = legacy_guest_context()
        user_id = GUEST_MEMBER_TOKEN
    cards, digest = broadcast_cards(user_id, limit=LATEST_BROADCAST_COUNT)
    if request.args.get("poll") == "1":
        return broadcast_cards_response(cards, digest)
    try:
        edit_button, widgets = widgets_html(user)
    except Exception as exc:
        if not is_disk_full_error(exc):
            raise
        edit_button, widgets = "", STORAGE_FULL_WARNING
    if guest:
        empty_title = "Welcome"
        empty_message = (
            'Any guest broadcasts will show here. <a href="/login?local=1">Login</a> to receive broadcasts for you '
            f'and access more features of {h(ctx["product_name"])}.'
        )
    else:
        empty_title = f'Hey there, {h(ctx.get("username") or "User")}'
        empty_message = "You're all caught up!"
    content = f"""{edit_button}<div class="ops-dash-heading"><h4>Received broadcasts</h4>
    <a href="/broadcasts/" aria-label="View received broadcasts"><i class="fa-solid fa-arrow-right" aria-hidden="true"></i></a></div>
    <section id="dash-messages" aria-label="Received broadcasts">{cards}</section>{widgets}
    <div class="dash-empty"><h1>{empty_title}</h1><p>{empty_message}</p></div>"""
    return legacy_page(
        "Dashboard", ctx, "dashboard", DASHBOARD_STYLE + WIDGET_STYLE, content,
        broadcast_cards_script(digest, "/dashboard", guest=guest), MARKDOWN_STYLESHEET,
    )


def broadcast_cards(user_id, limit=None, *, empty_html="", received=False):
    try:
        records = _active_records_for(user_id, received=received)[:limit]
    except Exception as exc:
        if not is_disk_full_error(exc):
            raise
        return STORAGE_FULL_WARNING, hashlib.sha256(b"storage-full").hexdigest()
    cards = developer_mode_banner() + _cards_html(records, received=received) if records else empty_html
    return cards, _records_digest(records)


def broadcast_cards_response(cards, digest):
    if str(request.args.get("hash") or "").strip() == digest:
        return jsonify(hash=digest)
    return jsonify(hash=digest, html=cards)


def broadcast_cards_script(digest, poll_path, *, guest=False):
    desktop_mode = (
        str(request.args.get("desktop_client") or "").strip().lower() in {"1", "true", "yes", "on"}
        or bool(session.get("desktop_client"))
    )
    script = ("window.__OPS_DESKTOP_CLIENT__ = true;" if desktop_mode else "")
    if guest:
        script += "window.__OPS_GUEST_BROADCAST_POLL__ = true;"
    script += f'window.__DASH_HASH__ = "{digest}";'
    script += f"window.__DASH_POLL_PATH__ = {json.dumps(poll_path)};" + DASHBOARD_SCRIPT
    if developer_mode_enabled():
        script = f"window.alert({json.dumps(DASHBOARD_WARNING)});" + script
    return script
