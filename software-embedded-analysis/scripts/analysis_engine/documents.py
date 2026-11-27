"""以可定位的文本片段读取代码和工程资料。"""

import importlib
import importlib.util
import io
import itertools
import logging
import os
import shutil
import zipfile
from contextlib import contextmanager
from pathlib import PurePosixPath

from .project import AnalysisError, MAX_DOCUMENT_BYTES, MAX_TEXT_BYTES, read_source


PARSERS = {".pdf": "pypdf", ".docx": "docx", ".xlsx": "openpyxl", ".pptx": "pptx"}
LEGACY = {".doc", ".xls", ".ppt"}
IMAGES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}
OCR_TEXT = {".txt", ".md", ".csv"}
MAX_SEGMENT_CHARS = 4_000
MAX_WINDOW = 100
MAX_POSITION = 20_000
MAX_OFFICE_EXPANDED = 96 * 1024 * 1024
MAX_PDF_PAGE_BYTES = 16 * 1024 * 1024
MAX_PDF_WINDOW_BYTES = 64 * 1024 * 1024


def tool_inventory():
    return {
        "python_modules": {name: importlib.util.find_spec(name) is not None for name in PARSERS.values()},
        "commands": {
            name: shutil.which(name) for name in
            ("rg", "grep", "ctags", "git", "make", "cmake", "clang", "clangd", "clang-tidy",
             "tree-sitter", "cppcheck", "codeql", "semgrep", "gdb", "objdump", "readelf", "nm",
             "openocd", "JLinkExe", "pandoc", "pdftotext", "tesseract", "soffice", "mmdc",
             "plantuml", "dot")
        },
    }


def input_limit(path):
    return MAX_DOCUMENT_BYTES if PurePosixPath(path).suffix.casefold() in PARSERS else MAX_TEXT_BYTES


def text_segments(data, encoding):
    if encoding is None:
        encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    try:
        text = data.decode(encoding)
        text.encode("utf-8")
    except (LookupError, UnicodeError) as exc:
        raise AnalysisError("无法解码文本，请确认格式或通过 --encoding 指定编码") from exc
    if "\0" in text:
        raise AnalysisError("输入包含 NUL，无法作为工程文本读取")
    for number, line in enumerate(io.StringIO(text, newline=None), 1):
        yield f"line:{number}", line.removesuffix("\n")


def pdf_window(parser, data, start, end, notes):
    reader = parser.PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        raise AnalysisError("加密 PDF 需提供已解密的授权副本")
    page_count = len(reader.pages)
    rows, skipped, blank = [], [], []
    total_bytes = 0
    for number in range(start, min(end, page_count) + 1):
        page = reader.pages[number - 1]
        contents = page.get_contents()
        size = len(contents.get_data()) if contents is not None else 0
        if size > MAX_PDF_PAGE_BYTES or total_bytes + size > MAX_PDF_WINDOW_BYTES:
            skipped.append(number)
            rows.append((f"page:{number}", ""))
            continue
        total_bytes += size
        text = page.extract_text() or ""
        if not text.strip():
            blank.append(number)
        rows.append((f"page:{number}", text[:MAX_SEGMENT_CHARS + 1]))
    if blank:
        notes.append(f"PDF 物理页缺少文本层或可提取文字：{', '.join(map(str, blank))}")
    if skipped:
        notes.append(f"PDF 物理页超过单页或本窗口内容流预算：{', '.join(map(str, skipped))}")
    return rows, end < page_count


def limited_join(parts, separator):
    available = MAX_SEGMENT_CHARS + 1
    pieces = []
    for index, part in enumerate(parts):
        if index:
            delimiter = separator[:available]
            pieces.append(delimiter)
            available -= len(delimiter)
        piece = part[:available]
        pieces.append(piece)
        available -= len(piece)
        if not available:
            break
    return "".join(pieces)


def ordered_word_blocks(container):
    if hasattr(container, "iter_inner_content"):
        yield from container.iter_inner_content()
        return
    # python-docx 早期 1.1 版本用顶层 XML 顺序合并公开的两类对象。
    blocks = {item._element: item for item in (*container.paragraphs, *container.tables)}
    if blocks:
        for element in next(iter(blocks)).getparent():
            if element in blocks:
                yield blocks[element]


def word_blocks(parser, container, prefix=""):
    paragraph = table = 0
    for block in ordered_word_blocks(container):
        if isinstance(block, parser.table.Table):
            table += 1
            for row_number, row in enumerate(block.rows, 1):
                yield f"{prefix}table:{table}/row:{row_number}", limited_join((cell.text for cell in row.cells), " | ")
        else:
            paragraph += 1
            yield f"{prefix}paragraph:{paragraph}", block.text


def word_segments(parser, data):
    document = parser.Document(io.BytesIO(data))
    yield from word_blocks(parser, document)
    for number, section in enumerate(document.sections, 1):
        for kind in ("header", "footer"):
            for variant, prefix in (("default", ""), ("first", "first_page_"), ("even", "even_page_")):
                story = getattr(section, prefix + kind)
                if not story.is_linked_to_previous:
                    yield from word_blocks(parser, story, f"section:{number}/{kind}:{variant}/")


def excel_segments(parser, data):
    workbook = parser.load_workbook(io.BytesIO(data), read_only=True, data_only=False, keep_links=False)
    try:
        for sheet in workbook.worksheets:
            for number, row in enumerate(sheet.iter_rows(max_col=min(sheet.max_column or 256, 256), values_only=True), 1):
                cells = (f"{parser.utils.get_column_letter(col)}={value}" for col, value in enumerate(row, 1)
                         if value is not None)
                yield f"sheet:{sheet.title}/row:{number}", limited_join(cells, " | ")
    finally:
        workbook.close()


def shape_text(shapes, group_type):
    pending = [iter(shapes)]
    while pending:
        shape = next(pending[-1], None)
        if shape is None:
            pending.pop()
        elif shape.shape_type == group_type:
            pending.append(iter(shape.shapes))
        elif shape.has_text_frame:
            yield shape.text
        elif shape.has_table:
            for row in shape.table.rows:
                yield limited_join((cell.text for cell in row.cells), " | ")


def slide_segments(parser, data):
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    presentation = parser.Presentation(io.BytesIO(data))
    slides = presentation.slides
    for number, slide in enumerate(slides, 1):
        yield f"slide:{number}", limited_join(shape_text(slide.shapes, MSO_SHAPE_TYPE.GROUP), "\n")
    for number, slide in enumerate(slides, 1):
        if slide.has_notes_slide:
            frame = slide.notes_slide.notes_text_frame
            if frame is not None and frame.text.strip():
                yield f"slide:{number}/notes", frame.text


READERS = {
    ".docx": word_segments, ".xlsx": excel_segments, ".pptx": slide_segments,
}


class ParserMessages(logging.Handler):
    """将解析器警告留在读取记录中，避免打断 JSON 输出。"""

    def __init__(self, notes):
        super().__init__(logging.WARNING)
        self.notes = notes

    def emit(self, record):
        if len(self.notes) < 10:
            self.notes.append(f"解析器提示：{record.getMessage()[:240]}")


def prepare_excel_mime_types(notes):
    if os.name != "nt":
        return
    import mimetypes

    try:
        mimetypes.MimeTypes()
    except PermissionError:
        # CPython 已标记初始化尝试。独立 MIME 表随后仍可从内置映射构建。
        mimetypes.MimeTypes()
        notes.append("Windows 系统 MIME 配置不可读，XLSX 使用 Python 内置 MIME 类型。")


@contextmanager
def document_parser(path, suffix, data, notes):
    module = PARSERS[suffix]
    if importlib.util.find_spec(module) is None:
        raise AnalysisError(f"{path} 需要当前 Python 环境中的 {module}。可使用已配备解析器的环境或授权转换副本")
    logger = logging.getLogger(module)
    handler = ParserMessages(notes)
    propagate = logger.propagate
    logger.propagate = False
    logger.addHandler(handler)
    try:
        if suffix != ".pdf":
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                members = archive.infolist()
                if sum(info.file_size for info in members) > MAX_OFFICE_EXPANDED or len(members) > 10_000:
                    raise AnalysisError("Office 容器超过展开大小或成员数量上限")
                if len({item.filename for item in members}) != len(members):
                    raise AnalysisError("Office 容器存在重复成员，无法确定资料版本")
                if any("/embeddings/" in item.filename.casefold() for item in members):
                    notes.append("Office 容器含嵌入对象，当前仅读取可定位正文。")
        if suffix == ".xlsx":
            prepare_excel_mime_types(notes)
        yield importlib.import_module(module)
    except AnalysisError:
        raise
    except Exception as exc:
        # 第三方解析器没有统一的异常接口。
        raise AnalysisError(f"无法解析 {path}（{type(exc).__name__}）：{exc}") from exc
    finally:
        logger.removeHandler(handler)
        logger.propagate = propagate


def window(segments, start, end):
    try:
        rows = [(locator, value[:MAX_SEGMENT_CHARS + 1])
                for locator, value in itertools.islice(segments, start - 1, end)]
        return rows, next(segments, None) is not None
    finally:
        segments.close()


def read_window(root, path, start, end, encoding=None):
    if not 1 <= start <= end <= MAX_POSITION or end - start + 1 > MAX_WINDOW:
        raise AnalysisError(f"读取区间应在 1..{MAX_POSITION}，单次最多 {MAX_WINDOW} 个片段")
    suffix = PurePosixPath(path).suffix.casefold()
    if suffix in LEGACY:
        converter = shutil.which("soffice")
        detail = f"检测到 {converter}" if converter else "当前 PATH 未检测到 LibreOffice"
        raise AnalysisError(f"旧式 Office 格式需先转换为对应 OOXML 格式。{detail}，可提交授权转换后的副本")
    if suffix in IMAGES:
        ocr = shutil.which("tesseract")
        detail = f"检测到 {ocr}" if ocr else "当前 PATH 未检测到 Tesseract"
        raise AnalysisError(f"图片没有可直接引用的文本。{detail}，可提供带原页定位的 OCR 文本")
    if suffix in PARSERS and encoding is not None:
        raise AnalysisError("--encoding 仅用于纯文本及代码")

    data, digest = read_source(root, path, input_limit(path))
    notes = []
    if suffix in PARSERS:
        with document_parser(path, suffix, data, notes) as parser:
            if suffix == ".pdf":
                rows, has_more = pdf_window(parser, data, start, end, notes)
            else:
                rows, has_more = window(READERS[suffix](parser, data), start, end)
    else:
        rows, has_more = window(text_segments(data, encoding), start, end)

    if not rows:
        notes.append("指定窗口没有资料片段")
    elif not any(value.strip() for _, value in rows):
        notes.append("指定窗口没有可引用文本。扫描页或图像内容需要 OCR 或人工核验")
    if suffix == ".xlsx":
        notes.append("Excel 读取每行前 256 列，公式保留为文本，未经计算")
    if suffix == ".docx":
        notes.append("Word 定位基于文档结构，页眉页脚按定义节列出，印刷页需人工核对。")
    if any(len(value) > MAX_SEGMENT_CHARS for _, value in rows):
        notes.append(f"至少一个片段截取前 {MAX_SEGMENT_CHARS} 个字符")
    return {
        "path": path, "sha256": digest, "has_more": has_more, "notes": notes,
        "segments": [
            {"locator": locator, "text": value[:MAX_SEGMENT_CHARS]}
            for locator, value in rows
        ],
    }
