from datetime import datetime
from functools import lru_cache
from io import BytesIO
import os
from pathlib import Path
import shutil
import subprocess
from socket import gethostname
from urllib.parse import unquote, urlsplit
from xml.sax.saxutils import escape

from broadcasts import image_web_url, message_markdown_tokens, read_message_image
from srv.web.app import ASSET_DIR, WEB_STATIC_DIR, asset_path, locale_datetime_text, truthy


def report_logo(settings):
    if not truthy(settings.get("use_logo_in_sidebar", "1")):
        return None
    logo = str(settings.get("sidebar_logo_light") or "/assets/OPENPAGINGSERVER-768x576-LIGHTMODE.png")
    if image_web_url(logo):
        image = read_message_image(logo, asset_path)
        return image[0] if image else None
    try:
        path = unquote(urlsplit(logo).path)
        if path.startswith("/assets/file/"):
            candidate = asset_path(path.removeprefix("/assets/file/"))
            root = ASSET_DIR.resolve()
        elif path.startswith("/assets/"):
            root = WEB_STATIC_DIR.resolve()
            candidate = root / path.removeprefix("/assets/")
        elif not any(char in path for char in "/\\:"):
            candidate = asset_path(path)
            root = ASSET_DIR.resolve()
        else:
            return None
        candidate = candidate.resolve()
        if root in candidate.parents and candidate.is_file():
            with candidate.open("rb") as handle:
                data = handle.read(8_000_001)
            if len(data) <= 8_000_000:
                return data
    except (OSError, ValueError):
        pass
    return None


def report_thumbnail(data):
    from PIL import Image as RasterImage

    try:
        with RasterImage.open(BytesIO(data)) as source:
            source.thumbnail((240, 160), RasterImage.Resampling.LANCZOS)
            mode = "RGBA" if "A" in source.getbands() or "transparency" in source.info else "RGB"
            image = source.convert(mode)
            output = BytesIO()
            image.save(output, format="PNG")
            return output.getvalue()
    except (OSError, ValueError, RasterImage.DecompressionBombError):
        return None


def report_time(value):
    if not isinstance(value, datetime):
        try:
            value = datetime.fromisoformat(str(value or ""))
        except ValueError:
            return ""
    local = value.astimezone()
    return f"{locale_datetime_text(local)} {local:%Z}"


def fontconfig_faces():
    executable = shutil.which("fc-match")
    if not executable:
        return
    for family in ("Tahoma", "DejaVu Sans", "Liberation Sans", "Noto Sans"):
        paths = []
        for style in ("Regular", "Bold", "Italic", "Bold Italic"):
            try:
                match = subprocess.run(
                    [executable, "--format=%{family}\t%{file}", f"{family}:style={style}"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=2, check=True,
                )
            except (OSError, subprocess.SubprocessError):
                break
            names, _, path = match.stdout.strip().partition("\t")
            paths.append(Path(path) if path and family.casefold() in {
                name.strip().casefold() for name in names.split(",")
            } else None)
        if len(paths) == 4 and paths[0]:
            yield paths


@lru_cache(maxsize=1)
def report_fonts():
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont, TTFError

    windows = os.environ.get("WINDIR")
    windows_fonts = Path(windows) / "Fonts" if windows else None
    if windows_fonts:
        default_faces = (windows_fonts / "tahoma.ttf", windows_fonts / "tahomabd.ttf", windows_fonts / "ariali.ttf", windows_fonts / "arialbi.ttf")
    else:
        default_faces = (None, None, None, None)
    dejavu = Path("/usr/share/fonts/truetype/dejavu")
    linux_faces = (dejavu / "DejaVuSans.ttf", dejavu / "DejaVuSans-Bold.ttf", dejavu / "DejaVuSans-Oblique.ttf", dejavu / "DejaVuSans-BoldOblique.ttf")

    def install(faces):
        names = []
        for path, name in zip(faces, ("HistoryRegular", "HistoryBold", "HistoryItalic", "HistoryBoldItalic")):
            if path and path.is_file() and path.suffix.lower() in {".ttf", ".ttc"}:
                try:
                    pdfmetrics.registerFont(TTFont(name, str(path)))
                    names.append(name)
                    continue
                except (OSError, ValueError, TTFError):
                    pass
            if not names:
                return None
            names.append(names[0])
        return tuple(names)

    installed = install(default_faces)
    if installed:
        return installed
    for faces in fontconfig_faces():
        installed = install(faces)
        if installed:
            return installed
    return install(linux_faces) or ("Helvetica", "Helvetica-Bold", "Helvetica-Oblique", "Helvetica-BoldOblique")


class ReportMarkdown(str):
    """Message content that should be rendered as Markdown in a report cell."""


def markdown_paragraph(value):
    fragments = []
    lists = []
    links = []
    inline_tags = {
        "strong_open": "<b>", "strong_close": "</b>", "em_open": "<i>", "em_close": "</i>",
        "s_open": "<strike>", "s_close": "</strike>",
        "softbreak": "<br/>", "hardbreak": "<br/>",
    }

    def render(tokens):
        for token in tokens:
            kind = token.type
            if kind == "inline":
                render(token.children or [])
            elif kind in inline_tags:
                fragments.append(inline_tags[kind])
            elif kind in {"text", "text_special"}:
                fragments.append(escape(token.content))
            elif kind in {"code_inline", "code_block", "fence"}:
                content = escape(token.content.rstrip("\n")).replace("\n", "<br/>")
                fragments.append(f'<font name="Courier">{content}</font>')
                if kind != "code_inline":
                    fragments.append("<br/>")
            elif kind == "heading_open":
                size = 13 - min(int(token.tag[1:]), 5)
                fragments.append(f'<font size="{size}"><b>')
            elif kind == "heading_close":
                fragments.append("</b></font><br/>")
            elif kind == "paragraph_close":
                fragments.append("<br/>")
            elif kind in {"ordered_list_open", "bullet_list_open"}:
                lists.append(int(token.attrGet("start") or 1) if kind == "ordered_list_open" else None)
            elif kind in {"ordered_list_close", "bullet_list_close"}:
                lists.pop()
            elif kind == "list_item_open" and lists:
                counter = lists[-1]
                fragments.append("&#160;" * (2 * (len(lists) - 1)))
                fragments.append("&#8226; " if counter is None else f"{counter}. ")
                if counter is not None:
                    lists[-1] += 1
            elif kind == "blockquote_open":
                fragments.append("&#8250; ")
            elif kind == "hr":
                fragments.append("&#8212;<br/>")
            elif kind == "image":
                fragments.append(escape(token.content or "Image"))
            elif kind == "link_open":
                href = token.attrGet("href") or ""
                safe = href.partition(":")[0].lower() in {"http", "https", "mailto"}
                links.append(safe)
                if safe:
                    encoded_href = escape(href, {'"': "&quot;"})
                    fragments.append(f'<a href="{encoded_href}" color="#234F82"><u>')
            elif kind == "link_close" and links.pop():
                fragments.append("</u></a>")

    render(message_markdown_tokens(value))
    while fragments and fragments[-1] == "<br/>":
        fragments.pop()
    return "".join(fragments).removesuffix("<br/>")


def build_report(settings, columns, rows, first, last, *, filter_text="", requested_start=None, requested_end=None,
                 title="Broadcast History", record_names=("broadcast", "broadcasts")):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, letter
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.utils import ImageReader
    from reportlab.platypus import Image, LongTable, PageBreak, Paragraph, SimpleDocTemplate, Spacer, TableStyle

    class PagedHistoryTable(LongTable):
        def split(self, available_width, available_height):
            parts = super().split(available_width, available_height)
            if len(parts) < 2:
                return parts
            return [parts[0], PageBreak(), *parts[1:]]

    buffer = BytesIO()
    product = settings.get("product_name") or "Open Paging Server"
    title = f"{product} {title}"
    doc = SimpleDocTemplate(
        buffer, pagesize=landscape(letter) if len(columns) > 6 else letter, title=title,
        leftMargin=36, rightMargin=36, topMargin=34, bottomMargin=32,
    )
    from reportlab.pdfbase.pdfmetrics import registerFontFamily

    regular, bold, italic, bold_italic = report_fonts()
    registerFontFamily(regular, normal=regular, bold=bold, italic=italic, boldItalic=bold_italic)
    styles = getSampleStyleSheet()
    styles["Normal"].fontName = regular
    styles["Title"].fontName = bold
    styles["Italic"].fontName = italic
    section = ParagraphStyle("Section", parent=styles["Normal"], fontName=bold)
    styles["Title"].alignment = 0
    styles["Title"].fontSize = 19
    styles["Title"].leading = 23
    cell = ParagraphStyle("Cell", fontName=regular, fontSize=8.5, leading=11, autoLeading="max", textColor=colors.HexColor("#202124"))
    header = ParagraphStyle("Header", parent=cell, fontName=bold, textColor=colors.white)

    def paragraph(value, style):
        safe = escape(str(value or "")).replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br/>")
        return Paragraph(safe or " ", style)

    story = []
    logo = report_logo(settings)
    if logo:
        try:
            width, height = ImageReader(BytesIO(logo)).getSize()
            scale = min(126 / width, 55 / height)
            story.extend([Image(BytesIO(logo), width * scale, height * scale, hAlign="LEFT"), Spacer(1, 8)])
        except (OSError, ValueError, ZeroDivisionError):
            pass
    story.append(paragraph(title, styles["Title"]))
    count = len(rows)
    noun = record_names[0] if count == 1 else record_names[1]
    story.append(paragraph(
        f"Report generated {report_time(datetime.now())} from {count:,} {noun} on {gethostname()}",
        styles["Italic"],
    ))
    story.append(Spacer(1, 14))
    if filter_text.strip():
        story.extend([
            paragraph("Filter:", section),
            paragraph(filter_text, styles["Normal"]),
            Spacer(1, 8),
        ])
    if first and last:
        date_range = f"{report_time(first)} - {report_time(last)}"
    elif requested_start and requested_end:
        date_range = f"{requested_start:%b %d, %Y} - {requested_end:%b %d, %Y}"
    elif requested_start:
        date_range = f"From {requested_start:%b %d, %Y}"
    elif requested_end:
        date_range = f"Through {requested_end:%b %d, %Y}"
    else:
        date_range = ""
    if date_range:
        story.extend([paragraph("Date Range:", section), paragraph(date_range, styles["Normal"]), Spacer(1, 14)])
    if not rows:
        story.append(paragraph(f"No {record_names[1]} matched", styles["Normal"]))
    if rows:
        names, widths = zip(*columns)
        weights = sum(widths)
        column_widths = [doc.width * weight / weights for weight in widths]

        def table_cell(value, width):
            if isinstance(value, bytes):
                image_width, image_height = ImageReader(BytesIO(value)).getSize()
                scale = min((width - 12) / image_width, 48 / image_height, 1)
                return Image(BytesIO(value), image_width * scale, image_height * scale, hAlign="LEFT")
            if isinstance(value, ReportMarkdown):
                return Paragraph(markdown_paragraph(value) or " ", cell)
            return paragraph(value, cell)

        data = [[paragraph(name, header) for name in names]]
        data.extend([table_cell(value, width) for value, width in zip(row, column_widths)] for row in rows)
        table = PagedHistoryTable(
            data, colWidths=column_widths,
            repeatRows=1, splitInRow=1,
        )
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#303841")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F4F6F8")]),
            ("GRID", (0, 0), (-1, -1), .35, colors.HexColor("#CCD2D8")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 6),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ]))
        story.append(table)

    def footer(canvas, document):
        canvas.saveState()
        canvas.setFont(regular, 8)
        canvas.setFillColor(colors.HexColor("#5F6368"))
        canvas.drawRightString(document.pagesize[0] - document.rightMargin, 17, f"Page {document.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    buffer.seek(0)
    return buffer
