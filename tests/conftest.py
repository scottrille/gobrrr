import pytest

from gobrrr.config import paths


@pytest.fixture
def var(tmp_path, monkeypatch):
    """Point every path at a temporary directory."""
    monkeypatch.setenv("GOBRRR_VAR", str(tmp_path / "var"))
    monkeypatch.setenv("GOBRRR_SEED", str(tmp_path / "seed"))
    return paths()
