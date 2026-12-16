"""Build a new vector index without deleting the previously readable generation."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from uuid import uuid4


from tax_agents.model_settings import _path_lock
from . import config as cfg
from .embeddings import HashEmbeddings
from tax_agents.data_paths import resolve_chroma_dir, resolve_docs_dir


def active_db_dir(profile_id: str | None = None) -> Path:
    base = Path(resolve_chroma_dir(profile_id)).resolve()
    pointer = base.with_name(base.name + ".active.json")
    try:
        name = json.loads(pointer.read_text(encoding="utf-8"))["directory"]
    except FileNotFoundError:
        return base
    if not isinstance(name, str) or Path(name).name != name or not name.startswith(base.name + ".generation-"):
        raise ValueError("知识索引指针无效")
    selected = base.parent / name
    if selected.is_symlink() or getattr(selected, "is_junction", lambda: False)() or not selected.is_dir():
        raise ValueError("知识索引代不可读")
    return selected


def build_vector_db(profile_id: str | None = None):
    base = Path(resolve_chroma_dir(profile_id)).resolve()
    docs_dir = resolve_docs_dir(profile_id)
    base.parent.mkdir(parents=True, exist_ok=True)
    with _path_lock(base):
        # Removing the last document must stop serving old vectors even when
        # optional vector dependencies are absent. Keep the old generation.
        docs, chunks = [], []
        if any(Path(docs_dir).rglob("*.md")):
            from langchain_community.document_loaders import DirectoryLoader, TextLoader
            from langchain_text_splitters import MarkdownTextSplitter
            from langchain_community.vectorstores import Chroma
            loader = DirectoryLoader(str(docs_dir), glob="**/*.md", loader_cls=TextLoader,
                loader_kwargs={"encoding": "utf-8"})
            docs = loader.load()
            chunks = MarkdownTextSplitter(chunk_size=800, chunk_overlap=150).split_documents(docs)
        generation = base.with_name(base.name + ".generation-" + uuid4().hex)
        generation.mkdir(exist_ok=False)
        # Failed generations are retained for diagnosis; no previous index is removed.
        if chunks:
            vectorstore = Chroma.from_documents(chunks, HashEmbeddings(), persist_directory=str(generation))
            if vectorstore._collection.count() != len(chunks):
                raise RuntimeError("新知识索引条目数校验失败")
        pointer = base.with_name(base.name + ".active.json")
        fd, temporary = tempfile.mkstemp(prefix=".index-pointer-", dir=base.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"directory": generation.name}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, pointer)
        finally:
            # Preserve any failed temporary pointer for diagnosis.
            pass
        return {"chunks": len(chunks), "documents": len(docs), "generation": generation.name}
