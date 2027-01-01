(() => {
  const form = document.querySelector('.history-query');
  const dialog = document.getElementById('history-progress');
  if (!form || !dialog) return;
  const heading = dialog.querySelector('h2');
  const error = document.getElementById('history-report-error');

  form.querySelectorAll('.history-filter-picker').forEach(picker => {
    picker.addEventListener('change', () => {
      const count = picker.querySelectorAll('input:checked').length;
      picker.querySelector('[data-filter-summary]').textContent = count ? `${count} selected` : picker.dataset.emptyLabel;
    });
  });

  const menus = Array.from(form.querySelectorAll('details[name="history-query-menu"]'));
  menus.forEach(menu => {
    menu.addEventListener('toggle', () => {
      if (menu.open) menus.forEach(other => { if (other !== menu) other.open = false; });
    });
    menu.addEventListener('keydown', event => {
      if (event.key !== 'Escape' || !menu.open) return;
      event.preventDefault();
      menu.open = false;
      menu.querySelector('summary').focus();
    });
  });
  document.addEventListener('pointerdown', event => {
    menus.forEach(menu => {
      if (menu.open && !menu.contains(event.target)) menu.open = false;
    });
  });

  function busy(title) {
    error.hidden = true;
    heading.textContent = title;
    if (!dialog.open) dialog.showModal();
  }

  async function download(response) {
    if (!response.ok || !response.headers.get('Content-Type')?.startsWith('application/pdf')) {
      throw new Error('Unable to generate the PDF report.');
    }
    const disposition = response.headers.get('Content-Disposition') || '';
    const filename = disposition.match(/filename="?([A-Za-z0-9_.-]+\.pdf)"?/i)?.[1];
    const objectUrl = URL.createObjectURL(await response.blob());
    const link = document.createElement('a');
    link.href = objectUrl;
    link.download = filename || dialog.dataset.reportFilename;
    link.click();
    setTimeout(() => URL.revokeObjectURL(objectUrl), 30000);
  }

  form.addEventListener('submit', async event => {
    event.preventDefault();
    const url = new URL(form.action);
    url.search = new URLSearchParams(new FormData(form));
    if (event.submitter?.value !== 'pdf') {
      busy(dialog.dataset.searchLabel);
      window.location.assign(url);
      return;
    }
    busy('Generating PDF Report');
    try {
      url.searchParams.set('format', 'pdf');
      let response = await fetch(url);
      if (response.status === 204) {
        dialog.close();
        if (!window.confirm('Query returned no results. Continue to generate a blank PDF?')) return;
        busy('Generating PDF Report');
        url.searchParams.set('allow_empty', '1');
        response = await fetch(url);
      }
      if (response.status === 409) {
        const {token, parts} = await response.json();
        if (!token || !Number.isInteger(parts) || parts < 2) throw new Error('Invalid report plan.');
        dialog.close();
        if (!window.confirm(`Query is too large to print on a single PDF. Continue to generate by splitting into ${parts} PDFs?`)) return;
        busy('Generating PDF Report');
        const partUrl = new URL(form.action);
        partUrl.search = new URLSearchParams({format: 'pdf-part', token});
        for (let part = 1; part <= parts; part += 1) {
          partUrl.searchParams.set('part', String(part));
          await download(await fetch(partUrl));
        }
      } else {
        await download(response);
      }
    } catch (_error) {
      error.hidden = false;
    } finally {
      if (dialog.open) dialog.close();
    }
  });
  dialog.addEventListener('cancel', event => event.preventDefault());
  document.querySelectorAll('.history-nav').forEach(nav => nav.addEventListener('click', event => {
    if (event.target.closest('a') && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) {
      busy(dialog.dataset.searchLabel);
    }
  }));
  window.addEventListener('pageshow', () => { if (dialog.open) dialog.close(); });
})();
