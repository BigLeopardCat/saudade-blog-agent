"""ADR-0041 S4 PostgreSQL-native incremental hybrid RAG package."""

from agent.v2.rag.chunking import ArticleChunk, build_lexical_tokens, chunk_article
from agent.v2.rag.indexer import EmbedFn, IncrementalRagIndexer, SyncSummary
from agent.v2.rag.store import ChunkHit, ChunkStore, InMemoryChunkStore, PostgresChunkStore

__all__ = [
    "ArticleChunk",
    "ChunkHit",
    "ChunkStore",
    "EmbedFn",
    "InMemoryChunkStore",
    "IncrementalRagIndexer",
    "PostgresChunkStore",
    "SyncSummary",
    "build_lexical_tokens",
    "chunk_article",
]
