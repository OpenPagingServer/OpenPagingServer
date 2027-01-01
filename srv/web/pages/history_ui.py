from datetime import date
import sys
from urllib.parse import urlencode

from srv.web.app import h, request
from srv.web.pages.broadcasts.index import BROADCASTS_STYLE
from srv.web.pages.dashboard import DASHBOARD_STYLE
from srv.web.pages.messages.form_common import MARKDOWN_STYLESHEET
from srv.web.pages.progress import ICON_SPINNER, SPINNER_STYLE


PAGE_SIZE = 50
DEFAULT_QUERY_LIMIT = 250
HISTORY_ASSETS = (
    MARKDOWN_STYLESHEET + '<script defer src="/assets/message-review.js?v=3"></script>'
    '<script defer src="/assets/broadcast-history.js?v=8"></script>'
)
HISTORY_STYLE = BROADCASTS_STYLE + DASHBOARD_STYLE + SPINNER_STYLE + """
.history-page{font-family:var(--ops-ui-font, Tahoma,"DejaVu Sans","Liberation Sans",sans-serif);--history-surface:#FFF;--history-subtle:#F8F9FA;--history-border:#E0E0E0;--history-muted:#5F6368}
.history-query{display:flex;align-items:flex-end;flex-wrap:wrap;gap:12px 16px;margin:0 0 20px;padding:16px;
  border:1px solid var(--history-border);border-radius:12px;background:var(--history-surface)}
.history-query label{min-width:0;font-size:.9rem;font-weight:500}
.history-query > label,.history-query .query-select{display:grid;gap:4px;line-height:1.2;margin:0;}
.history-query .query-text{flex:1 1 13rem}
.history-query .query-select{flex:1 1 10rem;min-width:0}
.history-filter-label{font-size:.9rem;font-weight:500}
.history-filter-picker{position:relative}
.history-filter-picker summary{display:flex;align-items:center;justify-content:space-between;gap:8px;box-sizing:border-box;
  height:36px;padding:0 10px;border:1px solid var(--history-border);border-radius:8px;cursor:pointer;
  background:var(--history-surface);font-size:.9rem}
.history-filter-picker summary::-webkit-details-marker{display:none}
.history-filter-picker summary i{font-size:.75em}
.history-filter-picker .filter-options{position:absolute;z-index:6;top:100%;left:0;right:0;min-width:160px;max-height:230px;
  overflow:auto;padding:6px;border:1px solid var(--history-border);border-radius:8px;background:var(--history-surface);
  box-shadow:0 4px 16px #0002}
.history-filter-picker label{display:flex;align-items:center;gap:8px;padding:5px;cursor:pointer;overflow-wrap:anywhere}
.history-filter-picker input{flex:none;accent-color:var(--ops-accent)}
.history-query .query-limit{flex:0 1 8rem}
.history-query input:is([type=search],[type=date],[type=number]),.history-query select{box-sizing:border-box;width:100%;min-width:0;
  height:36px;padding:0 10px;border:1px solid var(--history-border);border-radius:8px;
  background:var(--history-surface);color:inherit;font:inherit}
.history-query input:focus-visible{outline:2px solid var(--ops-accent);outline-offset:1px}
.history-query fieldset{border:0;padding:0;margin:0;min-width:0}
.history-query .query-date{flex:0 1 9.5rem}
.history-filters-actions{display:flex;align-items:center;justify-content:flex-start;gap:8px;flex-basis:100%}
.history-columns .history-columns-toggle{display:grid;place-items:center;width:36px;height:36px;
  border:0;border-radius:50%;background:transparent;color:inherit;cursor:pointer}
.history-columns .history-columns-toggle:hover{background:#8882}
.history-columns-toggle svg{width:20px;height:20px}
.history-thumbnail{display:block;max-width:100%;width:auto;height:auto;max-height:64px;object-fit:contain;border-radius:4px}
.history-thumbnail.icon{max-height:32px}
.history-playlist .msg-audio-btn{width:32px;height:32px}
.history-playlist .msg-audio-btn svg{width:22px;height:22px}
.history-progress{width:min(360px,calc(100% - 40px));border:0;border-radius:18px;padding:24px;
  text-align:center;background:Canvas;color:CanvasText;box-shadow:0 24px 60px #0004}
.history-progress::backdrop{background:#0008}
.history-progress .status-icon{width:52px;height:52px}
.history-progress h2{font-size:1.1rem;margin:12px 0 4px}
.history-progress p{margin:0;color:var(--history-muted)}
.history-page [hidden]{display:none}
@media(prefers-reduced-motion:reduce){.history-progress .md-spinner,.history-progress .md-spinner circle{animation:none}}

.history-filters-actions .btn-secondary{min-height:36px;box-sizing:border-box;cursor:pointer}
.history-page .history-search{background:var(--ops-accent);color:#fff;border-color:transparent}
.history-page .history-search:hover{background:var(--ops-accent-hover);color:#fff;border-color:transparent}
.history-columns{position:relative}
.history-columns summary{cursor:pointer;list-style:none}
.history-columns fieldset{position:absolute;z-index:5;top:calc(100% + 4px);right:0;min-width:180px;
  padding:10px;border:1px solid var(--history-border);border-radius:8px;background:var(--history-surface);
  box-shadow:0 4px 16px #0002}
.history-columns label{display:flex;align-items:center;gap:6px;padding:4px}
.history-columns input{accent-color:var(--ops-accent)}
.history-summary{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin:0 0 8px}
.history-summary h2{margin:0;font-size:1.05rem;font-weight:600}
.history-summary span{color:var(--history-muted);font-size:.9rem}
.history-results{overflow:auto}
.history-results .broadcast-head,.history-results .broadcast-row{display:grid;align-items:start;
  grid-template-columns:var(--history-columns);min-width:var(--history-width);box-sizing:border-box}
.history-results .broadcast-cell{white-space:pre-wrap}
.history-results .broadcast-cell[data-label="Broadcast"]{font-weight:600}
.history-results .broadcast-cell[data-label]::before{display:none}
.history-results .broadcast-row:nth-child(odd){background:var(--history-subtle)}
.history-full-text summary{cursor:pointer}
.history-markdown{white-space:normal}
.history-markdown > :first-child{margin-top:0}
.history-markdown > :last-child{margin-bottom:0}
.history-markdown img{max-width:100%;height:auto}
.history-nav{display:flex;align-items:center;justify-content:flex-start;gap:12px;flex-wrap:wrap;margin:12px 0;}
.history-nav a,.history-current{color:var(--ops-accent);}
.history-nav a:hover,.history-nav a:focus-visible{text-decoration:underline;}
.history-current{font-weight:700;}
.history-nav [aria-disabled=true]{opacity:.45;}
@media(max-width:767px){
  .history-query .query-text{flex-basis:100%}
  .history-query .query-date{flex:1 1 8rem}
  .history-columns fieldset{left:0;right:auto}
}
@media(prefers-color-scheme:dark){
  .history-page{--history-surface:#1E1E1E;--history-subtle:#242424;--history-border:#444;--history-muted:#BBB}
}
"""


def history_query_inputs(available_columns):
    text = request.args.get("text", "").strip()[:200]
    start_text = request.args.get("from", "")
    end_text = request.args.get("to", "")
    chosen = set(request.args.getlist("column"))
    columns = [key for key in available_columns if key in chosen] or list(available_columns)
    page = max(1, request.args.get("page", 1, type=int))
    limit_text = request.args.get("limit", str(DEFAULT_QUERY_LIMIT)).strip()
    results = ""
    limit = start = end = None
    try:
        limit = int(limit_text) if limit_text else None
        if limit is not None and limit < 1:
            raise ValueError
        if limit is not None:
            limit = min(limit, sys.maxsize)
    except ValueError:
        results = '<p role="alert">Enter a positive whole number for Query Limit, or leave it blank.</p>'
    try:
        start = date.fromisoformat(start_text) if start_text else None
        end = date.fromisoformat(end_text) if end_text else None
        if start and end and start > end:
            raise ValueError
    except ValueError:
        results += '<p role="alert">Enter a valid date range. The start date must be on or before the end date.</p>'
    return text, start_text, end_text, start, end, columns, page, limit_text, limit, results


def page_count(count):
    return max(1, (count + PAGE_SIZE - 1) // PAGE_SIZE)


def checkbox_filter(label, name, values, selected, empty_label):
    choices = "".join(
        f'<label><input type="checkbox" name="{name}" value="{h(key)}"'
        f'{" checked" if key in selected else ""}> {h(value)}</label>'
        for key, value in values.items()
    )
    summary = f"{len(selected)} selected" if selected else empty_label
    return f"""<div class="query-select">
        <span class="history-filter-label">{label}</span>
        <details class="history-filter-picker" name="history-query-menu" data-empty-label="{empty_label}">
            <summary aria-label="{label}"><span data-filter-summary>{summary}</span>
                <i class="fa-solid fa-chevron-down" aria-hidden="true"></i>
            </summary>
            <div class="filter-options" role="group" aria-label="{label}">{choices}</div>
        </details>
    </div>"""


def render_history_table(records, columns, definitions, cell, title, plural):
    if not records:
        return f'<div class="broadcast-table"><p class="empty-state">No {h(plural)} found. Try changing the query.</p></div>'
    headers = "".join(f'<div role="columnheader">{h(definitions[key][0])}</div>' for key in columns)
    tracks = " ".join(f'minmax({definitions[key][1]}px,1fr)' for key in columns)
    width = sum(definitions[key][1] for key in columns) + 12 * (len(columns) - 1) + 28
    rows = []
    for record in records:
        row = "".join(
            f'<div class="broadcast-cell" role="cell" data-label="{h(definitions[key][0])}">{cell(record, key)}</div>'
            for key in columns
        )
        rows.append(f'<div class="broadcast-row" role="row">{row}</div>')
    return f"""<div class="broadcast-table history-results" role="table" aria-label="{h(title)}"
        style="--history-columns:{tracks};--history-width:{width}px">
        <div class="broadcast-head" role="row">{headers}</div>
        {''.join(rows)}
    </div>"""


def render_pagination(page, pages, params, *, path, position):
    def link(number, text, label):
        url = path + "?" + urlencode([*params, ("page", number)])
        return f'<a href="{h(url)}" aria-label="{label}">{text}</a>'

    previous = link(page - 1, "&lt;", "Previous page") if page > 1 else '<span aria-disabled="true">&lt;</span>'
    following = link(page + 1, "&gt;", "Next page") if page < pages else '<span aria-disabled="true">&gt;</span>'
    first = max(1, min(page - 2, pages - 4))
    numbers = sorted({1, pages, *range(first, min(first + 5, pages + 1))})
    links = []
    for index, number in enumerate(numbers):
        if index and number - numbers[index - 1] > 1:
            links.append('<span aria-hidden="true">…</span>')
        links.append(
            f'<strong class="history-current" aria-current="page">{number}</strong>'
            if page == number else link(number, number, f"Page {number}")
        )
    return f'<nav class="history-nav" aria-label="History pages ({h(position)})">{previous}{"".join(links)}{following}</nav>'


def render_history_results(table, page, count, displayed, params, *, path, singular, plural):
    first = (page - 1) * PAGE_SIZE + 1
    shown = f"{first:,}–{first + displayed - 1:,} of {count:,}" if displayed else "0"
    noun = singular if count == 1 else plural
    summary = f'<div class="history-summary"><h2>Results</h2><span>{shown} {h(noun)}</span></div>'
    pages = page_count(count)
    if pages == 1:
        return summary + table
    return (
        summary + render_pagination(page, pages, params, path=path, position="top")
        + table + render_pagination(page, pages, params, path=path, position="bottom")
    )


def render_history_page(title, path, placeholder, search_label, filename, filters, definitions, columns,
                        text, start_text, end_text, limit_text, results):
    options = "".join(
        f'<label><input type="checkbox" name="column" value="{key}"{" checked" if key in columns else ""}> {label}</label>'
        for key, (label, _width) in definitions.items()
    )
    return f"""<section class="history-page" aria-label="{h(title)}">
<form class="history-query" method="get" action="{h(path)}">
    <input type="hidden" name="query" value="1">
    <label class="query-text">Filter Text
        <input type="search" name="text" value="{h(text)}" maxlength="200" placeholder="{h(placeholder)}">
    </label>
    {filters}
    <label class="query-date">Date from
        <input type="date" name="from" value="{h(start_text)}">
    </label>
    <label class="query-date">Date to
        <input type="date" name="to" value="{h(end_text)}">
    </label>
    <label class="query-limit">Query Limit
        <input type="number" name="limit" value="{h(limit_text)}" min="1" step="1" placeholder="All matches">
    </label>
    <details class="history-columns" name="history-query-menu">
        <summary class="history-columns-toggle" aria-label="Choose columns" title="Choose columns">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true">
                <path d="M3 6h18M6 12h12M10 18h4"/>
            </svg>
        </summary>
        <fieldset aria-label="Visible columns">{options}</fieldset>
    </details>
    <div class="history-filters-actions">
        <button type="submit" class="btn-secondary history-search"><i class="fa-solid fa-magnifying-glass" aria-hidden="true"></i> Search</button>
        <button type="submit" name="format" value="pdf" class="btn-secondary"><i class="fa-solid fa-file-pdf" aria-hidden="true"></i> Generate PDF Report</button>
    </div>
</form>
<p id="history-report-error" role="alert" hidden>Unable to generate the PDF report.</p>
<p id="review-audio-status" role="status" hidden>Audio playback is unavailable.</p>
{results}
<dialog class="history-progress" id="history-progress" aria-label="{h(title)} progress" data-search-label="{h(search_label)}" data-report-filename="{h(filename)}">
    {ICON_SPINNER}
    <h2>{h(search_label)}</h2>
    <p>This may take awhile</p>
</dialog>
</section>"""
