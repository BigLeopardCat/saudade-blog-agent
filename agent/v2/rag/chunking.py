"""Markdown heading-aware chunking with bilingual lexical tokens (ADR-0041 S4)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from agent.v2.rag.tokenization import tokenize

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")


@dataclass(frozen=True)
class ArticleChunk:
    """Single searchable chunk stored in `article_chunk`."""

    article_id: int
    chunk_no: int
    title: str
    heading_path: tuple[str, ...]
    content: str
    lexical_tokens: str
    title_tokens: str = ""
    article_version: int = 1
    embedding: list[float] | None = None


def _split_sections(markdown: str) -> list[tuple[tuple[str, ...], str]]:
    """Split markdown into `(heading_path, section_text)` without breaking fenced code blocks."""
    stack: list[tuple[int, str]] = []
    sections: list[tuple[tuple[str, ...], str]] = []
    buf: list[str] = []
    in_fence = False

    def _flush() -> None:
        text = "\n".join(buf).strip()
        buf.clear()
        if text:
            sections.append((tuple(h for _, h in stack), text))

    for line in markdown.splitlines():
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            buf.append(line)
            continue
        if not in_fence:
            match = _HEADING_RE.match(line.strip())
            if match:
                _flush()
                level = len(match.group(1))
                heading = match.group(2).strip()
                while stack and stack[-1][0] >= level:
                    stack.pop()
                stack.append((level, heading))
                continue
        buf.append(line)
    _flush()
    return sections


def _slice_text(text: str, *, max_chars: int, overlap: int) -> list[str]:
    if len(text) <= max_chars:
        return [text]
    chunks: list[str] = []
    start = 0
    step = max(1, max_chars - max(0, overlap))
    while start < len(text):
        end = min(len(text), start + max_chars)
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= len(text):
            break
        start += step
    return chunks


def build_title_tokens(
    *,
    title: str,
    heading_path: Sequence[str],
    tags: Sequence[str],
    category: str,
) -> str:
    """Pre-tokenize high-signal metadata fields for weight-'A' Postgres tsvector boost."""
    parts = [title, category, " ".join(tags), " ".join(heading_path)]
    merged = "\n".join(p.strip() for p in parts if p and p.strip())
    return " ".join(tokenize(merged))


def build_lexical_tokens(
    *,
    title: str,
    heading_path: Sequence[str],
    tags: Sequence[str],
    category: str,
    content: str,
) -> str:
    """Pre-tokenize bilingual Chinese+English text for Postgres `to_tsvector('simple', ...)`."""
    parts = [title, category, " ".join(tags), " ".join(heading_path), content]
    merged = "\n".join(p.strip() for p in parts if p and p.strip())
    return " ".join(tokenize(merged))


def chunk_article(
    *,
    article_id: int,
    title: str,
    content: str,
    summary: str = "",
    tags: Sequence[str] = (),
    category: str = "",
    version: int = 1,
    max_chars: int = 900,
    overlap: int = 120,
) -> list[ArticleChunk]:
    """Produce ordered heading-aware chunks for one article."""
    body = content.strip() or summary.strip() or title.strip()
    sections = _split_sections(body) or [((), body)]
    result: list[ArticleChunk] = []
    chunk_no = 0
    for heading_path, sec_text in sections:
        t_tokens = build_title_tokens(
            title=title,
            heading_path=heading_path,
            tags=tags,
            category=category,
        )
        for piece in _slice_text(sec_text, max_chars=max_chars, overlap=overlap):
            tokens = build_lexical_tokens(
                title=title,
                heading_path=heading_path,
                tags=tags,
                category=category,
                content=piece,
            )
            result.append(
                ArticleChunk(
                    article_id=article_id,
                    chunk_no=chunk_no,
                    title=title,
                    heading_path=heading_path,
                    content=piece,
                    lexical_tokens=tokens,
                    title_tokens=t_tokens,
                    article_version=version,
                )
            )
            chunk_no += 1
    return result
