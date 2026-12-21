"""Unit tests for the container scheduler readiness marker."""

from __future__ import annotations

from pathlib import Path

from agent.scheduling.readiness import healthy, ready


def test_readiness_lifecycle(tmp_path: Path) -> None:
    marker = tmp_path / "scheduler.ready"
    assert healthy(marker) is False

    with ready(marker):
        assert marker.exists()
        assert healthy(marker) is True

    assert not marker.exists()
    assert healthy(marker) is False


def test_readiness_noop_when_disabled() -> None:
    with ready(None):
        pass


def test_readiness_rejects_world_readable_or_symlink(tmp_path: Path) -> None:
    marker = tmp_path / "bad.ready"
    marker.write_text("1", encoding="ascii")
    marker.chmod(0o644)
    assert healthy(marker) is False

    link = tmp_path / "link.ready"
    link.symlink_to(marker)
    assert healthy(link) is False
