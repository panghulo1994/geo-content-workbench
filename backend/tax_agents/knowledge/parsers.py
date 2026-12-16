"""本地知识库文件解析器。"""

import os
from typing import Optional


def read_text_file(file_path: str) -> str:
    with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
        return f.read()


def read_markdown(file_path: str) -> str:
    return read_text_file(file_path)


def read_docx(file_path: str) -> str:
    from docx import Document
    doc = Document(file_path)
    paragraphs = []
    for para in doc.paragraphs:
        if para.text.strip():
            paragraphs.append(para.text)
    for table in doc.tables:
        for row in table.rows:
            row_text = ' | '.join(cell.text.strip() for cell in row.cells)
            if row_text.strip():
                paragraphs.append(row_text)
    return '\n\n'.join(paragraphs)


def read_pdf(file_path: str) -> str:
    import pdfplumber
    texts = []
    with pdfplumber.open(file_path) as pdf:
        for page in pdf.pages:
            text = page.extract_text()
            if text:
                texts.append(text)
    return '\n\n'.join(texts)


def read_excel(file_path: str) -> str:
    import pandas as pd
    sheets = pd.read_excel(file_path, sheet_name=None)
    results = []
    for sheet_name, df in sheets.items():
        results.append(f"## Sheet: {sheet_name}\n")
        results.append(df.to_markdown(index=False))
    return '\n\n'.join(results)


PARSERS = {
    '.md': read_markdown,
    '.txt': read_text_file,
    '.docx': read_docx,
    '.pdf': read_pdf,
    '.xlsx': read_excel,
    '.xls': read_excel,
}


def parse_file(file_path: str) -> Optional[str]:
    ext = os.path.splitext(file_path)[1].lower()
    parser = PARSERS.get(ext)
    if not parser:
        return None
    try:
        return parser(file_path)
    except Exception as exc:
        raise ValueError(f"文件解析失败（{ext}）") from exc


def get_supported_extensions():
    return list(PARSERS.keys())
