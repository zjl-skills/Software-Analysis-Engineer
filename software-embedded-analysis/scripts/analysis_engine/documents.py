"""以可定位的文本片段读取代码和工程资料。"""

import importlib
import importlib.util
import io
import itertools
import logging
import shutil
import zipfile
from pathlib import PurePosixPath

from .project import AnalysisError, MAX_DOCUMENT_BYTES, MAX_TEXT_BYTES, read_source


PARSERS = {".pdf": "pypdf", ".docx": "docx", ".xlsx": "openpyxl", ".pptx": "pptx"}
LEGACY = {".doc", ".xls", ".ppt"}
IMAGES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}
MAX_SEGMENT_CHARS = 4_000
MAX_WINDOW = 100
MAX_POSITION = 20_000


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
    except (LookupError, UnicodeError) as exc:
        raise AnalysisError("无法解码文本，请确认格式或通过 --encoding 指定编码") from exc
    if "\0" in text:
        raise AnalysisError("输入包含 NUL，无法作为工程文本读取")
    for number, line in enumerate(io.StringIO(text, newline=None), 1):
        yield f"line:{number}", line.removesuffix("\n")


def pdf_segments(parser, data):
    reader = parser.PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        raise AnalysisError("加密 PDF 需提供已解密的授权副本")
    for number, page in enumerate(reader.pages, 1):
        yield f"page:{number}", page.extract_text() or ""


def word_segments(parser, data):
    document = parser.Document(io.BytesIO(data))
    for number, paragraph in enumerate(document.paragraphs, 1):
        yield f"paragraph:{number}", paragraph.text
    for table_number, table in enumerate(document.tables, 1):
        for row_number, row in enumerate(table.rows, 1):
            yield f"table:{table_number}/row:{row_number}", " | ".join(cell.text for cell in row.cells)


def excel_segments(parser, data):
    workbook = parser.load_workbook(io.BytesIO(data), read_only=True, data_only=False)
    try:
        for sheet in workbook.worksheets:
            for number, row in enumerate(sheet.iter_rows(max_col=min(sheet.max_column or 256, 256), values_only=True), 1):
                cells = [f"{parser.utils.get_column_letter(col)}={value}" for col, value in enumerate(row, 1)
                         if value is not None]
                yield f"sheet:{sheet.title}/row:{number}", " | ".join(cells)
    finally:
        workbook.close()


def slide_segments(parser, data):
    presentation = parser.Presentation(io.BytesIO(data))
    for number, slide in enumerate(presentation.slides, 1):
        lines = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                lines.append(shape.text)
            if shape.has_table:
                lines.extend(" | ".join(cell.text for cell in row.cells) for row in shape.table.rows)
        yield f"slide:{number}", "\n".join(lines)


READERS = {
    ".pdf": pdf_segments, ".docx": word_segments, ".xlsx": excel_segments, ".pptx": slide_segments,
}


class ParserMessages(logging.Handler):
    """将解析器警告留在读取记录中，避免打断 JSON 输出。"""

    def __init__(self, notes):
        super().__init__(logging.WARNING)
        self.notes = notes

    def emit(self, record):
        if len(self.notes) < 10:
            self.notes.append(f"解析器提示：{record.getMessage()[:240]}")


def document_segments(path, suffix, data, notes):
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
                if sum(info.file_size for info in members) > 96 * 1024 * 1024 or len(members) > 10_000:
                    raise AnalysisError("Office 容器超过展开大小或成员数量上限")
        yield from READERS[suffix](importlib.import_module(module), data)
    except AnalysisError:
        raise
    except Exception as exc:
        # 第三方解析器没有统一的异常接口。
        raise AnalysisError(f"无法解析 {path}（{type(exc).__name__}）：{exc}") from exc
    finally:
        logger.removeHandler(handler)
        logger.propagate = propagate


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
    if suffix in READERS and encoding is not None:
        raise AnalysisError("--encoding 仅用于纯文本及代码")

    data, digest = read_source(root, path, input_limit(path))
    notes = []
    segments = document_segments(path, suffix, data, notes) if suffix in READERS else text_segments(data, encoding)
    try:
        rows = list(itertools.islice(segments, start - 1, end + 1))
    finally:
        segments.close()
    has_more = len(rows) > end - start + 1
    if has_more:
        rows.pop()

    if not rows:
        notes.append("指定窗口没有资料片段")
    elif not any(value.strip() for _, value in rows):
        notes.append("指定窗口没有可引用文本。扫描页或图像内容需要 OCR 或人工核验")
    if suffix == ".xlsx":
        notes.append("Excel 读取每行前 256 列，公式保留为文本，未经计算")
    if suffix in {".docx", ".pptx"}:
        notes.append("V1 读取正文和表格，图片、嵌入对象和备注需另行核验")
    if any(len(value) > MAX_SEGMENT_CHARS for _, value in rows):
        notes.append(f"至少一个片段截取前 {MAX_SEGMENT_CHARS} 个字符")
    return {
        "path": path, "sha256": digest, "has_more": has_more, "notes": notes,
        "segments": [
            {"locator": locator, "text": value[:MAX_SEGMENT_CHARS]}
            for locator, value in rows
        ],
    }
