from __future__ import annotations

import pytest

from app.integrations.document_parsers.pdf import ResumeParseError, extract_resume_text


def test_extract_resume_text_rejects_too_short_text_file() -> None:
    with pytest.raises(ResumeParseError, match="too short"):
        extract_resume_text("empty_resume.txt", b"   \n\t  ")


def test_extract_resume_text_strips_html_tags() -> None:
    text = extract_resume_text(
        "backend_resume.html",
        b"<html><body><h1>Resume</h1><p>Python FastAPI SQL backend project</p></body></html>",
    )

    assert "Python FastAPI SQL backend project" in text
    assert "<p>" not in text
