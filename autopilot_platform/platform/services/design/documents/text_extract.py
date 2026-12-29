"""Design document services."""
from __future__ import annotations
import io
import json
import logging
from pathlib import Path
from autopilot_platform.platform.core.settings import design_uploads_root
logger = logging.getLogger(__name__)
ALLOWED_DOC_EXT = {'.txt', '.md', '.csv', '.json', '.yaml', '.yml', '.docx', '.pdf', '.xlsx'}
MAX_EXTRACT_CHARS = 500_000
MAX_PDF_PAGES = 200
MAX_XLSX_ROWS = 10_000
MAX_DOCX_BLOCKS = 20_000


def _append_bounded(parts: list[str], text: str, state: list[int], max_chars: int = MAX_EXTRACT_CHARS) -> bool:
    """追加片段并限制总字符数；达到上限后返回 False。"""
    if not text:
        return True
    remain = max_chars - state[0]
    if remain <= 0:
        return False
    if len(text) > remain:
        parts.append(text[:remain])
        state[0] = max_chars
        return False
    parts.append(text)
    state[0] += len(text) + 1
    return state[0] < max_chars


def uploads_root() -> Path:
    return design_uploads_root()

def extract_text_from_bytes(filename: str, data: bytes) -> str:
    ext = Path(filename or '').suffix.lower()
    if ext == '.xls':
        raise ValueError('仅支持 .xlsx 格式，请将旧版 .xls 另存为 .xlsx')
    if ext not in ALLOWED_DOC_EXT:
        raise ValueError(f"不支持的文件类型: {ext or '(无扩展名)'}")
    if ext in {'.txt', '.md', '.csv', '.yaml', '.yml'}:
        return data.decode('utf-8', errors='ignore')[:MAX_EXTRACT_CHARS]
    if ext == '.json':
        try:
            obj = json.loads(data.decode('utf-8', errors='ignore'))
            return json.dumps(obj, ensure_ascii=False, indent=2)[:MAX_EXTRACT_CHARS]
        except json.JSONDecodeError:
            return data.decode('utf-8', errors='ignore')[:MAX_EXTRACT_CHARS]
    if ext == '.docx':
        try:
            from docx import Document  # 延迟：可选 extra
            doc = Document(io.BytesIO(data))
            docx_parts: list[str] = []
            char_state = [0]
            block_count = 0
            for p in doc.paragraphs:
                if block_count >= MAX_DOCX_BLOCKS:
                    break
                block_count += 1
                t = (p.text or '').strip()
                if t and not _append_bounded(docx_parts, t, char_state):
                    break
            if char_state[0] < MAX_EXTRACT_CHARS and block_count < MAX_DOCX_BLOCKS:
                for table in doc.tables:
                    if char_state[0] >= MAX_EXTRACT_CHARS or block_count >= MAX_DOCX_BLOCKS:
                        break
                    for row in table.rows:
                        if block_count >= MAX_DOCX_BLOCKS:
                            break
                        block_count += 1
                        cells = [(c.text or '').strip() for c in row.cells]
                        cells = [c for c in cells if c]
                        if cells and not _append_bounded(docx_parts, ' | '.join(cells), char_state):
                            break
            return '\n'.join(docx_parts)
        except ImportError as exc:
            raise ValueError('解析 docx 需要安装 python-docx') from exc
    if ext == '.pdf':
        try:
            from PyPDF2 import PdfReader  # 延迟：可选 extra
            reader = PdfReader(io.BytesIO(data))
            pdf_parts: list[str] = []
            char_state = [0]
            for page_idx, page in enumerate(reader.pages):
                if page_idx >= MAX_PDF_PAGES:
                    break
                t = (page.extract_text() or '').strip()
                if t and not _append_bounded(pdf_parts, t, char_state):
                    break
            return '\n'.join(pdf_parts)
        except ImportError as exc:
            raise ValueError('解析 pdf 需要安装 PyPDF2') from exc
    if ext == '.xlsx':
        try:
            from openpyxl import load_workbook  # 延迟：可选 extra
            wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            try:
                xls_parts: list[str] = []
                char_state = [0]
                row_count = 0
                for sheet in wb.worksheets:
                    if char_state[0] >= MAX_EXTRACT_CHARS or row_count >= MAX_XLSX_ROWS:
                        break
                    if not _append_bounded(xls_parts, f'# {sheet.title}', char_state):
                        break
                    for row in sheet.iter_rows(values_only=True):
                        if row_count >= MAX_XLSX_ROWS:
                            break
                        row_count += 1
                        cells = [str(c).strip() for c in row if c is not None and str(c).strip()]
                        if cells and not _append_bounded(xls_parts, ' | '.join(cells), char_state):
                            break
                return '\n'.join(xls_parts)
            finally:
                wb.close()
        except ImportError as exc:
            raise ValueError('解析 xlsx 需要安装 openpyxl') from exc
        except Exception as exc:
            raise ValueError(f'Excel 无法解析: {exc}') from exc
    return data.decode('utf-8', errors='ignore')[:MAX_EXTRACT_CHARS]
