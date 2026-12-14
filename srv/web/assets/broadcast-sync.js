(function () {
  if (window.__opsGlobalBroadcastSync) return;
  if (window.pywebview || window.__OPS_DESKTOP_CLIENT__) return;
  var page = "";
  try {
    page = String((document.body && document.body.getAttribute("data-page")) || "").toLowerCase();
  } catch (_e) {}
  if (page === "dashboard" || window.__DASH_POLL_PATH__) return;

  var sync = {
    ws: null,
    pingTimer: null,
    reconnectTimer: null,
    liveBid: "",
    liveCodec: "mulaw",
    audio: new window.OpsBroadcastAudio(),
    notificationEnabled: false,
    seenNotifications: {},
    bootstrapped: false,
  };
  window.__opsGlobalBroadcastSync = sync;

  var SEEN_NOTIFY_KEY = "ops-web-notified-v1";
  try {
    var raw = localStorage.getItem(SEEN_NOTIFY_KEY);
    if (raw) {
      JSON.parse(raw).forEach(function (item) {
        var bid = String(item || "").trim();
        if (bid) sync.seenNotifications[bid] = true;
      });
    }
  } catch (_e) {}

  function rememberNotifiedBid(bid) {
    var token = String(bid || "").trim();
    if (!token || sync.seenNotifications[token]) return;
    sync.seenNotifications[token] = true;
    try {
      var keys = Object.keys(sync.seenNotifications);
      if (keys.length > 400) keys = keys.slice(keys.length - 400);
      localStorage.setItem(SEEN_NOTIFY_KEY, JSON.stringify(keys));
    } catch (_e) {}
  }

  function tryUnlockAudio() {
    sync.audio.unlock();
  }

  function startLive(bid, codec) {
    if (sync.liveBid && sync.liveBid !== bid) sync.audio.stop();
    sync.liveBid = bid;
    sync.liveCodec = codec;
    tryUnlockAudio();
  }

  ["click", "keydown", "touchstart", "pointerdown"].forEach(function (name) {
    window.addEventListener(
      name,
      function () {
        tryUnlockAudio();
      },
      { passive: true }
    );
  });
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible") tryUnlockAudio();
  });

  function notificationBody(payload) {
    var shortmessage = String(payload.shortmessage || "").trim();
    var longmessage = String(payload.longmessage || "").trim();
    if (shortmessage && longmessage) return shortmessage + "\n" + longmessage;
    return longmessage || shortmessage;
  }

  function maybeNotify(payload) {
    if (!sync.notificationEnabled || !payload) return;
    var bid = String(payload.broadcast_id || "").trim();
    if (bid) {
      if (sync.seenNotifications[bid]) return;
      rememberNotifiedBid(bid);
      if (payload.late) return;
    } else if (!sync.bootstrapped) {
      return;
    }
    var title = String(payload.shortmessage || payload.name || "Broadcast").trim() || "Broadcast";
    var body = notificationBody(payload);
    if (!body) return;
    var options = { body: body };
    if (bid) options.icon = "/dashboard/broadcast-icon?bid=" + encodeURIComponent(bid);
    try {
      new Notification(title, options);
    } catch (_e) {}
  }

  function maybeAutoPlayIncoming(payload) {
    if (!payload || !payload.has_audio || payload.late) return;
    var bid = String(payload.broadcast_id || "").trim();
    if (!bid) return;
    var mode = String(payload.audio_mode || "").toLowerCase();
    if (mode === "live" || mode === "websocket" || mode === "mulaw" || mode === "ulaw" || mode === "rtp") {
      startLive(bid, payload.audio_codec);
    }
  }

  function parseWsBinary(packet) {
    if (!packet || packet.length < 33) return null;
    var packetType = String.fromCharCode(packet[0] || 0);
    var bidBytes = packet.slice(1, 33);
    var bid = "";
    for (var i = 0; i < bidBytes.length; i += 1) {
      if (bidBytes[i] === 32) continue;
      bid += String.fromCharCode(bidBytes[i]);
    }
    return { type: packetType, bid: bid.trim(), payload: packet.slice(33) };
  }

  function onBroadcastMeta(payload) {
    maybeNotify(payload);
    maybeAutoPlayIncoming(payload);
  }

  function onRtpStreamControl(message) {
    if (!message) return;
    var bid = String(message.broadcast_id || "").trim();
    if (!bid) return;
    var command = String(message.command || "").trim().toLowerCase();
    if (command === "start") startLive(bid, message.audio_codec);
    if (command === "end" && sync.liveBid === bid) sync.liveBid = "";
  }

  function onBroadcastFrame(decoded) {
    if (!decoded || !decoded.bid || sync.liveBid !== decoded.bid) return;
    if (decoded.type === "A") sync.audio.push(decoded.payload, sync.liveCodec);
    if (decoded.type === "E") sync.liveBid = "";
  }

  function clearReconnectTimer() {
    if (!sync.reconnectTimer) return;
    clearTimeout(sync.reconnectTimer);
    sync.reconnectTimer = null;
  }

  function scheduleReconnect(delay) {
    if (sync.reconnectTimer) return;
    sync.reconnectTimer = setTimeout(function () {
      sync.reconnectTimer = null;
      connect();
    }, delay);
  }

  function connect() {
    clearReconnectTimer();
    if (sync.ws) {
      try {
        sync.ws.close();
      } catch (_e) {}
      sync.ws = null;
    }
    if (sync.pingTimer) {
      clearInterval(sync.pingTimer);
      sync.pingTimer = null;
    }
    fetch("/dashboard/ws-session", { credentials: "same-origin" })
      .then(function (resp) {
        return resp.ok ? resp.json() : null;
      })
      .then(function (info) {
        if (!info || !info.token || !info.websocket_path) {
          scheduleReconnect(2500);
          return;
        }
        var proto = window.location.protocol === "https:" ? "wss://" : "ws://";
        var url = proto + window.location.host + info.websocket_path + "?token=" + encodeURIComponent(String(info.token)) + "&source=web&audio_codec=pcm_s16le_48k_stereo";
        sync.ws = new WebSocket(url);
        sync.ws.binaryType = "arraybuffer";
        sync.ws.onopen = function () {
          sync.bootstrapped = true;
          if (sync.pingTimer) clearInterval(sync.pingTimer);
          sync.pingTimer = setInterval(function () {
            try {
              if (sync.ws && sync.ws.readyState === WebSocket.OPEN) sync.ws.send(JSON.stringify({ type: "ping" }));
            } catch (_e) {}
          }, 20000);
        };
        sync.ws.onmessage = function (event) {
          if (typeof event.data === "string") {
            try {
              var message = JSON.parse(event.data);
              if (message && message.type === "broadcast") onBroadcastMeta(message);
              if (message && message.type === "rtp_stream") onRtpStreamControl(message);
            } catch (_e) {}
            return;
          }
          var view = new Uint8Array(event.data || new ArrayBuffer(0));
          onBroadcastFrame(parseWsBinary(view));
        };
        sync.ws.onclose = function () {
          if (sync.pingTimer) {
            clearInterval(sync.pingTimer);
            sync.pingTimer = null;
          }
          sync.ws = null;
          sync.liveBid = "";
          scheduleReconnect(1500);
        };
        sync.ws.onerror = function () {};
      })
      .catch(function () {
        scheduleReconnect(2500);
      });
  }

  if ("Notification" in window) {
    if (Notification.permission === "granted") {
      sync.notificationEnabled = true;
    } else if (Notification.permission === "default") {
      Notification.requestPermission()
        .then(function (result) {
          sync.notificationEnabled = result === "granted";
        })
        .catch(function () {});
    }
  }

  connect();
})();
