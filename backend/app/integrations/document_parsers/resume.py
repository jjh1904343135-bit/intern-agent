from __future__ import annotations

import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol


class _LangChainDocument(Protocol):
    page_content: str
    metadata: dict[str, Any]


class DocumentLoaderUnavailable(RuntimeError):
    """Raised when optional LangChain loader dependencies are not installed."""


class DocumentLoaderError(RuntimeError):
    """Raised when a LangChain loader exists but cannot parse the file."""


@dataclass(frozen=True)
class LoadedDocumentText:
    text: str
    loader: str
    metadata: dict[str, Any]


LANGCHAIN_DOCUMENT_EXTENSIONS = {".pdf", ".docx", ".txt", ".md", ".markdown", ".html", ".htm"}


def load_resume_text_with_langchain(file_name: str, file_bytes: bytes) -> LoadedDocumentText:
    return load_document_text_with_langchain(file_name=file_name, file_bytes=file_bytes)


def load_document_text_with_langchain(file_name: str, file_bytes: bytes) -> LoadedDocumentText:
    """Load a local file with LangChain document loaders.

    The adapter hides temp-file paths and loader-specific metadata so the rest of
    the application can keep using plain text contracts.
    """

    suffix = Path(file_name).suffix.lower()
    if suffix not in LANGCHAIN_DOCUMENT_EXTENSIONS:
        raise DocumentLoaderError(f"LangChain loader does not support document file type: {suffix}")

    with tempfile.TemporaryDirectory(prefix="resume-loader-") as temp_dir:
        temp_path = Path(temp_dir) / f"resume{suffix}"
        temp_path.write_bytes(file_bytes)
        loader_name, loader = _build_loader(suffix=suffix, temp_path=temp_path)
        try:
            documents = loader.load()
        except Exception as exc:  # pragma: no cover - loader internals vary by dependency version.
            raise DocumentLoaderError(f"{loader_name} failed: {exc}") from exc

    return LoadedDocumentText(
        text=_documents_to_text(documents),
        loader=loader_name,
        metadata={
            "source_file": Path(file_name).name,
            "extension": suffix,
            "document_count": len(documents),
        },
    )


def _build_loader(*, suffix: str, temp_path: Path) -> tuple[str, Any]:
    try:
        if suffix == ".pdf":
            from langchain_community.document_loaders import PyPDFLoader

            return "langchain_community.PyPDFLoader", PyPDFLoader(str(temp_path))
        if suffix == ".docx":
            from langchain_community.document_loaders import Docx2txtLoader

            return "langchain_community.Docx2txtLoader", Docx2txtLoader(str(temp_path))
        if suffix in {".html", ".htm"}:
            from langchain_community.document_loaders import BSHTMLLoader

            return "langchain_community.BSHTMLLoader", BSHTMLLoader(str(temp_path))
        if suffix in {".txt", ".md", ".markdown"}:
            from langchain_community.document_loaders import TextLoader

            return "langchain_community.TextLoader", TextLoader(
                str(temp_path),
                encoding="utf-8",
                autodetect_encoding=True,
            )
    except ImportError as exc:
        raise DocumentLoaderUnavailable(f"LangChain document loader dependency missing: {exc}") from exc

    raise DocumentLoaderError(f"LangChain loader does not support resume file type: {suffix}")


def _documents_to_text(documents: list[_LangChainDocument]) -> str:
    parts = [str(document.page_content or "").strip() for document in documents]
    return "\n\n".join(part for part in parts if part)
