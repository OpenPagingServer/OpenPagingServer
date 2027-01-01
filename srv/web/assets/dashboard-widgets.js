(() => {
  const grid = document.getElementById('dash-widget-grid');
  if (!grid) return;
  const dashboard = grid.closest('#content');
  const toolbar = document.getElementById('dash-toolbar');
  const edit = document.getElementById('dash-edit');
  const editTools = document.getElementById('dash-edit-tools');
  const add = document.getElementById('dash-add');
  const widgetPicker = document.getElementById('dash-widget-picker');
  const frame = document.getElementById('dash-widget-frame');
  const status = document.getElementById('dash-widget-status');
  const catalog = new Map(Array.from(document.querySelectorAll('template[data-widget-type]'),
    template => [template.dataset.widgetType, template]));
  const dateFormats = new Set(Array.from(
    catalog.get('clock').content.querySelectorAll('[name=date_format] option'), input => input.value
  ));
  const key = 'ops-dashboard-widgets-v2:' + grid.dataset.user;
  const cacheKey = 'ops-dashboard-layout-' + grid.dataset.user;
  const layoutURL = '/dashboard/layout';
  const compact = window.matchMedia('(max-width:767px)');
  const columns = 12;
  const widgetCards = new Map();
  const widgetDisposers = new Map();
  const pluginType = /^plugin:(?:dev:)?[a-z][a-z0-9_-]{0,47}:[a-z][a-z0-9_-]{0,47}$/;
  const resizeObserver = new ResizeObserver(() => {
    widgetCards.forEach((config, card) => applySize(card, config));
  });
  const clocks = new Set();
  let clockSample;
  let clockTimer;
  let clockRequest;
  let lastClockAttempt = -Infinity;
  let lastClockSecond;
  let editing = false;
  let writes = Promise.resolve();
  let pendingWrites = 0;
  let refreshing = false;
  let layoutChanged = false;
  let pluginRequests = Promise.resolve();
  let systemStatusStream;
  const previousLayout = loadLegacyWidgets();
  let widgets = loadCachedWidgets() ?? previousLayout ?? defaultWidgets();

  function clamp(value, min, max) {
    return Math.max(min, Math.min(max, value));
  }

  function number(value, fallback) {
    return Number.isFinite(value) ? Math.round(value) : fallback;
  }

  function widgetConfig(type, config = {}) {
    const width = clamp(number(config.width, columns), 1, columns);
    return {
      type,
      ...(type === 'rss' ? {feedUrl: typeof config.feedUrl === 'string' ? config.feedUrl : ''} : {}),
      ...(type === 'clock' ? {clock: clockSettings(config.clock)} : type === 'rss' ? {} : {
        title: config.title === null ? null : (typeof config.title === 'string' ? config.title.trim().slice(0, 80) : ''),
      }),
      width,
      column: clamp(number(config.column, 1), 1, columns - width + 1),
      height: Math.max(0, number(config.height, 0)),
      pinned: Array.isArray(config.pinned) ? config.pinned.flatMap(entry => {
        if (typeof entry === 'string') return [{id: entry, groups: []}];
        if (!entry || typeof entry.id !== 'string') return [];
        const groups = Array.isArray(entry.groups)
          ? [...new Set(entry.groups.filter(group => typeof group === 'string'))].sort() : [];
        const label = typeof entry.label === 'string' ? entry.label.trim().slice(0, 100) : '';
        return [{id: entry.id, groups, label}];
      }) : [],
    };
  }

  function clockSettings(config) {
    const options = config || {};
    return {
      showClock: options.showClock !== false,
      mode: options.mode === 'analog' ? 'analog' : 'digital',
      seconds: options.seconds === true,
      showDate: options.showDate !== false,
      dateFormat: dateFormats.has(options.dateFormat) ? options.dateFormat : 'system',
    };
  }

  function defaultWidgets() {
    const defaults = [widgetConfig('clock', {width: 6})];
    if (catalog.has('system-status')) {
      defaults.push(widgetConfig('system-status', {width: 6, column: 7}));
    }
    return defaults;
  }

  function normalizeLayout(layout) {
    return layout.filter(config => config && typeof config.type === 'string' &&
      (catalog.has(config.type) || pluginType.test(config.type)))
      .map(config => widgetConfig(config.type, config));
  }

  function loadCachedWidgets() {
    try {
      const prefix = cacheKey + '=';
      const cookie = document.cookie.split('; ').find(entry => entry.startsWith(prefix));
      const stored = cookie ? decodeURIComponent(cookie.slice(prefix.length)) : localStorage.getItem(cacheKey);
      const layout = JSON.parse(stored);
      if (Array.isArray(layout)) return normalizeLayout(layout);
    } catch (_error) {}
    return null;
  }

  function cacheLayout(layout) {
    const serialized = JSON.stringify(layout);
    const scoped = '; Path=/dashboard; SameSite=Lax' + (location.protocol === 'https:' ? '; Secure' : '');
    try {
      const encoded = encodeURIComponent(serialized);
      const cookie = cacheKey + '=' + encoded;
      if (cookie.length <= 3800) {
        document.cookie = cookie + '; Max-Age=31536000' + scoped;
      } else {
        document.cookie = cacheKey + '=; Max-Age=0' + scoped;
      }
      localStorage.setItem(cacheKey, serialized);
    } catch (_error) {}
  }

  function loadLegacyWidgets() {
    try {
      const saved = JSON.parse(localStorage.getItem(key));
      if (Array.isArray(saved)) {
        const layout = normalizeLayout(saved);
        const [widget] = layout;
        if (layout.length === 1 && widget.type === 'messages' && widget.title === '' &&
            widget.width === columns && widget.column === 1 && !widget.height && !widget.pinned.length) {
          return defaultWidgets();
        }
        return layout;
      }
      const previous = JSON.parse(localStorage.getItem('ops-dashboard-widgets-v1:' + grid.dataset.user));
      if (previous) {
        const widget = widgetConfig('messages', {
          width: ['left', 'right'].includes(previous.placement) ? 6 : 12,
          column: previous.placement === 'right' ? 7 : 1,
          pinned: previous.pinned,
        });
        return widget.pinned.length || widget.width !== columns ? [widget] : defaultWidgets();
      }
    } catch (_error) {}
    return null;
  }

  function showStatus(message) {
    status.textContent = message;
    status.hidden = !message;
  }

  async function requestLayout(layout, seed = false) {
    const response = await fetch(layoutURL, layout === undefined ? {cache: 'no-store'} : {
      method: 'PUT',
      headers: {'Content-Type': 'application/json', 'X-OPS-CSRF': grid.dataset.layoutCsrf},
      body: JSON.stringify({layout, seed}),
      keepalive: true,
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || 'Dashboard sync failed');
    return data.layout;
  }

  async function refreshLayout() {
    if (refreshing || editing || pendingWrites || layoutChanged) return;
    refreshing = true;
    edit.disabled = true;
    try {
      let layout = await requestLayout();
      if (layout === null && previousLayout !== null) layout = await requestLayout(previousLayout, true);
      layout = Array.isArray(layout) ? normalizeLayout(layout) : defaultWidgets();
      cacheLayout(layout);
      if (JSON.stringify(layout) !== JSON.stringify(widgets)) {
        resizeObserver.disconnect();
        widgetCards.clear();
        widgetDisposers.forEach(dispose => dispose());
        widgetDisposers.clear();
        clocks.clear();
        window.clearInterval(clockTimer);
        clockTimer = null;
        grid.replaceChildren();
        widgets = layout;
        resizeObserver.observe(dashboard);
        resizeObserver.observe(grid);
        widgets.forEach(renderWidget);
      }
      showStatus('');
    } catch (error) {
      showStatus(error.message || 'Could not refresh your dashboard from the server.');
    } finally {
      refreshing = false;
      edit.disabled = false;
    }
  }

  function save() {
    const layout = JSON.parse(JSON.stringify(widgets));
    layoutChanged = true;
    pendingWrites += 1;
    writes = writes.then(async () => {
      try {
        const saved = await requestLayout(layout);
        cacheLayout(saved);
        if (pendingWrites === 1) layoutChanged = false;
        showStatus('');
      } catch (error) {
        showStatus(error.message || 'Dashboard changes could not be saved to the server.');
      } finally {
        pendingWrites -= 1;
      }
    });
  }

  function pixels(value) {
    return parseFloat(value) || 0;
  }

  function gridStep() {
    return (grid.clientWidth + pixels(getComputedStyle(grid).columnGap)) / columns || 1;
  }

  function widgetWidth(card, config) {
    if (compact.matches) return {width: columns, column: 1, minimum: columns};
    const style = getComputedStyle(card);
    const insets = pixels(style.paddingLeft) + pixels(style.paddingRight) +
      pixels(style.borderLeftWidth) + pixels(style.borderRightWidth);
    const calendar = config.clock?.showDate && config.clock.dateFormat === 'calendar';
    const contentWidth = calendar ? 210 : ({clock: 144, 'system-status': 260}[config.type] ?? 175);
    const gap = pixels(getComputedStyle(grid).columnGap);
    const minimum = clamp(Math.ceil((contentWidth + insets + gap) / gridStep()), 1, columns);
    const width = clamp(config.width, minimum, columns);
    return {width, column: clamp(config.column, 1, columns - width + 1), minimum};
  }

  function widgetHeight(card) {
    const style = getComputedStyle(card);
    const chrome = pixels(style.paddingTop) + pixels(style.paddingBottom) +
      pixels(style.borderTopWidth) + pixels(style.borderBottomWidth);
    const header = card.querySelector('.dash-widget-header');
    const headerHeight = header.hidden ? 0 : header.offsetHeight + pixels(getComputedStyle(header).marginBottom);
    const content = card.querySelector('.dash-widget-content');
    const firstTile = content.querySelector('.dash-action-box');
    const contentHeight = firstTile
      ? Math.ceil(firstTile.getBoundingClientRect().bottom - content.getBoundingClientRect().top)
      : content.offsetHeight;
    const dashboardStyle = getComputedStyle(dashboard);
    const viewport = dashboard.clientHeight - pixels(dashboardStyle.paddingTop) - pixels(dashboardStyle.paddingBottom);
    const natural = chrome + headerHeight + contentHeight;
    const maximum = Math.max(chrome + headerHeight, viewport);
    const minimum = Math.min(natural, maximum);
    return {minimum, maximum: card.dataset.compactClock === 'true' ? minimum : maximum};
  }

  function applySize(card, config) {
    const options = config.clock;
    card.dataset.compactClock = String(Boolean(options &&
      (!options.showClock || options.mode === 'digital') &&
      (!options.showDate || options.dateFormat !== 'calendar')));
    const {width, column} = widgetWidth(card, config);
    card.style.setProperty('--widget-width', width);
    card.style.setProperty('--widget-column', column);
    const {minimum, maximum} = widgetHeight(card);
    card.style.setProperty('--widget-min-height', minimum + 'px');
    card.style.setProperty('--widget-max-height', maximum + 'px');
    card.style.setProperty('--widget-height', clamp(config.height, minimum, maximum) + 'px');
    card.dataset.sized = Boolean(config.height);
  }

  function resizeHeight(card, config, height) {
    if (card.dataset.compactClock === 'true') return;
    const {minimum, maximum} = widgetHeight(card);
    config.height = clamp(height, minimum, maximum);
  }

  function reorder(card, index) {
    const cards = Array.from(grid.children);
    const from = cards.indexOf(card);
    if (index < 0 || index >= cards.length || from === index) return;
    const target = cards[index];
    target.insertAdjacentElement(from < index ? 'afterend' : 'beforebegin', card);
    const [config] = widgets.splice(from, 1);
    widgets.splice(index, 0, config);
  }

  function bindLayoutHandle(card, button, config, resizing) {
    let drag;
    button.addEventListener('pointerdown', event => {
      if (!editing || event.button !== 0 || drag) return;
      const {width, column} = widgetWidth(card, config);
      drag = {
        id: event.pointerId, x: event.clientX, y: event.clientY, column, width, height: card.offsetHeight,
        savedWidth: config.width, savedColumn: config.column, savedHeight: config.height,
      };
      button.setPointerCapture(event.pointerId);
    });
    button.addEventListener('pointermove', event => {
      if (!drag || drag.id !== event.pointerId) return;
      const dx = event.clientX - drag.x;
      const dy = event.clientY - drag.y;
      const step = Math.round(dx / gridStep());
      if (resizing) {
        if (!compact.matches && (step || config.width !== drag.savedWidth)) {
          const {minimum} = widgetWidth(card, config);
          config.column = drag.column;
          config.width = clamp(drag.width + step, minimum, columns - drag.column + 1);
        }
        if (dy || config.height !== drag.savedHeight) {
          applySize(card, config);
          resizeHeight(card, config, drag.height + dy);
        }
      } else if (!compact.matches && (step || config.column !== drag.savedColumn)) {
        config.column = clamp(drag.column + step, 1, columns - drag.width + 1);
      }
      applySize(card, config);
    });
    function finishDrag(event) {
      if (!drag || drag.id !== event.pointerId) return;
      if (event.type !== 'pointerup') {
        config.width = drag.savedWidth;
        config.column = drag.savedColumn;
        config.height = drag.savedHeight;
        applySize(card, config);
      } else {
        if (!resizing) {
          const target = document.elementsFromPoint(event.clientX, event.clientY)
            .map(element => element.closest('.dash-widget'))
            .find(widget => widget && widget !== card && widget.parentElement === grid);
          if (target) reorder(card, Array.from(grid.children).indexOf(target));
        }
        save();
      }
      drag = null;
    }
    button.addEventListener('pointerup', finishDrag);
    button.addEventListener('pointercancel', finishDrag);
    button.addEventListener('lostpointercapture', finishDrag);
    button.addEventListener('keydown', event => {
      const horizontal = {ArrowLeft: -1, ArrowRight: 1}[event.key];
      const vertical = {ArrowUp: -1, ArrowDown: 1}[event.key];
      if (!editing || (!horizontal && !vertical)) return;
      event.preventDefault();
      const {width, column, minimum} = widgetWidth(card, config);
      if (resizing) {
        if (horizontal && !compact.matches) {
          config.column = column;
          config.width = clamp(width + horizontal, minimum, columns - column + 1);
        }
        if (vertical) resizeHeight(card, config, card.offsetHeight + vertical * 32);
      } else {
        if (horizontal && !compact.matches) config.column = clamp(column + horizontal, 1, columns - width + 1);
        if (vertical) {
          reorder(card, Array.from(grid.children).indexOf(card) + vertical);
          button.focus();
        }
      }
      applySize(card, config);
      save();
    });
  }

  function hiddenInput(name, value) {
    const input = document.createElement('input');
    input.type = 'hidden';
    input.name = name;
    input.value = value;
    return input;
  }

  function tileControl(tile, launch, editShortcut) {
    const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
    let launching = false;
    tile.addEventListener('click', event => {
      if (editing) {
        event.preventDefault();
        editShortcut();
        return;
      }
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || reducedMotion.matches) return;
      event.preventDefault();
      if (launching) return;
      launching = true;
      const bounds = tile.getBoundingClientRect();
      const x = event.detail ? event.clientX - bounds.left : bounds.width / 2;
      const y = event.detail ? event.clientY - bounds.top : bounds.height / 2;
      const radius = Math.hypot(Math.max(x, bounds.width - x), Math.max(y, bounds.height - y));
      const ripple = document.createElement('span');
      ripple.className = 'dash-tile-ripple';
      ripple.style.left = x + 'px';
      ripple.style.top = y + 'px';
      ripple.style.width = ripple.style.height = 2 * radius + 'px';
      ripple.addEventListener('animationend', () => ripple.remove(), {once: true});
      tile.append(ripple);
      window.setTimeout(() => {
        launching = false;
        if (tile.isConnected && !editing) launch();
      }, 200);
    });
  }

  function bindMessages(card, config) {
    const dialog = card.querySelector('[data-editor]');
    if (!dialog) return;
    const form = dialog.querySelector('form');
    const addShortcut = card.querySelector('[data-show-editor]');
    const list = card.querySelector('.dash-pins');
    const labelInput = form.elements.namedItem('label');
    const messagePicker = form.elements.namedItem('message');
    const mode = form.elements.namedItem('recipient_mode');
    const groupInputs = Array.from(form.querySelectorAll('input[name=groups]'));
    const groupNames = new Map(groupInputs.map(input => [input.value, input.parentElement.textContent.trim()]));
    const messages = new Map(Array.from(messagePicker.options).filter(option => option.value)
      .map(option => [option.value, option.dataset]));
    const count = form.querySelector('[data-group-count]');
    const dropdown = form.querySelector('details');
    const groupField = form.querySelector('[data-recipient-groups]');
    const actionType = form.querySelector('[data-action-type]');
    const actionFields = form.querySelector('[data-action-fields]');
    const submit = form.querySelector('[data-pin]');
    const formatGroups = new Intl.ListFormat('en', {style: 'long', type: 'conjunction'});
    const selectedGroups = () => mode.value === 'selected'
      ? groupInputs.filter(input => input.checked).map(input => input.value).sort()
      : [];
    let entry;
    let opener;
    let customLabel;

    function defaultLabel(message, groups) {
      if (!message) return '';
      const names = groups.map(group => groupNames.get(group) || 'Unavailable group');
      return 'Send ' + message.name + (names.length ? ' to ' + formatGroups.format(names) : '');
    }

    function updateFields() {
      const groups = selectedGroups();
      groupField.hidden = mode.value !== 'selected';
      if (count) count.textContent = groups.length ? '(' + groups.length + ' selected)' : '';
      if (!customLabel) labelInput.value = defaultLabel(messages.get(messagePicker.value), groups);
      submit.disabled = !messagePicker.value || (mode.value === 'selected' && !groups.length);
    }

    function showMessageFields(show) {
      actionType.hidden = show;
      actionFields.hidden = !show;
      messagePicker.disabled = !show;
      submit.hidden = !show;
    }

    function openEditor(shortcut, trigger) {
      if (!editing || dialog.open) return;
      entry = shortcut;
      opener = trigger;
      dialog.querySelector('[data-editor-title]').textContent = entry ? 'Edit action' : 'Add action';
      form.reset();
      messagePicker.value = entry?.id || '';
      mode.value = entry?.groups.length ? 'selected' : 'ask';
      groupInputs.forEach(input => { input.checked = entry?.groups.includes(input.value) ?? false; });
      labelInput.value = entry?.label || '';
      customLabel = Boolean(entry?.label);
      if (dropdown) dropdown.open = false;
      showMessageFields(Boolean(entry));
      updateFields();
      dialog.showModal();
    }

    function actionButton(icon, description, attribute, action) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'dash-icon-button';
      button.setAttribute(attribute, '');
      button.setAttribute('aria-label', description);
      button.title = description;
      button.hidden = !editing;
      const symbol = document.createElement('i');
      symbol.className = 'fa-solid ' + icon;
      symbol.setAttribute('aria-hidden', 'true');
      button.append(symbol);
      button.addEventListener('click', action);
      return button;
    }

    function renderPins() {
      list.replaceChildren();
      for (const shortcut of config.pinned) {
        const message = messages.get(shortcut.id);
        if (!message) continue;
        const row = document.createElement('li');
        row.className = 'dash-action-box';
        const label = shortcut.label || defaultLabel(message, shortcut.groups);
        const tile = document.createElement(shortcut.groups.length ? 'button' : 'a');
        tile.className = 'dash-tile';
        if (message.color) {
          row.style.setProperty('--tile-color', message.color);
          row.style.setProperty('--tile-text', message.textColor);
        }
        const icon = document.createElement(message.icon ? 'img' : 'i');
        if (message.icon) {
          icon.src = message.icon;
          icon.alt = '';
        } else {
          icon.className = 'fa-solid fa-paper-plane';
          icon.setAttribute('aria-hidden', 'true');
        }
        const text = document.createElement('span');
        text.className = 'dash-tile-label';
        text.textContent = label;
        tile.title = label;
        tile.append(icon, text);
        const changeShortcut = () => openEditor(shortcut, tile);
        if (shortcut.groups.length) {
          const review = document.createElement('form');
          review.action = '/messages/send?returnto=%2Fdashboard';
          review.method = 'POST';
          review.append(hiddenInput('msgid', shortcut.id));
          shortcut.groups.forEach(group => review.append(hiddenInput('groups[]', group)));
          tile.type = 'submit';
          tileControl(tile, () => review.requestSubmit(tile), changeShortcut);
          review.append(tile);
          row.append(review);
        } else {
          tile.href = message.sendUrl;
          tileControl(tile, () => window.location.assign(tile.href), changeShortcut);
          row.append(tile);
        }
        const tools = document.createElement('div');
        tools.className = 'dash-action-tools';
        tools.hidden = !editing;
        tools.append(
          actionButton('fa-pencil', 'Edit action for ' + label, 'data-edit-pin', event => {
            openEditor(shortcut, event.currentTarget);
          }),
          actionButton('fa-trash', 'Delete action for ' + label, 'data-unpin', () => {
            if (!editing) return;
            config.pinned = config.pinned.filter(pin => pin !== shortcut);
            renderPins();
            save();
            addShortcut.focus();
          }),
        );
        row.append(tools);
        list.append(row);
      }
    }

    addShortcut.addEventListener('click', () => openEditor(null, addShortcut));
    actionType.addEventListener('click', () => {
      showMessageFields(true);
      updateFields();
      messagePicker.focus();
    });
    labelInput.addEventListener('input', () => {
      customLabel = Boolean(labelInput.value.trim());
    });
    dialog.querySelector('[data-cancel-pin]').addEventListener('click', () => dialog.close());
    dialog.addEventListener('close', () => (opener?.isConnected ? opener : addShortcut).focus());
    form.addEventListener('change', updateFields);
    form.addEventListener('submit', event => {
      event.preventDefault();
      const message = messages.get(messagePicker.value);
      if (!editing || !message || actionFields.hidden || submit.disabled) return;
      const groups = selectedGroups();
      const label = labelInput.value.trim();
      const shortcut = {
        id: messagePicker.value,
        groups,
        label: label === defaultLabel(message, groups) ? '' : label,
      };
      if (entry) Object.assign(entry, shortcut);
      else config.pinned.push(shortcut);
      renderPins();
      save();
      dialog.close();
    });
    card.addEventListener('dashboard-edit-change', () => { addShortcut.hidden = !editing; });
    renderPins();
  }

  function bindWidgetTitle(card, config, defaultTitle) {
    const heading = card.querySelector('h2');
    const rename = card.querySelector('[data-rename-widget]');
    const dialog = card.querySelector('[data-title-dialog]');
    const form = dialog.querySelector('form');
    const input = form.elements.namedItem('title');
    const header = heading.closest('header');
    function updateTitle() {
      heading.textContent = config.title === null ? '' : (config.title || defaultTitle);
      heading.hidden = config.title === null;
      header.hidden = heading.hidden && !editing;
    }
    updateTitle();
    card.addEventListener('dashboard-edit-change', updateTitle);
    rename.addEventListener('click', () => {
      if (!editing) return;
      input.value = heading.textContent;
      dialog.showModal();
      input.select();
    });
    dialog.querySelector('[data-cancel-title]').addEventListener('click', () => dialog.close());
    form.addEventListener('submit', event => {
      event.preventDefault();
      config.title = input.value.trim() || null;
      updateTitle();
      save();
      dialog.close();
    });
  }

  function clockDate(milliseconds, offset) {
    return new Date(milliseconds + offset * 1000);
  }

  function clockDateKey(date) {
    return date.toISOString().slice(0, 10);
  }

  function refreshClocks() {
    if (clockRequest || !clocks.size) return;
    const started = performance.now();
    lastClockAttempt = started;
    clockRequest = fetch('/dashboard/server-time', {cache: 'no-store'})
      .then(response => {
        if (!response.ok) throw new Error('Server time unavailable');
        return response.json();
      })
      .then(data => {
        const received = performance.now();
        if (!Number.isFinite(data.timestamp) || !Number.isFinite(data.offset)) {
          throw new Error('Invalid server time');
        }
        clockSample = {
          serverTime: data.timestamp + (received - started) / 2,
          offset: data.offset,
          received,
          dateKey: clockDateKey(clockDate(data.timestamp, data.offset)),
        };
        tickClocks(true);
      })
      .catch(() => {
        if (!clockSample) clocks.forEach(draw => draw(null, 'Server time unavailable'));
      })
      .finally(() => { clockRequest = null; });
  }

  function tickClocks(force = false) {
    const now = performance.now();
    if (!clockSample) {
      if (now - lastClockAttempt > 30000) refreshClocks();
      return;
    }
    const stamp = clockSample.serverTime + now - clockSample.received;
    const localDate = clockDate(stamp, clockSample.offset);
    if (now - lastClockAttempt > (clockDateKey(localDate) === clockSample.dateKey ? 30000 : 5000)) {
      refreshClocks();
    }
    const second = Math.floor(stamp / 1000);
    if (!force && second === lastClockSecond) return;
    lastClockSecond = second;
    clocks.forEach(draw => draw(localDate));
  }

  function formatClockDate(date, format) {
    if (format === 'system') {
      return OpsRegionalTime.date(date, {timeZone: 'UTC'});
    }
    if (['short', 'long', 'weekday'].includes(format)) {
      return date.toLocaleDateString(undefined, {
        timeZone: 'UTC', month: format === 'short' ? 'short' : 'long', day: 'numeric',
        year: 'numeric', ...(format === 'weekday' && {weekday: 'long'}),
      });
    }
    const year = String(date.getUTCFullYear()).padStart(4, '0');
    const month = String(date.getUTCMonth() + 1).padStart(2, '0');
    const day = String(date.getUTCDate()).padStart(2, '0');
    const values = {YYYY: year, YY: year.slice(-2), MM: month, DD: day};
    return format.replace(/YYYY|YY|MM|DD/g, token => values[token]);
  }

  function renderMonth(calendar, date) {
    const first = new Date(date);
    first.setUTCDate(1);
    const last = new Date(first);
    last.setUTCMonth(first.getUTCMonth() + 1, 0);

    const locale = new Intl.Locale(Intl.DateTimeFormat().resolvedOptions().locale);
    const weekStart = (locale.getWeekInfo?.() || locale.weekInfo)?.firstDay % 7 || 0;
    const leading = (first.getUTCDay() - weekStart + 7) % 7;
    const dateFormat = new Intl.DateTimeFormat(locale, {
      timeZone: 'UTC', calendar: 'gregory', month: 'long', year: 'numeric',
    });
    const weekdayFormat = new Intl.DateTimeFormat(locale, {timeZone: 'UTC', weekday: 'short'});
    const dayFormat = new Intl.NumberFormat(locale, {useGrouping: false});
    calendar.caption.textContent = dateFormat.format(date);
    const headings = calendar.tHead.rows[0];
    headings.replaceChildren();
    for (let index = 0; index < 7; index += 1) {
      const heading = document.createElement('th');
      heading.scope = 'col';
      heading.textContent = weekdayFormat.format(new Date(Date.UTC(2020, 2, 1 + (weekStart + index) % 7)));
      headings.append(heading);
    }

    const body = calendar.tBodies[0];
    body.replaceChildren();
    const weeks = Math.ceil((leading + last.getUTCDate()) / 7);
    for (let week = 0; week < weeks; week += 1) {
      const row = body.insertRow();
      for (let column = 0; column < 7; column += 1) {
        const cell = row.insertCell();
        const day = week * 7 + column - leading + 1;
        if (day < 1 || day > last.getUTCDate()) continue;
        const value = document.createElement('time');
        const current = new Date(first);
        current.setUTCDate(day);
        value.dateTime = clockDateKey(current);
        value.textContent = dayFormat.format(day);
        if (day === date.getUTCDate()) value.setAttribute('aria-current', 'date');
        cell.append(value);
      }
    }
  }

  function bindFeed(card, config) {
    const form = card.querySelector('[data-feed-form]');
    const input = form.querySelector('input');
    const refresh = card.querySelector('[data-feed-refresh]');
    const heading = card.querySelector('.dash-widget-title h2');
    heading.textContent = catalog.get('rss').dataset.widgetTitle;
    heading.after(refresh);
    const message = card.querySelector('[data-feed-status]');
    const headlines = card.querySelector('[data-headlines]');
    let request;

    function webURL(value, base) {
      try {
        const url = new URL(value, base);
        if (['https:', 'http:'].includes(url.protocol) && !url.username && !url.password) return url.href;
      } catch {
        return null;
      }
    }

    async function loadFeed() {
      request?.abort();
      const controller = new AbortController();
      request = controller;
      const timeout = setTimeout(() => controller.abort(), 15000);
      headlines.replaceChildren();
      refresh.hidden = false;
      if (heading.dataset.url !== config.feedUrl) {
        heading.dataset.url = config.feedUrl;
        heading.textContent = new URL(config.feedUrl).hostname;
      }
      refresh.disabled = true;
      message.textContent = 'Loading feed…';
      try {
        const response = await fetch('/dashboard/feed', {
          method: 'POST',
          headers: {'Content-Type': 'application/json', 'X-OPS-CSRF': grid.dataset.layoutCsrf},
          body: JSON.stringify({url: config.feedUrl}),
          signal: controller.signal
        });
        const data = await response.json();
        if (request !== controller) return;
        if (!response.ok) {
          message.textContent = data.error || 'Could not load this feed.';
          return;
        }
        const xml = new DOMParser().parseFromString(data.xml, 'application/xml');
        if (!['rss', 'RDF', 'feed'].includes(xml.documentElement.localName) || xml.querySelector('parsererror')) {
          message.textContent = 'Expected an RSS or Atom feed.';
          return;
        }
        const name = xml.querySelector('channel > title, feed > title')?.textContent.trim();
        heading.textContent = name || new URL(config.feedUrl).hostname;
        for (const item of xml.querySelectorAll('item, entry')) {
          const title = item.querySelector('title')?.textContent.trim();
          if (!title) continue;
          const link = item.querySelector('link[rel="alternate"], link:not([rel])');
          const value = link?.getAttribute('href') || link?.textContent.trim();
          const href = value && webURL(value, data.url);
          const row = document.createElement('li');
          if (href) {
            const anchor = document.createElement('a');
            anchor.href = href;
            anchor.target = '_blank';
            anchor.rel = 'noopener noreferrer';
            anchor.textContent = title;
            row.append(anchor);
          } else {
            const label = document.createElement('span');
            label.textContent = title;
            row.append(label);
          }
          headlines.append(row);
          if (headlines.childElementCount === 10) break;
        }
        message.textContent = headlines.childElementCount ? '' : 'No headlines available.';
      } catch {
        if (request === controller) message.textContent = 'Feed request failed. Try refreshing the dashboard.';
      } finally {
        clearTimeout(timeout);
        if (request === controller) refresh.disabled = false;
      }
    }

    input.value = config.feedUrl;
    card.addEventListener('dashboard-edit-change', () => {
      form.hidden = !editing && !!config.feedUrl;
      input.value = config.feedUrl;
    });
    form.addEventListener('submit', event => {
      event.preventDefault();
      const url = webURL(input.value);
      if (!url) {
        message.textContent = 'Enter an HTTP or HTTPS URL without credentials.';
        return;
      }
      config.feedUrl = url;
      form.hidden = !editing;
      save();
      loadFeed();
    });
    refresh.addEventListener('click', loadFeed);
    if (webURL(config.feedUrl)) loadFeed();
  }

  function bindClock(card, config) {
    const settings = card.querySelector('[data-clock-settings]');
    const dialog = card.querySelector('[data-clock-dialog]');
    const form = dialog.querySelector('form');
    const display = card.querySelector('[data-clock-display]');
    const time = display.querySelector('[data-clock-time]');
    const face = display.querySelector('[data-clock-face]');
    const dateText = display.querySelector('[data-clock-date]');
    const calendar = display.querySelector('[data-clock-calendar]');
    const message = display.querySelector('[data-clock-status]');
    const hourHand = face.querySelector('[data-hour]');
    const minuteHand = face.querySelector('[data-minute]');
    const secondHand = face.querySelector('[data-second]');
    let renderedCalendarDate;

    function draw(date, unavailable) {
      const options = config.clock;
      display.dataset.mode = options.mode;
      time.hidden = !date || !options.showClock;
      face.hidden = time.hidden || options.mode !== 'analog';
      secondHand.hidden = !options.seconds;
      const hasDate = Boolean(date && options.showDate);
      calendar.hidden = !hasDate || options.dateFormat !== 'calendar';
      dateText.hidden = !hasDate || options.dateFormat === 'calendar';
      message.hidden = Boolean(date) || (!options.showClock && !options.showDate);
      if (!date) {
        if (unavailable) message.textContent = unavailable;
        return;
      }
      if (!time.hidden) {
        const hours = date.getUTCHours();
        const minutes = date.getUTCMinutes();
        const seconds = date.getUTCSeconds();
        time.textContent = OpsRegionalTime.time(date, {timeZone: 'UTC', seconds: options.seconds});
        time.dateTime = date.toISOString().slice(11, options.seconds ? 19 : 16);
        if (!face.hidden) {
          hourHand.style.transform = 'rotate(' + (hours * 30 + minutes / 2) + 'deg)';
          minuteHand.style.transform = 'rotate(' + (minutes * 6 + (options.seconds ? seconds / 10 : 0)) + 'deg)';
          secondHand.style.transform = 'rotate(' + seconds * 6 + 'deg)';
        }
      }
      if (!dateText.hidden) {
        dateText.dateTime = clockDateKey(date);
        dateText.textContent = formatClockDate(date, options.dateFormat);
      }
      if (!calendar.hidden && clockDateKey(date) !== renderedCalendarDate) {
        renderMonth(calendar, date);
        renderedCalendarDate = clockDateKey(date);
      }
    }

    const fields = form.elements;
    function updateFields() {
      form.querySelector('[data-clock-options]').disabled = !fields.show_clock.checked;
      form.querySelector('[data-date-options]').disabled = !fields.show_date.checked;
    }
    settings.addEventListener('click', () => {
      if (!editing) return;
      const options = config.clock;
      fields.show_clock.checked = options.showClock;
      fields.clock_mode.value = options.mode;
      fields.show_seconds.checked = options.seconds;
      fields.show_date.checked = options.showDate;
      fields.date_format.value = options.dateFormat;
      updateFields();
      dialog.showModal();
    });
    form.addEventListener('change', updateFields);
    dialog.querySelector('[data-cancel-clock]').addEventListener('click', () => dialog.close());
    form.addEventListener('submit', event => {
      event.preventDefault();
      config.clock = clockSettings({
        showClock: fields.show_clock.checked,
        mode: fields.clock_mode.value,
        seconds: fields.show_seconds.checked,
        showDate: fields.show_date.checked,
        dateFormat: fields.date_format.value,
      });
      save();
      if (clockSample) tickClocks(true);
      else draw(null);
      applySize(card, config);
      dialog.close();
    });

    settings.hidden = false;
    clocks.add(draw);
    draw(null);
    tickClocks(true);
    if (!clockTimer) {
      refreshClocks();
      clockTimer = window.setInterval(tickClocks, 250);
    }
    return () => {
      clocks.delete(draw);
      if (!clocks.size) {
        window.clearInterval(clockTimer);
        clockTimer = null;
      }
    };
  }

  function setCardEditing(card) {
    card.querySelectorAll('.dash-widget-tools, .dash-action-tools, [data-resize], [data-unpin], [data-edit-pin], [data-rename-widget]')
      .forEach(element => { element.hidden = !editing; });
    card.dispatchEvent(new Event('dashboard-edit-change'));
  }

  function createSystemStatusStream() {
    const listeners = new Set();
    let snapshot = null;
    let disposed = false;
    let timer;
    let controller;
    let socket;
    let retryDelay = 1000;

    function reconnect() {
      window.clearTimeout(timer);
      if (disposed) return;
      timer = window.setTimeout(connect, retryDelay);
      retryDelay = Math.min(retryDelay * 2, 20000);
    }

    async function connect() {
      controller = new AbortController();
      timer = window.setTimeout(() => controller.abort(), 10000);
      try {
        const response = await fetch('/dashboard/system-status/session', {cache: 'no-store', signal: controller.signal});
        if (disposed) return;
        if (response.redirected || response.status === 403 || response.status === 401) {
          window.clearTimeout(timer);
          return;
        }
        if (!response.ok) throw new Error('System status session failed');
        const info = await response.json();
        if (disposed) return;
        window.clearTimeout(timer);
        const url = new URL(info.websocket_path, window.location.href);
        url.protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
        url.searchParams.set('token', info.token);
        socket = new WebSocket(url);
        timer = window.setTimeout(() => socket.close(), 20000);
        socket.addEventListener('message', event => {
          if (disposed) return;
          let data;
          try {
            data = JSON.parse(event.data);
          } catch (_error) {
            return;
          }
          if (data?.type !== 'system_status') return;
          window.clearTimeout(timer);
          timer = window.setTimeout(() => socket.close(), 20000);
          retryDelay = 1000;
          if (!data.metrics) return;
          snapshot = {
            ...data.metrics,
            active_broadcasts: data.metrics.active_broadcasts ?? snapshot?.active_broadcasts ?? null,
          };
          listeners.forEach(listener => listener(snapshot));
        });
        socket.addEventListener('close', reconnect);
      } catch (_error) {
        reconnect();
      }
    }

    connect();
    return {
      subscribe(listener) {
        listeners.add(listener);
        if (snapshot) listener(snapshot);
        return () => {
          listeners.delete(listener);
          if (listeners.size) return;
          disposed = true;
          controller?.abort();
          socket?.close();
          window.clearTimeout(timer);
          systemStatusStream = null;
        };
      },
    };
  }

  function bindSystemStatus(card) {
    const readings = card.querySelector('[data-system-readings]');
    const broadcasts = card.querySelector('[data-system-broadcasts]');
    const uptime = card.querySelector('[data-system-uptime]');
    const rings = Object.fromEntries(Array.from(card.querySelectorAll('[data-system-ring]'),
      element => [element.dataset.systemRing, element]));
    const details = Object.fromEntries(Array.from(card.querySelectorAll('[data-system-detail]'),
      element => [element.dataset.systemDetail, element]));
    const numbers = new Intl.NumberFormat(undefined, {maximumFractionDigits: 1});

    function formatBytes(bytes) {
      const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB'];
      let unit = 0;
      while (bytes >= 1024 && unit < units.length - 1) {
        bytes /= 1024;
        unit += 1;
      }
      return `${numbers.format(bytes)} ${units[unit]}`;
    }

    function setUsage(ring, percent) {
      const usage = clamp(percent, 0, 100);
      ring.textContent = `${numbers.format(usage)}%`;
      ring.style.setProperty('--dash-ring-progress', `${usage}%`);
      ring.dataset.level = usage >= 90 ? 'red' : usage >= 75 ? 'orange' : usage >= 60 ? 'yellow' : 'green';
    }

    function render(data) {
      setUsage(rings.cpu, data.cpu);
      for (const name of ['memory', 'storage']) {
        const {percent, used, total} = data[name];
        setUsage(rings[name], percent);
        details[name].textContent = `${formatBytes(used)} / ${formatBytes(total)}`;
      }
      broadcasts.textContent = data.active_broadcasts === null ? '—' : numbers.format(data.active_broadcasts);
      const minutes = Math.floor(data.uptime / 60);
      const hours = Math.floor(minutes / 60);
      const days = Math.floor(hours / 24);
      uptime.textContent = days ? `${numbers.format(days)}d ${hours % 24}h ${minutes % 60}m`
        : hours ? `${hours}h ${minutes % 60}m` : `${minutes}m ${data.uptime % 60}s`;
      readings.hidden = false;
    }

    systemStatusStream ??= createSystemStatusStream();
    widgetDisposers.set(card, systemStatusStream.subscribe(render));
  }

  function bindPluginWidget(card, template) {
    const content = card.querySelector('.dash-widget-content');
    content.classList.add('dash-plugin-content');
    const url = template?.dataset.widgetUrl;
    if (!url) {
      content.textContent = 'This plugin widget is unavailable.';
      return;
    }
    let disposed = false;
    let timer;
    let controller;

    function refresh() {
      pluginRequests = pluginRequests.then(async () => {
        if (disposed) return;
        let seconds = 60;
        controller = new AbortController();
        const timeout = window.setTimeout(() => controller.abort(), 20000);
        try {
          const response = await fetch(url, {cache: 'no-store', signal: controller.signal});
          if (!response.ok || response.redirected) throw new Error('Plugin widget unavailable');
          const data = await response.json();
          if (typeof data.html !== 'string') throw new Error('Invalid plugin widget response');
          if (disposed) return;
          content.innerHTML = data.html;
          if (Number.isInteger(data.refresh_seconds)) seconds = clamp(data.refresh_seconds, 15, 300);
        } catch (_error) {
          if (disposed) return;
          content.textContent = 'This plugin widget is unavailable.';
        } finally {
          window.clearTimeout(timeout);
        }
        timer = window.setTimeout(refresh, seconds * 1000);
      });
    }
    refresh();
    widgetDisposers.set(card, () => {
      disposed = true;
      controller?.abort();
      window.clearTimeout(timer);
    });
  }

  function renderWidget(config) {
    const template = catalog.get(config.type);
    const card = frame.content.firstElementChild.cloneNode(true);
    card.dataset.widgetType = config.type;
    if (config.type === 'clock') {
      card.querySelector('.dash-widget-title').remove();
      card.querySelector('[data-title-dialog]').remove();
      const header = card.querySelector('header');
      card.addEventListener('dashboard-edit-change', () => { header.hidden = !editing; });
    } else if (config.type === 'rss') {
      card.querySelector('[data-rename-widget]').remove();
      card.querySelector('[data-title-dialog]').remove();
    } else {
      bindWidgetTitle(card, config, template?.dataset.widgetTitle || 'Unavailable plugin widget');
    }
    const content = card.querySelector('.dash-widget-content');
    const header = card.querySelector('.dash-widget-header');
    if (template) content.append(template.content.cloneNode(true));
    bindLayoutHandle(card, card.querySelector('[data-move]'), config, false);
    bindLayoutHandle(card, card.querySelector('[data-resize]'), config, true);
    if (config.type === 'rss') bindFeed(card, config);
    if (config.type === 'messages') bindMessages(card, config);
    if (config.type === 'system-status') bindSystemStatus(card);
    if (pluginType.test(config.type)) bindPluginWidget(card, template);
    const removeClock = config.type === 'clock' ? bindClock(card, config) : null;
    card.querySelector('[data-remove]').addEventListener('click', () => {
      if (!editing) return;
      widgets = widgets.filter(widget => widget !== config);
      removeClock?.();
      widgetDisposers.get(card)?.();
      widgetDisposers.delete(card);
      widgetCards.delete(card);
      resizeObserver.unobserve(content);
      resizeObserver.unobserve(header);
      card.remove();
      save();
      updatePicker();
      add.focus();
    });
    setCardEditing(card);
    grid.append(card);
    widgetCards.set(card, config);
    applySize(card, config);
    resizeObserver.observe(content);
    resizeObserver.observe(header);
  }

  function setPickerOpen(open) {
    widgetPicker.hidden = !open;
    add.setAttribute('aria-expanded', String(open));
    if (open) widgetPicker.querySelector('button')?.focus();
  }

  function updatePicker() {
    widgetPicker.replaceChildren();
    for (const [type, template] of catalog) {
      const option = document.createElement('button');
      option.type = 'button';
      option.className = 'dash-icon-button';
      option.textContent = template.dataset.widgetPlugin
        ? `${template.dataset.widgetTitle} (${template.dataset.widgetPlugin})` : template.dataset.widgetTitle;
      option.addEventListener('click', () => {
        const config = widgetConfig(type, {width: 6});
        widgets.push(config);
        renderWidget(config);
        save();
        updatePicker();
        grid.lastElementChild.querySelector('[data-remove]').focus();
      });
      widgetPicker.append(option);
    }
    add.disabled = catalog.size === 0;
    setPickerOpen(false);
  }

  edit.addEventListener('click', () => {
    editing = !editing;
    edit.setAttribute('aria-pressed', String(editing));
    edit.setAttribute('aria-label', editing ? 'Finish editing dashboard' : 'Edit dashboard');
    edit.title = edit.getAttribute('aria-label');
    edit.firstElementChild.className = editing ? 'fa-solid fa-check' : 'fa-solid fa-pencil';
    editTools.hidden = !editing;
    grid.dataset.editing = editing;
    Array.from(grid.children).forEach(setCardEditing);
    setPickerOpen(false);
    if (!editing && layoutChanged && !pendingWrites) save();
  });
  add.addEventListener('click', () => setPickerOpen(widgetPicker.hidden));
  document.addEventListener('pointerdown', event => {
    if (!editTools.contains(event.target)) setPickerOpen(false);
  });
  toolbar.addEventListener('keydown', event => {
    if (event.key === 'Escape' && !widgetPicker.hidden) {
      setPickerOpen(false);
      add.focus();
    }
  });
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) refreshClocks();
  });
  resizeObserver.observe(dashboard);
  resizeObserver.observe(grid);
  widgets.forEach(renderWidget);
  updatePicker();
  toolbar.hidden = false;
  refreshLayout();
  window.addEventListener('pageshow', event => {
    if (event.persisted) refreshLayout();
  });
})();
