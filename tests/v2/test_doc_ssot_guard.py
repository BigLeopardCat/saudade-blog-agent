"""Lightweight documentation SSOT & drift guards (prevents cross-repo doc rot)."""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_all_adr_files_are_indexed_in_adr_readme() -> None:
    adr_dir = REPO_ROOT / "docs" / "adr"
    readme = (adr_dir / "README.md").read_text(encoding="utf-8")
    adr_files = sorted(p.name for p in adr_dir.glob("adr-*.md"))
    assert adr_files, "Expected at least one ADR file in docs/adr/"
    missing = [name for name in adr_files if name not in readme]
    assert not missing, f"ADRs missing from docs/adr/README.md: {missing}"


def test_active_v2_docs_do_not_reference_retired_legacy_endpoints() -> None:
    retired_markers = (
        "/api/v1/chat/stream",
        "/api/v1/chat/approval",
        "/api/protected/automation-results",
        "/api/protect/image-generation",
    )
    active_docs = (
        REPO_ROOT / "AGENTS.md",
        REPO_ROOT / "docs" / "README.md",
        REPO_ROOT / "docs" / "v2" / "api-v1-contract.md",
        REPO_ROOT / "docs" / "scheduling.md",
        REPO_ROOT / "docs" / "chat-stream-protocol.md",
        REPO_ROOT / "docs" / "wiki" / "Approvals-and-Recovery.md",
        REPO_ROOT / "docs" / "wiki" / "Background-Tasks.md",
    )
    for doc in active_docs:
        content = doc.read_text(encoding="utf-8")
        for marker in retired_markers:
            assert marker not in content, (
                f"Active SSOT doc {doc.relative_to(REPO_ROOT)} still references retired "
                f"endpoint {marker!r}"
            )


def test_agent_api_v1_contract_stays_thin_ssot_pointer() -> None:
    contract = (REPO_ROOT / "docs" / "v2" / "api-v1-contract.md").read_text(encoding="utf-8")
    assert "Saudade-Blog/blob/main/docs/v2-api-contract.md" in contract
    assert "route-inventory.txt" in contract
    assert len(contract.splitlines()) <= 35, (
        "docs/v2/api-v1-contract.md should stay a thin pointer to Saudade-Blog SSOT, "
        "not duplicate full endpoint tables."
    )
