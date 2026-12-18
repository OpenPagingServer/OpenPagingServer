function filterAssetPicker(input) {
    const modal = input.closest('.message-icon-picker-modal');
    const query = input.value.trim().toLowerCase();
    const cards = modal.querySelectorAll('.message-icon-asset-card[data-name]');
    let hasMatch = false;
    for (const card of cards) {
        card.hidden = !card.dataset.name.toLowerCase().includes(query);
        hasMatch ||= !card.hidden;
    }

    modal.querySelector('.asset-picker-search-clear').hidden = !input.value;
    const status = modal.querySelector('.asset-picker-search-status');
    status.textContent = query && cards.length && !hasMatch ? 'No files match your search.' : '';
    modal.querySelector('.message-icon-picker-body').scrollTop = 0;
}

function resetAssetPickerSearch(modal) {
    const input = modal.querySelector('.asset-picker-search input');
    input.value = '';
    filterAssetPicker(input);
}

document.addEventListener('input', event => {
    if (event.target.matches('.asset-picker-search input')) filterAssetPicker(event.target);
});

document.addEventListener('click', event => {
    const clear = event.target.closest('.asset-picker-search-clear');
    if (!clear) return;
    const modal = clear.closest('.message-icon-picker-modal');
    resetAssetPickerSearch(modal);
    modal.querySelector('.asset-picker-search input').focus();
});

document.addEventListener('keydown', event => {
    if (event.key === 'Enter' && event.target.matches('.asset-picker-search input')) {
        event.preventDefault();
    }
});
