(() => {
    const form = document.getElementById('nightRingerForm');
    const editor = document.getElementById('ringerSchedule');
    const toggle = form.elements.schedule_enabled;
    const field = form.elements.night_ringer_schedule;
    const initial = JSON.parse(field.value);
    const lists = Object.fromEntries(Array.from(editor.querySelectorAll('[data-rules]'), list => [list.dataset.rules, list]));

    function updateRule(row) {
        const holiday = row.querySelector('[data-key="holiday"]');
        if (!holiday) return;
        const kind = holiday.value;
        const custom = kind.startsWith('custom-');
        const visible = new Set([kind]);
        if (custom) visible.add('custom');
        else visible.add('preset');
        if (kind === 'custom-fixed' || kind === 'custom-weekday') visible.add('annual');
        if (!row.querySelector('[data-key="off"]').checked) visible.add('time');
        row.querySelectorAll('[data-for]').forEach(label => {
            label.hidden = label.querySelector('input, select').disabled = !visible.has(label.dataset.for);
        });
    }

    function addRule(list, kind, values) {
        const row = document.getElementById(`ringer-${kind}-template`).content.firstElementChild.cloneNode(true);
        row.querySelectorAll('[data-key]').forEach(input => {
            const value = values[input.dataset.key];
            if (input.type === 'checkbox') input.checked = value === true;
            else if (value !== undefined) input.value = value;
        });
        updateRule(row);
        list.appendChild(row);
        return row;
    }

    for (const [kind, list] of Object.entries(lists)) {
        initial[kind].forEach(rule => addRule(list, kind, rule));
    }
    function syncToggle() {
        editor.hidden = editor.disabled = !toggle.checked;
    }
    toggle.addEventListener('change', syncToggle);
    syncToggle();
    editor.addEventListener('change', event => {
        const row = event.target.closest('.ringer-schedule-rule');
        if (row) updateRule(row);
    });
    editor.addEventListener('click', event => {
        const add = event.target.closest('[data-add-rule]');
        if (add) {
            const kind = add.dataset.addRule;
            const defaults = kind === 'holidays' ? {holiday: 'custom-fixed'} : {};
            addRule(lists[kind], kind, defaults).querySelector('[data-key]').focus();
        }
        const remove = event.target.closest('[data-remove-rule]');
        if (remove) remove.closest('.ringer-schedule-rule').remove();
    });
    form.addEventListener('submit', () => {
        const rules = {};
        for (const [kind, list] of Object.entries(lists)) {
            rules[kind] = Array.from(list.children, row => Object.fromEntries(
                Array.from(row.querySelectorAll('[data-key]:not([disabled])'), input => [
                    input.dataset.key, input.type === 'checkbox' ? input.checked : input.value
                ])
            ));
        }
        field.value = JSON.stringify(rules);
    });
})();
