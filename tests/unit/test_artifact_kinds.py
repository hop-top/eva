"""Artifact kinds: only kinds eva can write are declared and documented."""
from pathlib import Path
from typing import get_args

from core.models import ArtifactKind

DOC = Path(__file__).resolve().parents[2] / "docs" / "observability-data-model.md"


def test_annotation_attachment_kind_removed():
    assert "annotation_attachment" not in get_args(ArtifactKind)
    assert "annotation_attachment" not in DOC.read_text()
