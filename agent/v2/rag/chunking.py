"""Markdown heading- & boundary-aware chunking with contextual embedding headers."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from agent.v2.rag.tokenization import tokenize

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？；.!?\n])\s*")

# Sized to fit local bge-small-zh-v1.5 (512-token ctx) cleanly alongside the contextual
# header without silent tail truncation during vector embedding.
DEFAULT_CHUNK_MAX_CHARS = 420
DEFAULT_CHUNK_OVERLAP = 80
DEFAULT_EMBED_MAX_CHARS = 460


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
    category_id: int | None = None
    category: str = ""
    tags: tuple[str, ...] = ()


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


def _split_blocks(text: str) -> list[str]:
    """Split section text into logical paragraph / fenced-code blocks."""
    blocks: list[str] = []
    buf: list[str] = []
    in_fence = False

    def _flush() -> None:
        piece = "\n".join(buf).strip()
        buf.clear()
        if piece:
            blocks.append(piece)

    for line in text.splitlines():
        if _FENCE_RE.match(line):
            if not in_fence:
                _flush()
                in_fence = True
                buf.append(line)
            else:
                buf.append(line)
                in_fence = False
                _flush()
            continue
        if not in_fence and not line.strip():
            _flush()
            continue
        buf.append(line)
    _flush()
    return blocks


def _hard_slice(text: str, *, max_chars: int, overlap: int) -> list[str]:
    chunks: list[str] = []
    start = 0
    step = max(1, max_chars - max(0, min(overlap, max_chars - 1)))
    while start < len(text):
        end = min(len(text), start + max_chars)
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= len(text):
            break
        start += step
    return chunks


def _split_oversized_block(block: str, *, max_chars: int, overlap: int) -> list[str]:
    """Split a single oversized paragraph/code block at line or sentence boundaries."""
    if len(block) <= max_chars:
        return [block]
    is_fenced = bool(_FENCE_RE.match(block))
    units = block.splitlines() if is_fenced else [
        seg.strip() for seg in _SENTENCE_SPLIT_RE.split(block) if seg.strip()
    ]
    if len(units) <= 1:
        return _hard_slice(block, max_chars=max_chars, overlap=overlap)
    sep = "\n" if is_fenced else " "
    out: list[str] = []
    cur = ""
    for unit in units:
        if len(unit) > max_chars:
            if cur:
                out.append(cur)
                cur = ""
            out.extend(_hard_slice(unit, max_chars=max_chars, overlap=overlap))
            continue
        candidate = f"{cur}{sep}{unit}" if cur else unit
        if len(candidate) <= max_chars:
            cur = candidate
        else:
            if cur:
                out.append(cur)
            cur = unit
    if cur:
        out.append(cur)
    return out


def _tail_overlap(prev: str, overlap: int) -> str:
    if overlap <= 0 or not prev:
        return ""
    if len(prev) <= overlap:
        return prev
    tail = prev[-overlap:]
    # Prefer starting overlap on a clean newline or sentence/space boundary.
    for sep in ("\n", "。", "！", "？", ". ", " "):
        idx = tail.find(sep)
        if 0 <= idx < len(tail) - 12:
            candidate = tail[idx + len(sep) :].strip()
            if candidate:
                return candidate
    return tail.strip()


def _slice_text(text: str, *, max_chars: int, overlap: int) -> list[str]:
    """Slice text along paragraph, code-fence, and sentence boundaries with tail overlap."""
    if len(text) <= max_chars:
        return [text]
    atomic_blocks: list[str] = []
    for block in _split_blocks(text):
        atomic_blocks.extend(_split_oversized_block(block, max_chars=max_chars, overlap=overlap))

    chunks: list[str] = []
    cur_parts: list[str] = []
    cur_len = 0

    for block in atomic_blocks:
        sep_len = 2 if cur_parts else 0
        if cur_parts and cur_len + sep_len + len(block) > max_chars:
            finished = "\n\n".join(cur_parts).strip()
            if finished:
                chunks.append(finished)
            carry = _tail_overlap(finished, overlap)
            if carry and len(carry) + 2 + len(block) <= max_chars:
                cur_parts = [carry, block]
                cur_len = len(carry) + 2 + len(block)
            else:
                cur_parts = [block]
                cur_len = len(block)
        else:
            cur_parts.append(block)
            cur_len += sep_len + len(block)

    if cur_parts:
        finished = "\n\n".join(cur_parts).strip()
        if finished:
            chunks.append(finished)
    return chunks


def build_embedding_text(
    chunk: ArticleChunk,
    *,
    max_chars: int = DEFAULT_EMBED_MAX_CHARS,
) -> str:
    """Format chunk text with a bounded contextual header (title, heading path, category, tags).

    Keeps the combined string within `max_chars` so 512-token local embedders encode the full
    chunk body without silently dropping the tail.
    """
    meta_parts: list[str] = []
    title = chunk.title.strip()
    if title:
        meta_parts.append(title[:60])
    if chunk.heading_path:
        path = " > ".join(h.strip() for h in chunk.heading_path[-2:] if h.strip())
        if path:
            meta_parts.append(path[:50])
    if chunk.category.strip():
        meta_parts.append(chunk.category.strip()[:20])
    if chunk.tags:
        tag_str = ",".join(t.strip() for t in chunk.tags[:4] if t.strip())
        if tag_str:
            meta_parts.append(tag_str[:40])
    header = " | ".join(meta_parts)[:110]
    body = chunk.content.strip()
    if not header:
        return body[:max_chars]
    remaining = max(60, max_chars - len(header) - 1)
    return f"{header}\n{body[:remaining]}"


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
    category_id: int | None = None,
    version: int = 1,
    max_chars: int = DEFAULT_CHUNK_MAX_CHARS,
    overlap: int = DEFAULT_CHUNK_OVERLAP,
) -> list[ArticleChunk]:
    """Produce ordered heading- & boundary-aware chunks for one article."""
    body = content.strip() or summary.strip() or title.strip()
    clean_tags = tuple(str(t).strip() for t in tags if str(t).strip())
    clean_cat = category.strip()
    sections = _split_sections(body) or [((), body)]
    result: list[ArticleChunk] = []
    chunk_no = 0
    for heading_path, sec_text in sections:
        t_tokens = build_title_tokens(
            title=title,
            heading_path=heading_path,
            tags=clean_tags,
            category=clean_cat,
        )
        for piece in _slice_text(sec_text, max_chars=max_chars, overlap=overlap):
            tokens = build_lexical_tokens(
                title=title,
                heading_path=heading_path,
                tags=clean_tags,
                category=clean_cat,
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
                    category_id=category_id,
                    category=clean_cat,
                    tags=clean_tags,
                )
            )
            chunk_no += 1
    return result
