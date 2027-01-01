(() => {
  const dialog = document.getElementById('scheduleDialog');
  if (!dialog) return;
  const form = dialog.querySelector('form');
  const date = form.elements.send_date;
  const time = form.elements.send_time;
  const repeat = form.elements.repeat;
  const until = form.elements.repeat_until;
  const days = dialog.querySelector('.schedule-days');
  const weekdayPicker = dialog.querySelector('[data-weekdays]');
  const weekdays = [...form.querySelectorAll('[name=repeat_weekday]')];
  const error = dialog.querySelector('[role=alert]');
  const today = dialog.dataset.today;
  const serverStart = Date.parse(today + 'T' + dialog.dataset.now + 'Z');
  const loaded = performance.now();
  let month;
  const format = (day, options) => day.toLocaleDateString(undefined, {...options, timeZone:'UTC'});
  function updateRepeat() {
    if (!repeat) return;
    const recurring = repeat.value !== 'once';
    const weekly = repeat.value === 'weekly';
    until.disabled = !recurring;
    until.parentElement.hidden = !recurring;
    weekdayPicker.hidden = !weekly;
    weekdays.forEach(day => { day.disabled = !weekly; });
    const earliest = new Date(date.value + 'T00:00:00Z');
    const offsets = weekdays.filter(day => day.checked)
      .map(day => (Number(day.value) - earliest.getUTCDay() + 7) % 7)
      .sort((a, b) => a - b);
    weekdays[0].setCustomValidity(weekly && !offsets.length ? 'Select at least one weekday.' : '');
    if (repeat.value === 'monthly') {
      const day = earliest.getUTCDate();
      earliest.setUTCMonth(earliest.getUTCMonth() + 2, 0);
      earliest.setUTCDate(Math.min(day, earliest.getUTCDate()));
    } else {
      const second = weekly && offsets.length ? (offsets[1] ?? offsets[0] + 7) : 1;
      earliest.setUTCDate(earliest.getUTCDate() + second);
    }
    until.min = earliest.toISOString().slice(0,10);
  }
  function draw() {
    dialog.querySelector('strong').textContent = format(month, {month:'long',year:'numeric'});
    dialog.querySelector('[data-step="-1"]').disabled = month.toISOString().slice(0,7) <= today.slice(0,7);
    days.replaceChildren();
    for (let i = 0; i < 7; i++) {
      const heading = document.createElement('span');
      heading.textContent = format(new Date(Date.UTC(2023,0,1+i)), {weekday:'short'});
      days.appendChild(heading);
    }
    const day = new Date(month);
    while (day.getUTCMonth() === month.getUTCMonth()) {
      const key = day.toISOString().slice(0,10);
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = day.getUTCDate();
      button.disabled = key < today;
      button.setAttribute('aria-label', format(day, {dateStyle:'full'}));
      button.setAttribute('aria-pressed', String(key === date.value));
      if (key === today) button.setAttribute('aria-current','date');
      if (day.getUTCDate() === 1) button.style.gridColumnStart = day.getUTCDay()+1;
      button.onclick = () => {
        date.value = key;
        error.textContent = '';
        updateRepeat();
        days.querySelectorAll('button').forEach(item => item.setAttribute('aria-pressed',String(item === button)));
      };
      days.appendChild(button);
      day.setUTCDate(day.getUTCDate()+1);
    }
  }
  dialog.querySelectorAll('[data-step]').forEach(button => {
    button.onclick = () => {
      month.setUTCMonth(month.getUTCMonth()+Number(button.dataset.step));
      draw();
    };
  });
  function open() {
    month = new Date(date.value.slice(0, 7) + '-01T00:00:00Z');
    updateRepeat();
    draw();
    dialog.showModal();
    days.querySelector('[aria-pressed=true]')?.focus();
  }
  const opener = document.getElementById('openSchedule');
  let target;
  if (opener) {
    opener.onclick = open;
  } else {
    document.getElementById('broadcastListRoot').addEventListener('click', event => {
      const button = event.target.closest('[data-reschedule]');
      if (!button) return;
      target = button.dataset;
      [date.value, time.value] = target.when.split('T');
      error.textContent = '';
      open();
    });
  }
  dialog.querySelector('[data-cancel]').onclick = () => dialog.close();
  if (repeat) {
    repeat.onchange = () => {
      if (repeat.value === 'weekly' && !weekdays.some(day => day.checked)) {
        weekdays[new Date(date.value + 'T00:00:00Z').getUTCDay()].checked = true;
      }
      updateRepeat();
    };
    weekdayPicker.onchange = updateRepeat;
  }
  time.oninput = () => { error.textContent = ''; };
  form.onsubmit = async event => {
    const selected = Date.parse(date.value + 'T' + time.value + ':00Z');
    if (!days.querySelector('[aria-pressed=true]') || !(selected > serverStart + performance.now() - loaded)) {
      event.preventDefault();
      error.textContent = 'Choose a future date and time in the displayed month.';
      return;
    }
    if (!target) return;
    event.preventDefault();
    const button = form.querySelector('[type=submit]');
    button.disabled = true;
    try {
      const ok = await performBroadcastAction('reschedule', target.reschedule, {
        send_date: date.value, send_time: time.value, original: target.when
      });
      if (ok) dialog.close();
    } finally {
      button.disabled = false;
    }
  };
  if (error.textContent) open();
})();
