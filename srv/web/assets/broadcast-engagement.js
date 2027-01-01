
(() => {
  if (window.opsBroadcastEngagement) return;
  const desktop = Boolean(window.__opsEmergencyEngagement);
  const element = (tag, text, props = {}) => {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    Object.assign(node, props);
    return node;
  };
  const label = (text, input) => {
    const wrap = element('label', '', {className: 'ops-form-field'});
    input.setAttribute('aria-label', text);
    wrap.append(element('span', text), input);
    return wrap;
  };
  const check = (text, value, type = 'checkbox') => {
    const wrapper = element('label', '', {className: 'ops-form-check'});
    const input = element('input', '', {type, checked: Boolean(value)});
    wrapper.append(input, element('span', text));
    return [wrapper, input];
  };
  const button = (text, kind = 'button') => element('button', text, {className: 'ops-engage-button', type: kind});
  const select = (choices, selected) => {
    const box = element('select');
    for (const [value, name] of choices) box.append(element('option', name, {value}));
    box.value = selected;
    return box;
  };
  const update = async (bid, {data, csrf} = {}) => {
    if (desktop) {
      const response = await window.pywebview.api.broadcast_engagement(bid, data || null);
      if (response.error) throw Object.assign(new Error(response.error), {required: response.required});
      return response;
    }
    const url = '/broadcasts/' + encodeURIComponent(bid) + '/engagement';
    const response = await fetch(url, data ? {
      method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'X-OPS-CSRF': csrf},
      body: JSON.stringify(data)
    } : {credentials: 'same-origin', cache: 'no-store'});
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw Object.assign(new Error(result.error || 'This broadcast is unavailable.'), {required: result.required});
    return result;
  };
  const status = element('div', '', {className: 'ops-engage-status'});
  status.setAttribute('role', 'status');
  document.body.append(status);
  let statusTime;
  function announce(text, href) {
    if (!text) return;
    status.replaceChildren(href ? element('a', text, {href}) : document.createTextNode(text));
    status.classList.add('visible');
    clearTimeout(statusTime);
    statusTime = setTimeout(() => status.classList.remove('visible'), 7000);
  }
  function refresh(bid, acknowledged, unread = false) {
    if (desktop) {
      if (acknowledged) document.querySelectorAll('[data-engage="acknowledge"]').forEach(node => node.remove());
      return;
    }
    if (acknowledged && window.__DASH_POLL_PATH__ === '/dashboard') {
      document.querySelectorAll('.msg-card[data-bid]').forEach(card => {
        if (card.dataset.bid === bid) card.remove();
      });
    }
    if (window.__DASH_POLL_PATH__ === '/broadcasts/' && (acknowledged || unread)) {
      document.querySelectorAll('[data-engage-id]').forEach(group => {
        if (group.dataset.engageId !== bid) return;
        const previous = group.querySelector('[data-engage="acknowledge"], [data-engage="unread"]');
        if (!previous) return;
        const replacement = button(acknowledged ? 'Mark as unread' : 'Acknowledge');
        replacement.dataset.engage = acknowledged ? 'unread' : 'acknowledge';
        if (unread) replacement.prepend(element('i', '', {className: 'fa-solid fa-check'}));
        previous.replaceWith(replacement);
      });
    }
    if (typeof window.scheduleDashboardPoll === 'function') window.scheduleDashboardPoll();
  }
  function openResponse(bid, state, acknowledge) {
    const form = state.form;
    if (!form.enabled) return;
    if (form.limit != null && state.count >= form.limit) {
      announce(form.limit_message);
      return;
    }
    const dialog = element('dialog', '', {className: 'ops-response-dialog'});
    const fields = element('form');
    fields.append(element('h2', 'Respond'));
    const bindings = new Map();
    for (const question of form.questions) {
      if (question.type === 'short' || question.type === 'long') {
        const input = element(question.type === 'short' ? 'input' : 'textarea', '', {
          required: question.required, maxLength: question.type === 'short' ? 500 : 10000
        });
        fields.append(label(question.label, input));
        if (question.type === 'long') fields.append(element('small', 'Markdown supported.'));
        bindings.set(question.id, () => input.value);
      } else {
        const group = element('fieldset');
        group.append(element('legend', question.label + (question.required ? ' *' : '')));
        const inputs = [];
        for (const value of question.options) {
          const [wrapper, input] = check(value, false, question.type === 'choice' ? 'radio' : 'checkbox');
          input.name = 'response-' + question.id;
          input.value = value;
          if (question.type === 'choice') input.required = question.required;
          inputs.push(input);
          group.append(wrapper);
        }
        fields.append(group);
        bindings.set(question.id, () => {
          const values = inputs.filter(input => input.checked).map(input => input.value);
          return question.type === 'choice' ? (values[0] || '') : values;
        });
      }
    }
    const error = element('p', '', {className: 'ops-form-error'});
    error.setAttribute('role', 'alert');
    const buttons = element('div', '', {className: 'ops-dialog-actions'});
    const cancel = button('Cancel');
    const submit = button(acknowledge ? 'Submit and acknowledge' : 'Submit response', 'submit');
    submit.classList.add('ops-filled');
    cancel.onclick = () => dialog.close();
    buttons.append(cancel, submit);
    fields.append(error, buttons);
    dialog.append(fields);
    document.body.append(dialog);
    dialog.addEventListener('close', () => dialog.remove(), {once: true});
    fields.addEventListener('submit', async event => {
      event.preventDefault();
      submit.disabled = true;
      try {
        const answers = Object.fromEntries(Array.from(bindings, ([id, read]) => [id, read()]));
        const result = await update(bid, {csrf: state.csrf, data: {action: 'respond', answers}});
        dialog.close();
        announce(result.message);
        refresh(bid, result.acknowledged);
      } catch (failure) {
        error.textContent = failure.message;
        submit.disabled = false;
      }
    });
    dialog.showModal();
  }
  document.addEventListener('click', async event => {
    const action = event.target.closest('[data-engage]');
    if (!action) return;
    const bid = action.closest('[data-engage-id]')?.dataset.engageId;
    if (!bid || action.disabled) return;
    action.disabled = true;
    try {
      const state = await update(bid);
      if (action.dataset.engage === 'respond' || (action.dataset.engage === 'acknowledge' && state.required)) {
        openResponse(bid, state, state.required);
        return;
      }
      const result = await update(bid, {csrf: state.csrf, data: {action: action.dataset.engage}});
      const unread = action.dataset.engage === 'unread';
      if (unread) seen.add(bid);
      refresh(bid, result.acknowledged, unread);
    } catch (failure) {
      announce(failure.message);
    } finally {
      action.disabled = false;
    }
  });
  const seen = new Set();
  function markSeen(card) {
    const bid = card?.dataset.bid;
    if (!bid || seen.has(bid)) return;
    seen.add(bid);
    update(bid).then(state => {
      if (!state.required) return update(bid, {csrf: state.csrf, data: {action: 'seen'}});
    }).then(result => {
      if (result) refresh(bid, false);
    }).catch(() => seen.delete(bid));
    if (seen.size > 1000) seen.delete(seen.values().next().value);
  }
  window.opsBroadcastEngagement = {
    audioFinished(bid) {
      document.querySelectorAll('.msg-card[data-engage-seen="audio"]').forEach(card => {
        if (card.dataset.bid === bid) markSeen(card);
      });
    }
  };
  document.addEventListener('click', event => {
    if (event.target.closest('button,input,select,textarea,[data-engage]')) return;
    markSeen(event.target.closest('.msg-card[data-engage-seen="visual"]'));
  });
  const cardsRoot = document.getElementById('dash-messages');
  if (cardsRoot && location.pathname === '/broadcasts/' && 'IntersectionObserver' in window) {
    const observer = new IntersectionObserver(entries => {
      for (const entry of entries) {
        if (entry.isIntersecting) {
          markSeen(entry.target);
          observer.unobserve(entry.target);
        }
      }
    }, {threshold: 0.25});
    const observeCards = () => cardsRoot.querySelectorAll('.msg-card[data-engage-seen="visual"]').forEach(card => observer.observe(card));
    observeCards();
    new MutationObserver(observeCards).observe(cardsRoot, {childList: true});
  }
  function editor(root) {
    const form = root.closest('form');
    const storage = root.querySelector('[name="response_form"]');
    const value = JSON.parse(storage.value || '{}');
    const [enabled, enabledInput] = check('Collect responses from recipients', value.enabled);
    const content = element('div', '', {className: 'ops-form-fields'});
    const [required, requiredInput] = check('A response is required to acknowledge the broadcast', value.required);
    const [notice, noticeInput] = check('Notify me for each response', value.notify || value.email);
    const limits = select([['once', 'Once'], ['custom', 'Custom limit'], ['unlimited', 'No limit']], value.limit_mode || 'once');
    const count = element('input', '', {type: 'number', min: '1', max: '1000', value: value.limit || 1});
    const countField = label('Maximum responses per recipient', count);
    const questions = element('div');
    const add = button('Add question');
    const messages = {};
    for (const [key, text] of [['success', 'Successful submission'], ['limit_message', 'Response limit reached'], ['invalid', 'Invalid response']]) {
      messages[key] = element('input', '', {value: value[key] || '', maxLength: 500});
      content.append(label(text, messages[key]));
    }
    content.prepend(required, label('Responses per recipient', limits), countField, questions, add);
    content.append(notice);
    root.append(enabled, content);
    function addQuestion(q = {}) {
      const field = element('fieldset', '', {className: 'ops-question-editor'});
      field.append(element('legend', 'Question'));
      const question = element('input', '', {value: q.label || '', maxLength: 240});
      const kind = select([['short', 'Short text'], ['long', 'Long text (Markdown)'], ['choice', 'Multiple choice'], ['checkboxes', 'Checkboxes']], q.type || 'short');
      const options = element('textarea', '', {value: (q.options || []).join('\n')});
      const optionsField = label('Options, one per line', options);
      const [mandatory, mandatoryInput] = check('Required question', q.required);
      const remove = button('Remove question');
      field.append(label('Question text', question), label('Question type', kind), optionsField, mandatory, remove);
      function renderOptions() { optionsField.hidden = !['choice', 'checkboxes'].includes(kind.value); }
      kind.addEventListener('change', renderOptions);
      renderOptions();
      field.getQuestion = () => ({
        label: question.value, type: kind.value, options: options.value.split('\n'), required: mandatoryInput.checked
      });
      remove.onclick = () => { field.remove(); save(); };
      questions.append(field);
    }
    const save = () => {
      content.hidden = !enabledInput.checked;
      countField.hidden = limits.value !== 'custom';
      storage.value = JSON.stringify({
        enabled: enabledInput.checked, required: requiredInput.checked,
        notify: noticeInput.checked, limit_mode: limits.value, limit: count.value,
        questions: Array.from(questions.children, field => field.getQuestion()),
        ...Object.fromEntries(Object.entries(messages).map(([key, input]) => [key, input.value]))
      });
    };
    (value.questions || []).forEach(addQuestion);
    add.onclick = () => { if (questions.children.length < 25) { addQuestion(); save(); } };
    root.addEventListener('input', save);
    form?.addEventListener('submit', save, true);
    save();
  }
  document.querySelectorAll('[data-response-editor]').forEach(editor);
  const notifications = document.querySelector('[data-response-notifications]');
  if (notifications && !desktop) {
    const key = 'ops-response-notification-' + notifications.dataset.responseNotifications;
    let after = localStorage.getItem(key) || '0';
    let pending = false;
    async function poll() {
      if (pending || document.visibilityState === 'hidden') return;
      pending = true;
      try {
        const response = await fetch('/broadcasts/response-notifications?after=' + encodeURIComponent(after), {
          cache: 'no-store',
          redirect: 'error'
        });
        if (!response.ok) return;
        for (const item of (await response.json()).notifications) {
          if ('Notification' in window && Notification.permission === 'granted') {
            const notice = new Notification(item.text);
            notice.onclick = () => location.assign(item.href);
          } else {
            const entry = element('a', item.text, {href: item.href});
            notifications.append(entry);
            notifications.hidden = false;
          }
          after = item.id;
          localStorage.setItem(key, after);
        }
      } catch (_) {
      } finally {
        pending = false;
      }
    }
    poll();
    setInterval(poll, 12000);
  }
})();
