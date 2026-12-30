from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

CORE_ASSET_DIRS: tuple[str, ...] = (
    "_drafts",
    "custom_features",
    "directions",
)
CORE_ASSET_FILES: tuple[str, ...] = (
    "catalog.yaml",
)


def assert_isolated_path(path: Path | str, allowed_root: Path) -> Path:
    """Reject any path that resolves outside allowed_root (RealHomeInTests)."""
    candidate = Path(path).expanduser().resolve()
    root = allowed_root.resolve()
    if not candidate.is_relative_to(root):
        raise RuntimeError(f"RealHomeInTests: path escapes isolated test root: {candidate}")
    return candidate


def guard_quant_config(config_env: str | None, allowed_root: Path) -> None:
    """Reject QUANT_CONFIG values pointing outside allowed_root."""
    if not config_env:
        return
    assert_isolated_path(config_env, allowed_root)


def _walk_asset_dir(root: Path, base: Path, entries: list[tuple[str, bool, bool, int, int]]) -> None:
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if entry.name == ".gitkeep":
            continue
        st = entry.lstat()
        is_sym = entry.is_symlink()
        is_junc = entry.is_junction()
        rel = entry.relative_to(base).as_posix()
        entries.append((rel, is_sym, is_junc, st.st_size, st.st_mtime_ns))
        if entry.is_dir() and not is_sym and not is_junc:
            _walk_asset_dir(entry, base, entries)


def _snapshot_core_assets(repo_root: Path) -> dict[str, tuple[object, ...]]:
    """Read-only recursive metadata snapshot of strategy_search/ 4 core assets (no content reads)."""
    base = repo_root / "strategy_search"
    snap: dict[str, tuple[object, ...]] = {}
    for name in CORE_ASSET_DIRS:
        d = base / name
        if not d.exists() and not d.is_symlink() and not d.is_junction():
            snap[f"dir:{name}"] = (False,)
            continue
        if d.is_symlink() or d.is_junction():
            st = d.lstat()
            snap[f"dir:{name}"] = (True, d.is_symlink(), d.is_junction(), st.st_size, st.st_mtime_ns)
            continue
        entries: list[tuple[str, bool, bool, int, int]] = []
        _walk_asset_dir(d, d, entries)
        snap[f"dir:{name}"] = (True, tuple(entries))
    for name in CORE_ASSET_FILES:
        f = base / name
        if not f.exists() and not f.is_symlink() and not f.is_junction():
            snap[f"file:{name}"] = (False,)
            continue
        st = f.lstat()
        snap[f"file:{name}"] = (True, f.is_symlink(), f.is_junction(), st.st_size, st.st_mtime_ns)
    return snap


@pytest.fixture(scope="session", autouse=True)
def _real_home_and_asset_guard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Enforce QUANT_CONFIG isolation and verify strategy_search 4 core assets stay untouched."""
    base_tmp = tmp_path_factory.getbasetemp()
    guard_quant_config(os.environ.get("QUANT_CONFIG"), base_tmp)
    before = _snapshot_core_assets(REPO_ROOT)
    yield
    guard_quant_config(os.environ.get("QUANT_CONFIG"), base_tmp)
    after = _snapshot_core_assets(REPO_ROOT)
    assert after == before, "RealHomeInTests: strategy_search core assets changed during pytest session"
