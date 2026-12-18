from html import escape


PACKAGE_UPLOAD_STYLE = '<link rel="stylesheet" href="/assets/package-upload.css">'
PACKAGE_UPLOAD_SCRIPT = """
document.querySelectorAll('[data-package-upload-open]').forEach(button => {
    const dialog = document.getElementById(button.dataset.packageUploadOpen);
    if (!dialog) return;
    button.addEventListener('click', () => dialog.showModal());
    dialog.querySelectorAll('[data-package-upload-close]').forEach(close => {
        close.addEventListener('click', () => dialog.close());
    });
    dialog.addEventListener('click', event => {
        if (event.target === dialog) dialog.close();
    });
    const fileInput = dialog.querySelector('[data-max-upload-bytes]');
    if (fileInput) {
        fileInput.addEventListener('change', () => {
            const file = fileInput.files[0];
            const tooLarge = file && file.size > Number(fileInput.dataset.maxUploadBytes);
            fileInput.setCustomValidity(tooLarge ? 'Choose a file up to ' + fileInput.dataset.uploadLimit + '.' : '');
        });
    }
    if (dialog.querySelector('.package-upload-error')) dialog.showModal();
});
"""


def package_upload_dialog(identifier, title, prompt, extension, limit, file_field, fields="", *, error="", max_bytes=None):
    error_html = f'<p class="package-upload-error" role="alert">{escape(error)}</p>' if error else ""
    size_attrs = f' data-max-upload-bytes="{max_bytes}" data-upload-limit="{escape(limit)}"' if max_bytes else ""
    return f"""
<dialog id="{identifier}" class="package-upload" aria-labelledby="{identifier}-title">
    <header class="package-upload-header">
        <h2 id="{identifier}-title">{escape(title)}</h2>
        <button class="package-upload-close" type="button" data-package-upload-close aria-label="Close">
            <i class="fa-solid fa-xmark" aria-hidden="true"></i>
        </button>
    </header>
    <form method="post" enctype="multipart/form-data">
        {fields}
        <div class="package-upload-body">
            {error_html}
            <label class="package-upload-picker">
                <i class="fa-solid fa-cloud-arrow-up" aria-hidden="true"></i>
                <span class="package-upload-prompt">{escape(prompt)}</span>
                <span class="package-upload-hint">Allowed: {escape(extension)}. Limit: {escape(limit)}.</span>
                <input type="file" name="{file_field}" accept="{escape(extension)}"{size_attrs} required>
            </label>
        </div>
        <div class="package-upload-actions">
            <button class="package-upload-button subtle" type="button" data-package-upload-close>Cancel</button>
            <button class="package-upload-button" type="submit">
                <i class="fa-solid fa-upload" aria-hidden="true"></i> Upload
            </button>
        </div>
    </form>
</dialog>"""
