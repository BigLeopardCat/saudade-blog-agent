"""Document aggregation shared by lexical and vector retrieval."""

from __future__ import annotations

import math
from functools import lru_cache

from rag.sections import PARSER_VERSION
from rag.tokenization import analyzed, tokenize

EXCERPT_CHARS = 240
MATCH_FIELDS = ("title", "heading", "body")
MAX_MATCHES_PER_DOCUMENT = 8


def source_excerpt(match: dict) -> dict | None:
    """Accept only bounded source text with coordinates inside its own locator."""
    excerpt = match.get("excerpt")
    if not isinstance(excerpt, dict) or not isinstance(excerpt.get("text"), str):
        return None
    low, high, start, end = (match.get("offset"), match.get("end"),
                             excerpt.get("offset"), excerpt.get("end"))
    if (type(low) is not int or type(high) is not int
            or type(start) is not int or type(end) is not int):
        return None
    if (not 0 <= low <= start < end <= high
            or end - start != len(excerpt["text"]) or end - start > EXCERPT_CHARS):
        return None
    return excerpt


@lru_cache(maxsize=2048)
def _chunk_term_index(
    title: str,
    heading: str,
    body: str,
) -> tuple[frozenset[str], frozenset[str], dict[str, int]]:
    title_terms = frozenset(tokenize(title))
    heading_terms = frozenset(tokenize(heading))
    body_first_pos: dict[str, int] = {}
    for term, start, _ in analyzed(body):
        prev = body_first_pos.get(term)
        if prev is None or start < prev:
            body_first_pos[term] = start
    return title_terms, heading_terms, body_first_pos


def _annotate(chunk: dict, match: dict, score: float, retriever: str, query_terms) -> None:
    text, prefix = chunk.get("text"), chunk.get("prefix_chars", 0)
    if (not isinstance(text, str) or type(prefix) is not int or not 0 <= prefix <= len(text)
            or type(match.get("offset")) is not int or type(match.get("end")) is not int
            or match["offset"] < 0 or match["end"] - match["offset"] != len(text) - prefix):
        return
    body = text[prefix:]
    terms = set(query_terms)
    title_terms, heading_terms, body_first_pos = _chunk_term_index(
        str(chunk.get("title", ""))[:400], text[:prefix], body
    )
    matched = {
        "title": terms.intersection(title_terms),
        "heading": terms.intersection(heading_terms),
        "body": terms.intersection(body_first_pos),
    }
    match["matched_fields"] = [field for field in MATCH_FIELDS if matched[field]]
    match["retrieval_scores"] = {retriever: float(score)}
    path = chunk.get("section_path")
    if isinstance(path, list) and path and all(isinstance(item, str) for item in path):
        match["section_path"] = list(path)
    positions = [body_first_pos[term] for term in matched["body"]]
    start = max(0, min(positions, default=0) - EXCERPT_CHARS // 3)
    snippet = body[start:start + EXCERPT_CHARS]
    if snippet:
        match["excerpt"] = {"text": snippet, "offset": match["offset"] + start,
                            "end": match["offset"] + start + len(snippet)}


def merge_match(target: dict, incoming: dict) -> None:
    """Combine evidence for one source location without rescaling retrieval scores."""
    left_path, right_path = target.get("section_path"), incoming.get("section_path")
    if left_path and right_path and left_path != right_path:
        raise ValueError("Cannot fuse conflicting section paths")
    if right_path and not left_path:
        target["section_path"] = list(right_path)
    left, right = source_excerpt(target), source_excerpt(incoming)
    if (left and right and (left["offset"], left["end"]) == (right["offset"], right["end"])
            and left["text"] != right["text"]):
        raise ValueError("Cannot fuse conflicting source excerpts")
    if right and not left:
        target["excerpt"] = dict(right)
    scores = {name: value for row in (target, incoming)
              for name, value in (row.get("retrieval_scores") or {}).items()
              if name in {"bm25", "vector"}
              and type(value) in (int, float) and math.isfinite(value)}
    if scores:
        target["retrieval_scores"] = scores
    fields = [name for name in MATCH_FIELDS if any(
        name in (row.get("matched_fields") or []) for row in (target, incoming))]
    if fields:
        target["matched_fields"] = fields


def documents(chunks: list[dict], scores: dict[int, float], revision: str, *,
              retriever: str = "bm25", query_terms=(), limit: int | None = None,
              include_excerpts: bool = True) -> list[dict]:
    by_doc: dict[tuple[str, int], dict] = {}
    for i, score in sorted(scores.items(), key=lambda item: -item[1]):
        chunk = chunks[i]
        identity = (chunk["type"], chunk["id"])
        row = by_doc.get(identity)
        if row is None:
            row = {
                "type": chunk["type"],
                "id": chunk["id"],
                "title": chunk["title"],
                "score": score,
                "corpus_revision": revision,
                "content_revision": chunk.get("revision"),
                "section_schema": PARSER_VERSION,
                "document_revision": chunk.get("reading_revision", chunk.get("revision")),
                "sections": [],
                "section_ids": [],
                "matches": [],
            }
            by_doc[identity] = row
        section_id = chunk.get("section_id", chunk["section"])
        position = (section_id, chunk.get("start", 0), chunk.get("end"))
        if (len(row["matches"]) >= MAX_MATCHES_PER_DOCUMENT or any(
                (match["section_id"], match["offset"], match["end"]) == position
                for match in row["matches"])):
            continue
        match = {
            "chunk_id": chunk.get("chunk_id"),
            "section_id": section_id,
            "offset": chunk.get("start", 0),
            "end": chunk.get("end"),
        }
        if include_excerpts:
            _annotate(chunk, match, score, retriever, query_terms)
        # Repeated title/heading matches add no new local evidence within a section.
        if (retriever == "bm25" and query_terms
                and section_id in row["section_ids"] and "matched_fields" in match
                and "body" not in match["matched_fields"]):
            continue
        if section_id not in row["section_ids"]:
            row["section_ids"].append(section_id)
            row["sections"].append(chunk["section"])
        row["matches"].append(match)
    ranked = sorted(by_doc.values(), key=lambda row: -row["score"])
    if limit is not None:
        ranked = ranked[:max(1, limit)]
    return ranked
