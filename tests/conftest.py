"""Shared pytest fixtures for axt.

Importable as `axt` from anywhere in tests/ thanks to pyproject's
`py-modules = ["axt"]` once `pip install -e .` runs; for local CI runs
without an install we also prepend the repo dir to sys.path here.
"""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

import pytest

# Allow `import axt` without an editable install in the worktree.
_HERE = Path(__file__).resolve().parent.parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))


@pytest.fixture(autouse=True)
def _no_device_ssh(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never SSH to a real machine: a Devices-table code path reached through
    a real config would otherwise ask every configured device. Tests that
    exercise the fetch itself use the original captured at import time,
    with `subprocess.run` stubbed."""
    import axt.core

    def _offline(device, **kw):
        return axt.core.DeviceSessions(name=device.name, status="unreachable", error="test")
    monkeypatch.setattr("axt.core.fetch_remote_session_ids", _offline)


@pytest.fixture(autouse=True)
def _no_async_update_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neutralize the Upd-column background check for every test.

    `render_extensions_tab` kicks `_kick_update_check`, whose worker would
    otherwise git-fetch the user's real marketplaces and touch the real
    update-status cache. Tests that exercise the kick/worker re-patch these
    seams themselves (or call the original captured at import time).
    """
    monkeypatch.setattr("axt.tui.tabs._kick_update_check",
                        lambda state, force=False: None)
    monkeypatch.setattr("axt.tui.tabs.load_cached_update_statuses",
                        lambda: ([], None))
    monkeypatch.setattr("axt.tui.tabs.save_cached_update_statuses",
                        lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _isolate_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run every test from a tmp dir.

    Several TUI/CLI code paths treat `Path.cwd()` as the project dir
    (vault link/sync, `.axt-profile.json` writes). Without this, tests
    that exercise them leave symlinks and profile files in the repo root
    (git-ignored, so the leak is silent). Tests that need a specific cwd
    still call `monkeypatch.chdir(...)` themselves, which overrides this.
    """
    monkeypatch.chdir(tmp_path)


@pytest.fixture(autouse=True)
def _isolate_axt_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Point axt's own config/cache dir at a tmp dir for every test, and wait
    for axt's background workers before the patches are undone.

    The Vault tab kicks a daemon scan thread (`axt-vault-scan`) on entry and
    at launch. Its worker writes `<AXT_CONFIG_DIR>/cache/vault-scan-index.json`
    when it finishes — after a fast test has already torn down, so it wrote
    the developer's real `~/.config/axt` cache (once with an empty index).
    Joining here, before monkeypatch restores the module globals, keeps
    every write inside this test's tmp dir. Tests that need a specific dir
    still patch `axt.AXT_CONFIG_DIR` themselves, which overrides this.
    """
    cfg = tmp_path / "axt-config"
    monkeypatch.setattr("axt.AXT_CONFIG_DIR", cfg)
    monkeypatch.setattr("axt.AXT_CONFIG_PATH", cfg / "config.json")
    monkeypatch.setattr("axt.CACHE_DIR_FOR_USAGE", cfg / "cache")
    yield
    for t in threading.enumerate():
        if t.name.startswith("axt-") and t is not threading.current_thread():
            t.join(timeout=30)


@pytest.fixture
def tmp_settings(tmp_path: Path) -> Path:
    """Path to an empty settings.json under a tmp dir (file does NOT exist yet)."""
    return tmp_path / "settings.json"


@pytest.fixture
def seeded_settings(tmp_path: Path) -> Path:
    """settings.json pre-seeded with one of each known key."""
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps(
            {
                "enabledPlugins": {"alpha": True, "beta": False},
                "favoritePlugins": {"alpha": True},
                "markedForUpdate": {"beta": True},
                "extraKnownMarketplaces": {
                    "custom": {"source": {"source": "github", "repo": "org/custom"}},
                },
                "otherKey": "preserved",
            },
            indent=2,
        )
        + "\n"
    )
    return path


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Strip env vars that influence path resolution so tests aren't host-coupled."""
    for var in (
        "CLAUDE_CONFIG_DIR",
        "XDG_CONFIG_HOME",
        "APPDATA",
    ):
        monkeypatch.delenv(var, raising=False)
