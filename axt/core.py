#!/usr/bin/env python3
"""
axt — Agent eXtension Tool (Python edition) — core module

Domain layer for axt: paths, JSON I/O, settings, plugin/skill/MCP/hook/
command/agent management, vault, marketplace, usage parsing, pricing,
context analysis, project usage index.

v1.0.0 is Claude-only. The prior multi-platform line (Codex / Gemini /
Cursor) is retained as v0.2.0 for historical reference. See DESIGN.md
(architecture) and FEATURES.md (feature inventory) for the canonical
specification.

Phase-C package layout — this file (``axt/core.py``) holds Sections 1-9.
Sections 10 and 11-14 were extracted into sibling modules:

  Section 10  → axt/cli.py             (argparse subcommands)
  Section 11  → axt/tui/widgets.py     (TUI common helpers)
  Section 12  → axt/tui/widgets.py     (TUI common widgets)
  Section 13  → axt/tui/tabs.py        (TUI tabs)
  Section 14  → axt/tui/loop.py        (TUI main loop)
  Section 15  → axt/cli.py             (entry point — ``main``)

Section index (search by header in this file):
  Section 1: Constants & Paths
  Section 2: JSON I/O
  Section 3: Settings (single-scope read/write)
  Section 4: Plugin / Marketplace / Skill / MCP / Hooks / Commands / Agents
  Section 5: Vault
  Section 6: Usage Parsers (Claude)
  Section 7: Pricing & Cost
  Section 8: Context Analysis
  Section 9: Project Usage Index

Pure stdlib runtime — `pip install -e .` and `axt` should just work on
Python 3.9+ (macOS/Linux). Windows needs `windows-curses`.
"""

from __future__ import annotations

import json
import ntpath
import os
import stat
import sys
import tempfile
import threading
import uuid
from dataclasses import dataclass, field, replace as dc_replace
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Optional, Sequence, TypeVar

__version__ = "1.31.0"

T = TypeVar("T")


# ── Section 1: Constants & Paths ─────────────────────────────────────────────
#
# Mirrors src/core/paths.ts. Honors `CLAUDE_CONFIG_DIR` and the Windows
# %APPDATA% fallback for the axt user-config dir.

IS_WINDOWS = sys.platform == "win32"

HOME = Path.home()


def _env_dir(env_var: str, default: Path) -> Path:
    """Read a path env var; fall back to `default` when unset or empty."""
    value = os.environ.get(env_var)
    return Path(value) if value else default


CLAUDE_DIR: Path = _env_dir("CLAUDE_CONFIG_DIR", HOME / ".claude")


def _claude_config_file() -> Path:
    """Path to the main ``~/.claude.json`` config.

    Claude Code keeps user/project ``mcpServers``, ``disabledMcpServers``, etc.
    here (a file beside ``~/.claude/``). ``CLAUDE_CONFIG_DIR`` relocates it into
    that directory; otherwise it lives at ``~/.claude.json``.
    """
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    if override:
        return Path(override) / ".claude.json"
    return HOME / ".claude.json"


CLAUDE_CONFIG_FILE: Path = _claude_config_file()


@dataclass(frozen=True)
class Paths:
    """All filesystem locations axt reads or writes."""

    # Claude
    claude_dir: Path = CLAUDE_DIR
    claude_config: Path = CLAUDE_CONFIG_FILE
    settings: Path = CLAUDE_DIR / "settings.json"
    known_marketplaces: Path = CLAUDE_DIR / "plugins" / "known_marketplaces.json"
    installed_plugins: Path = CLAUDE_DIR / "plugins" / "installed_plugins.json"
    blocklist: Path = CLAUDE_DIR / "plugins" / "blocklist.json"
    plugin_cache: Path = CLAUDE_DIR / "plugins" / "cache"
    marketplaces: Path = CLAUDE_DIR / "plugins" / "marketplaces"
    skills: Path = CLAUDE_DIR / "skills"
    projects: Path = CLAUDE_DIR / "projects"
    stats_cache: Path = CLAUDE_DIR / "stats-cache.json"
    usage_snapshot: Path = CLAUDE_DIR / "usage-snapshot.json"

    # axt vault
    axt_dir: Path = HOME / ".axt"
    vault: Path = HOME / ".axt" / "vault"
    vault_skills: Path = HOME / ".axt" / "vault" / "skills"
    vault_commands: Path = HOME / ".axt" / "vault" / "commands"
    vault_agents: Path = HOME / ".axt" / "vault" / "agents"


# Module-level singleton; tests can monkeypatch individual attrs via
# `monkeypatch.setattr("axt.PATHS", custom_paths_obj)` if needed.
PATHS = Paths()


def _axt_config_dir() -> Path:
    """User-config dir for axt itself (~/.config/axt or %APPDATA%/axt)."""
    if IS_WINDOWS:
        base = os.environ.get("APPDATA") or str(HOME / "AppData" / "Roaming")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or str(HOME / ".config")
    return Path(base) / "axt"


AXT_CONFIG_DIR: Path = _axt_config_dir()
AXT_CONFIG_PATH: Path = AXT_CONFIG_DIR / "config.json"


def _onboarded_marker_path() -> Path:
    """Marker whose presence means the first-run welcome has been shown."""
    return AXT_CONFIG_DIR / "onboarded"


def is_first_run() -> bool:
    """True when axt has not yet shown its first-run welcome (marker absent).

    Delete `~/.config/axt/onboarded` (or the %APPDATA% equivalent) to see the
    welcome again.
    """
    return not _onboarded_marker_path().exists()


def mark_onboarded() -> None:
    """Record that the first-run welcome has been shown. Best-effort: a write
    failure (e.g. read-only config dir) is swallowed, since a repeating toast
    is harmless."""
    try:
        p = _onboarded_marker_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch(exist_ok=True)
    except OSError:
        pass


def project_settings_path(cwd: os.PathLike[str] | str | None = None) -> Path:
    """Return `<cwd>/.claude/settings.json` for project-scoped Claude settings."""
    base = Path(cwd) if cwd is not None else Path.cwd()
    return base / ".claude" / "settings.json"


# ── Section 2: JSON I/O ──────────────────────────────────────────────────────
#
# Mirror of src/core/json-io.ts:
#   - read_json(path, fallback=...) — returns parsed JSON, or `fallback` if
#     the file is missing. Raises `FileNotFoundError` only when no fallback
#     was provided.
#   - write_json_atomic(path, data) — writes via temp-file + rename, backs
#     up any existing file to `<path>.bak`, auto-creates parent dirs.
#
# Atomic write semantics matter: usage and settings files are concurrently
# read by Claude Code; a partial write must never be observable.


_MISSING = object()


def read_json(path: os.PathLike[str] | str, *, fallback: Any = _MISSING) -> Any:
    """Read a JSON file, degrading to `fallback` when it cannot be used.

    Passing a `fallback` says "if this file isn't usable, carry on with this
    instead" — and a half-written file is no more usable than a missing one.
    Only handling the missing case meant one truncated `settings.json` failed
    every unrelated command that happened to read it (`plugin list`,
    `skill list`, `market list` all died on the same parse error).

    Callers that then write the file back must not treat a corrupt read as an
    empty one — see `read_json_checked`.
    """
    p = Path(path)
    if not p.exists():
        if fallback is _MISSING:
            raise FileNotFoundError(f"File not found: {p}")
        return fallback
    try:
        with p.open("r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError, OSError, RecursionError):
        # RecursionError belongs here: `json.load` raises it (not a
        # JSONDecodeError) on deeply nested input, so a generated or hostile
        # settings file would otherwise take down every command that reads it.
        if fallback is _MISSING:
            raise
        return fallback


def read_json_checked(
    path: os.PathLike[str] | str, *, fallback: Any
) -> tuple[Any, bool]:
    """`read_json` plus whether the file was present-but-unparseable.

    Read-modify-write callers need this: rewriting a corrupt file from the
    fallback would replace whatever the user actually had with an empty
    document. They refuse instead.
    """
    p = Path(path)
    if not p.exists():
        return fallback, False
    try:
        with p.open("r", encoding="utf-8") as f:
            return json.load(f), False
    except (json.JSONDecodeError, UnicodeDecodeError, OSError):
        return fallback, True


class CorruptSettingsError(RuntimeError):
    """Raised when a settings file must be rewritten but cannot be parsed."""


def write_json_atomic(
    path: os.PathLike[str] | str,
    data: Any,
    *,
    compact: bool = False,
    backup: bool = True,
) -> None:
    """Atomically write `data` as JSON to `path`.

    Steps:
      1. mkdir -p parent
      2. cp existing file to `path.bak` (best-effort; skipped if `backup=False`)
      3. write to `<dir>/.tmp-<uuid>.json`
      4. os.replace tmp → path (atomic on POSIX and Windows)

    `compact=True` writes minified JSON (no indent, tight separators) — used
    for machine-only files like the usage cache where human readability is
    irrelevant and the ~24% whitespace overhead is pure waste.

    `backup=False` skips the pre-write copy to `path.bak`. The os.replace in
    step 4 already guarantees readers never see a partial write, so the backup
    only guards against bad *content*; for a regenerable cache that's pointless
    and just doubles the bytes written on every refresh.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)

    if backup and p.exists():
        try:
            backup = p.with_suffix(p.suffix + ".bak")
            backup.write_bytes(p.read_bytes())
            # The backup is a full second copy of the same content. Created
            # fresh it lands at the umask default, so a 0600 credential file
            # would leave a 0644 twin next to it.
            if not IS_WINDOWS:
                os.chmod(backup, stat.S_IMODE(p.stat().st_mode))
        except OSError:
            # Backup is best-effort; don't fail the write if it can't happen
            # (e.g. permission glitch on a network mount).
            pass

    tmp_name = f".tmp-{uuid.uuid4().hex}.json"
    tmp_path = p.parent / tmp_name
    dump_kwargs: dict[str, Any] = (
        {"separators": (",", ":")} if compact else {"indent": 2}
    )
    # A fresh tmp file gets default permissions; replacing an existing file
    # with it would silently widen a deliberately restrictive mode (e.g. a
    # 0600 `~/.claude.json` holding MCP credentials becoming world-readable).
    prior_mode = None
    if not IS_WINDOWS:
        try:
            prior_mode = stat.S_IMODE(p.stat().st_mode)
        except OSError:
            prior_mode = None
    try:
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, **dump_kwargs)
            f.write("\n")
        if prior_mode is not None:
            try:
                os.chmod(tmp_path, prior_mode)
            except OSError:
                pass
        os.replace(tmp_path, p)
    finally:
        # Cleanup the tmp file if rename didn't consume it (e.g. on error).
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


# ── Section 3: Settings (single-scope read/write) ────────────────────────────
#
# Mirror of src/core/settings.ts. Each helper operates on ONE settings file;
# multi-scope merge (global vs project vs local) is the caller's job — same
# as the TypeScript version. This matches Claude Code's own behavior where
# precedence is applied at read sites, not in a shared loader.
#
# Settings shape (only keys axt manipulates; other keys are preserved):
#   {
#     "enabledPlugins":         { "<plugin_id>": true|false, ... },
#     "favoritePlugins":        { "<plugin_id>": true, ... },   # missing == not favorite
#     "markedForUpdate":        { "<plugin_id>": true, ... },   # missing == not marked
#     "extraKnownMarketplaces": { "<name>": { "source": {...} }, ... },
#     ...
#   }


def read_json_dict(path: os.PathLike[str] | str) -> dict[str, Any]:
    """Read a JSON-object file, returning {} when missing or not a JSON object.

    Defensive: a non-object JSON value here is corruption. Treat as empty
    rather than crash; callers will overwrite on next write.
    """
    data = read_json(path, fallback={})
    return data if isinstance(data, dict) else {}


def _read_settings(settings_path: os.PathLike[str] | str) -> dict[str, Any]:
    """Read a settings.json file, returning {} when missing or malformed-empty."""
    return read_json_dict(settings_path)


def _read_settings_flag_map(
    settings_path: os.PathLike[str] | str, key: str
) -> dict[str, bool]:
    """Read a `{ id: bool }` bucket from settings, coercing values to bool."""
    bucket = _read_settings(settings_path).get(key)
    if not isinstance(bucket, dict):
        return {}
    return {k: bool(v) for k, v in bucket.items()}


def _read_settings_for_write(settings_path: os.PathLike[str] | str) -> dict[str, Any]:
    """Read settings for a read-modify-write cycle, refusing a corrupt file.

    Reads degrade to `{}` so listing keeps working, but writing that `{}` back
    would discard the user's real settings. Fail loudly instead and let them
    repair (or delete) the file.
    """
    data, corrupt = read_json_checked(settings_path, fallback={})
    if corrupt:
        raise CorruptSettingsError(
            f"{settings_path} is not valid JSON — refusing to overwrite it. "
            f"Fix or remove the file, then retry."
        )
    return data if isinstance(data, dict) else {}


def _set_settings_flag(
    settings_path: os.PathLike[str] | str, key: str, item_id: str, present: bool
) -> None:
    """Set (present=True) or remove (present=False) `item_id` in a flag bucket."""
    settings = _read_settings_for_write(settings_path)
    bucket = settings.get(key)
    if not isinstance(bucket, dict):
        bucket = settings[key] = {}
    if present:
        bucket[item_id] = True
    else:
        bucket.pop(item_id, None)
    write_json_atomic(settings_path, settings)


def project_local_settings_path(cwd: os.PathLike[str] | str | None = None) -> Path:
    """`<cwd>/.claude/settings.local.json` — the highest-precedence scope."""
    base = Path(cwd) if cwd is not None else Path.cwd()
    return base / ".claude" / "settings.local.json"


def resolve_plugin_enabled(
    plugin_id: str,
    *,
    user_settings: os.PathLike[str] | str,
    cwd: os.PathLike[str] | str | None = None,
) -> bool:
    """Is `plugin_id` active here, resolving local > project > user.

    Claude Code exposes three installation scopes (`claude plugin
    enable/disable --scope user|project|local`), and a per-project `disable`
    only means anything if the narrower scope *overrides* the wider one — under
    a logical OR it would be a no-op. So the nearest scope that states a value
    wins, and an absent value defers outward rather than counting as false.

    axt read this four different ways before: `plugin list` OR'd user and
    project, while the two readers whose answer has consequences — the MCP
    server list and the context analysis — looked only at user settings, so
    `plugin enable --scope project` wrote a value axt itself then ignored.
    """
    for path in (project_local_settings_path(cwd), project_settings_path(cwd),
                 Path(user_settings)):
        value = read_enabled_plugins(path).get(plugin_id)
        if value is not None:
            return bool(value)
    return False


def read_enabled_plugins(settings_path: os.PathLike[str] | str) -> dict[str, bool]:
    return _read_settings_flag_map(settings_path, "enabledPlugins")


def set_plugin_enabled(
    settings_path: os.PathLike[str] | str,
    plugin_id: str,
    enabled: bool,
) -> None:
    settings = _read_settings_for_write(settings_path)
    bucket = settings.get("enabledPlugins")
    if not isinstance(bucket, dict):
        # Real-world partial corruption: the key exists with the wrong type.
        # `setdefault(...)[id] = ...` raised TypeError on a list. Repair just
        # this bucket and leave every other key alone.
        bucket = settings["enabledPlugins"] = {}
    bucket[plugin_id] = bool(enabled)
    write_json_atomic(settings_path, settings)


def remove_plugin_from_settings(
    settings_path: os.PathLike[str] | str,
    plugin_id: str,
) -> None:
    settings = _read_settings_for_write(settings_path)
    enabled = settings.get("enabledPlugins")
    if isinstance(enabled, dict):
        enabled.pop(plugin_id, None)
    write_json_atomic(settings_path, settings)


def read_favorite_plugins(settings_path: os.PathLike[str] | str) -> dict[str, bool]:
    return _read_settings_flag_map(settings_path, "favoritePlugins")


def set_plugin_favorite(
    settings_path: os.PathLike[str] | str,
    plugin_id: str,
    favorite: bool,
) -> None:
    _set_settings_flag(settings_path, "favoritePlugins", plugin_id, favorite)


def read_marked_for_update(settings_path: os.PathLike[str] | str) -> dict[str, bool]:
    return _read_settings_flag_map(settings_path, "markedForUpdate")


def set_marked_for_update(
    settings_path: os.PathLike[str] | str,
    plugin_id: str,
    marked: bool,
) -> None:
    _set_settings_flag(settings_path, "markedForUpdate", plugin_id, marked)


def read_extra_marketplaces(
    settings_path: os.PathLike[str] | str,
) -> dict[str, dict[str, Any]]:
    settings = _read_settings(settings_path)
    extra = settings.get("extraKnownMarketplaces") or {}
    if not isinstance(extra, dict):
        return {}
    # Shape: { name: { "source": { "source": "github"|"git"|"directory", "repo"?, "url"? } } }
    return {k: v for k, v in extra.items() if isinstance(v, dict)}


# ── Section 4: Plugin / MCP / Skill / Commands / Agents ─────────────────────
#
# Marketplace + Hooks live in their own sub-sections below; this block holds
# the read-only "what does the user currently have?" inventory functions.
#
# Conventions mirrored from src/core/{plugin,mcp,skill,commands,agents}.ts:
#   - Names of plugin-sourced items are prefixed `<plugin>:<entry>`.
#   - Missing directories return [] (not an error).
#   - Manifests prefer `.claude-plugin/plugin.json`; fall back to `plugin.json`.

import re
from dataclasses import asdict


# ─── Plugin ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PluginInfo:
    id: str
    name: str
    marketplace: str
    version: str
    install_path: str
    scope: str
    installed_at: str
    last_updated: str
    author: Optional[str] = None
    description: Optional[str] = None
    homepage: Optional[str] = None
    repository: Optional[str] = None
    git_commit_sha: Optional[str] = None


def _parse_plugin_id(plugin_id: str) -> tuple[str, str]:
    """Split `name@marketplace`; default marketplace `unknown`."""
    at = plugin_id.find("@")
    if at < 0:
        return plugin_id, "unknown"
    return plugin_id[:at], plugin_id[at + 1:]


def _normalize_manifest_string(val: Any) -> Optional[str]:
    """Manifests sometimes wrap author/homepage/repository in an object."""
    if isinstance(val, str):
        return val
    if isinstance(val, dict):
        if isinstance(val.get("name"), str):
            return val["name"]
        if isinstance(val.get("url"), str):
            return val["url"]
    return None


def _read_plugin_manifest(install_path: os.PathLike[str] | str) -> dict[str, Any]:
    """Read `.claude-plugin/plugin.json`, fall back to `plugin.json`."""
    install_dir = Path(install_path)
    primary = install_dir / ".claude-plugin" / "plugin.json"
    manifest = read_json(primary, fallback={})
    if isinstance(manifest, dict) and (manifest.get("name") or manifest.get("description")):
        return manifest
    secondary = read_json(install_dir / "plugin.json", fallback={})
    return secondary if isinstance(secondary, dict) else {}


def _resolve_release_tag(install_location: str, commit_sha: str) -> Optional[str]:
    """Map a pinned commit back to a release tag in the marketplace's git clone.

    Some plugin manifests carry no `version` field, so Claude Code falls back
    to the raw commit sha as the installed "version" — confusing next to
    sibling plugins that show a real semver. If the marketplace repo (a full
    git clone, unlike the plugin's own cache dir) has a tag pointing at that
    exact commit, prefer it.
    """
    if not commit_sha or not is_git_repo(install_location):
        return None
    code, out, _ = _git(["git", "-C", str(install_location), "tag", "--points-at", commit_sha])
    if code != 0:
        return None
    tags = [t for t in out.strip().splitlines() if t]
    return tags[-1] if tags else None


def list_installed_plugins(
    ip_path: os.PathLike[str] | str,
    km_path: Optional[os.PathLike[str] | str] = None,
) -> list[PluginInfo]:
    """Read installed_plugins.json and merge each entry's manifest metadata.

    ``km_path`` (known_marketplaces.json) is optional; when given, a
    plugin's raw-commit-sha "version" is resolved to a real release tag via
    the marketplace's git clone where possible.
    """
    data = read_json(ip_path, fallback={"version": 2, "plugins": {}})
    plugins_map = data.get("plugins") or {} if isinstance(data, dict) else {}
    known_marketplaces = _read_known(km_path) if km_path else {}
    results: list[PluginInfo] = []
    for plugin_id, entries in plugins_map.items():
        if not entries:
            continue
        entry = entries[0]
        name, marketplace = _parse_plugin_id(plugin_id)
        manifest = _read_plugin_manifest(entry.get("installPath", ""))
        version = entry.get("version", "")
        git_commit_sha = entry.get("gitCommitSha", "")
        # Claude Code sometimes stores the (possibly short-form) commit sha as
        # "version" when the plugin manifest declares none — check by prefix,
        # not equality, since "version" may be a 12-char abbreviation of the
        # full 40-char gitCommitSha.
        if (
            version
            and git_commit_sha
            and re.fullmatch(r"[0-9a-f]{6,40}", version)
            and git_commit_sha.startswith(version)
        ):
            mp_entry = known_marketplaces.get(marketplace)
            mp_install = mp_entry.get("installLocation", "") if isinstance(mp_entry, dict) else ""
            version = _resolve_release_tag(mp_install, git_commit_sha) or version
        results.append(
            PluginInfo(
                id=plugin_id,
                name=name,
                marketplace=marketplace,
                version=version,
                install_path=entry.get("installPath", ""),
                scope=entry.get("scope", ""),
                installed_at=entry.get("installedAt", ""),
                last_updated=entry.get("lastUpdated", ""),
                author=_normalize_manifest_string(manifest.get("author")),
                description=manifest.get("description") if isinstance(manifest.get("description"), str) else None,
                homepage=_normalize_manifest_string(manifest.get("homepage")),
                repository=_normalize_manifest_string(manifest.get("repository")),
                git_commit_sha=git_commit_sha or None,
            )
        )
    return results


def get_plugin_info(
    ip_path: os.PathLike[str] | str,
    plugin_id: str,
    km_path: Optional[os.PathLike[str] | str] = None,
) -> Optional[PluginInfo]:
    for p in list_installed_plugins(ip_path, km_path):
        if p.id == plugin_id:
            return p
    return None


def _active_plugins() -> list[PluginInfo]:
    """Plugins that are both installed AND enabled in user settings.

    Reads from the module-level ``PATHS`` so it stays in sync with
    ``monkeypatch.setattr("axt.PATHS", ...)`` in tests. Used by both the
    CLI (``cli_mcp_list`` / ``cli_mcp_info``) and the TUI (Extensions tab's
    mcp sub-tab loader).
    """
    plugins = list_installed_plugins(PATHS.installed_plugins, PATHS.known_marketplaces)
    return [p for p in plugins
            if resolve_plugin_enabled(p.id, user_settings=PATHS.settings)]


def add_installed_plugin(
    ip_path: os.PathLike[str] | str,
    *,
    plugin_id: str,
    version: str,
    install_path: str,
    scope: str,
    git_commit_sha: str = "",
) -> None:
    """Write a new entry under `plugins[<id>][0]`, replacing any prior list."""
    from datetime import datetime, timezone
    data = read_json(ip_path, fallback={"version": 2, "plugins": {}})
    if not isinstance(data, dict):
        data = {"version": 2, "plugins": {}}
    data.setdefault("plugins", {})
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{datetime.now(timezone.utc).microsecond // 1000:03d}Z"
    data["plugins"][plugin_id] = [
        {
            "scope": scope,
            "installPath": install_path,
            "version": version,
            "installedAt": now,
            "lastUpdated": now,
            "gitCommitSha": git_commit_sha,
        }
    ]
    write_json_atomic(ip_path, data)


def update_installed_plugin(
    ip_path: os.PathLike[str] | str,
    plugin_id: str,
    *,
    version: str,
    git_commit_sha: str,
    install_path: str,
) -> None:
    """Rewrite an existing plugin entry in place: override version /
    gitCommitSha / installPath, bump lastUpdated, preserve scope + installedAt
    (defaults for a missing entry: scope='user', installedAt=now)."""
    from datetime import datetime, timezone
    data = read_json(ip_path, fallback={"version": 2, "plugins": {}})
    if not isinstance(data, dict):
        data = {"version": 2, "plugins": {}}
    data.setdefault("plugins", {})
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{datetime.now(timezone.utc).microsecond // 1000:03d}Z"
    prior_list = data["plugins"].get(plugin_id) or [{}]
    prior = prior_list[0] if isinstance(prior_list, list) and prior_list else {}
    data["plugins"][plugin_id] = [
        {
            "scope": prior.get("scope", "user"),
            "installPath": install_path,
            "version": version,
            "installedAt": prior.get("installedAt", now),
            "lastUpdated": now,
            "gitCommitSha": git_commit_sha,
        }
    ]
    write_json_atomic(ip_path, data)


def remove_installed_plugin(ip_path: os.PathLike[str] | str, plugin_id: str) -> None:
    data = read_json(ip_path, fallback={"version": 2, "plugins": {}})
    if not isinstance(data, dict):
        data = {"version": 2, "plugins": {}}
    data.setdefault("plugins", {}).pop(plugin_id, None)
    write_json_atomic(ip_path, data)


def _read_marketplace_manifest(marketplace_dir: os.PathLike[str] | str) -> dict[str, Any]:
    """Read a marketplace's `.claude-plugin/marketplace.json` (fall back to a
    bare `marketplace.json`). Returns `{}` when absent or malformed."""
    mk = Path(marketplace_dir)
    for cand in (mk / ".claude-plugin" / "marketplace.json", mk / "marketplace.json"):
        data = read_json(cand, fallback=None)
        if isinstance(data, dict):
            return data
    return {}


def get_marketplace_plugin_source(marketplace_dir: os.PathLike[str] | str, plugin_name: str) -> Any:
    """The `source` field a marketplace declares for `plugin_name`, or None.

    Shapes seen in the wild:
      - a relative path string (``"./external_plugins/context7"``) — the plugin
        lives inside the marketplace tree at that path;
      - a dict ``{"source": "url"|"git-subdir"|"github", "url"/"repo", "sha", …}``
        — the plugin lives in an *external* git repo, not copied into the tree.
    """
    entry = get_marketplace_plugin_entry(marketplace_dir, plugin_name)
    return entry.get("source") if entry else None


def get_marketplace_plugin_entry(marketplace_dir: os.PathLike[str] | str, plugin_name: str) -> dict[str, Any]:
    """The whole `plugins[]` entry a marketplace declares for `plugin_name`,
    or `{}`. A marketplace may define a plugin entirely in this entry (name,
    version, skills…) with no `plugin.json` in the plugin dir — Claude Code
    accepts that layout, so callers fall back to it for the manifest."""
    man = _read_marketplace_manifest(marketplace_dir)
    for entry in man.get("plugins") or []:
        if isinstance(entry, dict) and entry.get("name") == plugin_name:
            return entry
    return {}


def find_plugin_source_dir(marketplace_dir: os.PathLike[str] | str, plugin_name: str) -> Optional[Path]:
    """Locate an *in-tree* plugin within a cloned marketplace tree.

    Consults the marketplace manifest's declared `source` first: a relative
    path string (e.g. ``./external_plugins/context7``) is resolved against the
    marketplace root. External (dict) sources live outside the tree and return
    None here — those are cloned on demand via `clone_plugin_source`.
    """
    mk = Path(marketplace_dir)
    declared: Optional[Path] = None
    src = get_marketplace_plugin_source(mk, plugin_name)
    if isinstance(src, str) and src.strip():
        rel = Path(src)
        declared = rel if rel.is_absolute() else (mk / rel)
    candidates = ([declared] if declared else []) + [mk / "plugins" / plugin_name, mk / plugin_name, mk]
    for d in candidates:
        if (d / ".claude-plugin" / "plugin.json").exists():
            return d
        if (d / "plugin.json").exists():
            return d
    # A marketplace-defined plugin (manifest lives in the marketplace entry,
    # no plugin.json on disk — e.g. taste-skill's `"source": "./"`): the
    # declared directory itself is the plugin.
    if declared is not None and declared.is_dir():
        return declared
    return None


def source_git_url(source: dict[str, Any]) -> Optional[str]:
    """Clone URL for an external plugin `source` dict (url/git-subdir/github)."""
    url = source.get("url")
    if isinstance(url, str) and url.strip():
        return url
    repo = source.get("repo")
    if isinstance(repo, str) and repo.strip():
        return f"https://github.com/{repo}.git"
    return None


def source_pinned_shas(source: dict[str, Any]) -> list[str]:
    """Commit identifiers a `source` dict pins to (sha / commit), lowercased.

    These are the values a plugin's installed `gitCommitSha` is compared
    against to decide whether an external plugin is stale."""
    out: list[str] = []
    for key in ("sha", "commit"):
        v = source.get(key)
        if isinstance(v, str) and v.strip():
            out.append(v.strip().lower())
    return out


def source_checkout_ref(source: dict[str, Any]) -> str:
    """Git ref to check out for an external `source`: pinned sha wins, then a
    named ref/commit. Empty string means "leave clone at its default branch"."""
    for key in ("sha", "ref", "commit"):
        v = source.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def clone_plugin_source(source: dict[str, Any], work_dir: os.PathLike[str] | str) -> tuple[Optional[Path], str, Optional[str]]:
    """Clone an external plugin `source` into `work_dir`/repo, check out its
    pinned commit, and return ``(plugin_dir, resolved_sha, error)``.

    `plugin_dir` is the directory holding the plugin manifest — for a
    ``git-subdir`` source that is ``repo/<path>``, otherwise the clone root.
    The caller owns `work_dir` (create + clean up). `resolved_sha` is the full
    HEAD sha after checkout, suitable for recording as the install's
    `gitCommitSha`."""
    url = source_git_url(source)
    if not url:
        return None, "", "external source has no url/repo"
    clone = Path(work_dir) / "repo"
    code, _out, err = _git(["git", "clone", "--quiet", url, str(clone)])
    if code != 0:
        return None, "", f"clone failed: {err.strip() or url}"
    ref = source_checkout_ref(source)
    if ref:
        code, _o, err = _git(["git", "-C", str(clone), "checkout", "--quiet", ref])
        if code != 0:
            # Pinned commit not reachable from the default-branch history the
            # bare clone fetched — ask the server for that object explicitly,
            # then retry the checkout.
            _git(["git", "-C", str(clone), "fetch", "--quiet", "origin", ref])
            code, _o, err = _git(["git", "-C", str(clone), "checkout", "--quiet", ref])
            if code != 0:
                return None, "", f"checkout {ref} failed: {err.strip()}"
    code, out, _e = _git(["git", "-C", str(clone), "rev-parse", "HEAD"])
    resolved_sha = out.strip() if code == 0 else ref
    subpath = source.get("path")
    plugin_dir = clone / subpath if isinstance(subpath, str) and subpath.strip() else clone
    if not plugin_dir.is_dir():
        return None, resolved_sha, f"path '{subpath}' not found in cloned repo"
    return plugin_dir, resolved_sha, None


# ─── MCP ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class McpServerInfo:
    name: str
    plugin_id: str
    command: str
    args: tuple[str, ...]
    env: tuple[tuple[str, str], ...]  # frozen, sorted
    version: str = ""  # inherited from parent plugin
    scope: str = "plugin"  # plugin | user | project | project-file
    transport: str = "stdio"  # stdio | http | sse
    url: str = ""  # remote servers (http/sse) only
    disabled: bool = False  # listed in the project's disabledMcpServers
    # User-scope definition moved out of `mcpServers` into axt's parking key
    # (`PARKED_MCP_KEY`) — globally off for every project, restorable losslessly.
    parked: bool = False

    @property
    def active(self) -> bool:
        """True when Claude Code would load this server in the current project."""
        return not (self.disabled or self.parked)

    @property
    def args_list(self) -> list[str]:
        return list(self.args)

    @property
    def env_dict(self) -> dict[str, str]:
        return dict(self.env)


def _mcp_info_from_def(
    name: str,
    definition: Any,
    *,
    scope: str,
    plugin_id: str = "",
    version: str = "",
    disabled: bool = False,
    parked: bool = False,
) -> McpServerInfo | None:
    """Build an `McpServerInfo` from one `mcpServers[name]` definition.

    Routes by transport: an explicit `type` of `http`/`sse`, or a bare `url`
    with no `command`, becomes a remote server (command empty, url set);
    everything else is treated as a stdio server (command/args/env).
    Non-dict definitions are rejected (returns None).
    """
    if not isinstance(definition, dict):
        return None
    typ = str(definition.get("type") or "").lower()
    url = str(definition.get("url") or "")
    command = str(definition.get("command") or "")
    if typ in ("http", "sse") or (url and not command):
        return McpServerInfo(
            name=name,
            plugin_id=plugin_id,
            command="",
            args=(),
            env=(),
            version=version,
            scope=scope,
            transport=typ if typ in ("http", "sse") else "http",
            url=url,
            disabled=disabled,
            parked=parked,
        )
    args = definition.get("args") or []
    env = definition.get("env") or {}
    return McpServerInfo(
        name=name,
        plugin_id=plugin_id,
        command=command,
        args=tuple(str(a) for a in args) if isinstance(args, list) else (),
        env=tuple(sorted((str(k), str(v)) for k, v in env.items())) if isinstance(env, dict) else (),
        version=version,
        scope=scope,
        transport="stdio",
        url="",
        disabled=disabled,
        parked=parked,
    )


def list_mcp_servers(installed_plugins: list[dict[str, str]] | list[PluginInfo]) -> list[McpServerInfo]:
    """Collect `mcpServers` blocks from every installed plugin's manifest."""
    servers: list[McpServerInfo] = []
    for plugin in installed_plugins:
        if isinstance(plugin, PluginInfo):
            pid, install_path, pver = plugin.id, plugin.install_path, plugin.version or ""
        else:
            pid = plugin.get("id", "")
            install_path = plugin.get("installPath", plugin.get("install_path", ""))
            pver = str(plugin.get("version", ""))
        if not install_path:
            continue
        manifest_path = Path(install_path) / ".claude-plugin" / "plugin.json"
        manifest = read_json(manifest_path, fallback={})
        mcp_map = manifest.get("mcpServers") if isinstance(manifest, dict) else None
        if not isinstance(mcp_map, dict):
            continue
        for name, definition in mcp_map.items():
            info = _mcp_info_from_def(name, definition, scope="plugin", plugin_id=pid, version=pver)
            if info is not None:
                servers.append(info)
    return servers


# Built-in ("dynamic" scope) MCP servers are compiled into Claude Code and appear
# in `/mcp` under "Built-in MCPs (always available)" — they live in no config file,
# so the names are hardcoded here. Unlike other sources they are opt-in: disabled by
# default, enabled per-project via `enabledMcpServers`. Refresh on Claude Code bumps.
BUILTIN_MCP_SERVERS: tuple[str, ...] = ("computer-use",)

# Top-level `~/.claude.json` key holding user-scope server definitions that axt
# turned off globally. Claude Code has no global MCP off switch (its disable
# lists are per project), so the global switch removes the definition from
# `mcpServers` and parks it here. Claude Code ignores the key and preserves it
# when it rewrites the file; keeping it in the same file also keeps the file's
# 0600 mode over the env tokens and follows `CLAUDE_CONFIG_DIR`.
PARKED_MCP_KEY = "axtParkedMcpServers"


def _disabled_mcp_names(project_entry: dict[str, Any]) -> set[str]:
    """Names listed under a project's `disabledMcpServers`."""
    raw = project_entry.get("disabledMcpServers")
    return {str(x) for x in raw} if isinstance(raw, list) else set()


def _enabled_mcp_names(project_entry: dict[str, Any]) -> set[str]:
    """Names listed under a project's `enabledMcpServers` (built-in opt-in list)."""
    raw = project_entry.get("enabledMcpServers")
    return {str(x) for x in raw} if isinstance(raw, list) else set()


def _project_entry(
    config: dict[str, Any], proj: str, *, create: bool = False
) -> dict[str, Any]:
    """Navigate `config["projects"][proj]`. Returns {} when missing (read), or a
    freshly inserted dict when `create=True`."""
    projects = config.get("projects")
    if not isinstance(projects, dict):
        if not create:
            return {}
        projects = config["projects"] = {}
    entry = projects.get(proj)
    if not isinstance(entry, dict):
        if not create:
            return {}
        entry = projects[proj] = {}
    return entry


def _toggle_membership(
    entry: dict[str, Any], key: str, name: str, present: bool
) -> None:
    """Add (present=True) or remove (present=False) `name` in the list at
    `entry[key]`, pruning the key once the list is empty."""
    current = entry.get(key)
    names = [str(x) for x in current] if isinstance(current, list) else []
    if present:
        if name not in names:
            names.append(name)
    else:
        names = [n for n in names if n != name]
    if names:
        entry[key] = names
    else:
        entry.pop(key, None)


def collect_mcp_servers(
    installed_plugins: list[dict[str, str]] | list[PluginInfo],
    *,
    claude_config_path: os.PathLike[str] | str | None = None,
    project_dir: os.PathLike[str] | str | None = None,
) -> list[McpServerInfo]:
    """Aggregate MCP servers from every local Claude source.

    Sources, in order:
      1. installed plugin manifests                   → scope ``plugin``
      2. ``<claude.json>.mcpServers``                 → scope ``user``
      3. ``<claude.json>.projects[<dir>].mcpServers`` → scope ``project``
      4. ``<dir>/.mcp.json`` ``mcpServers``           → scope ``project-file``
      5. ``<claude.json>.claudeAiMcpEverConnected``   → scope ``claude.ai``
      6. ``BUILTIN_MCP_SERVERS``                      → scope ``built-in``
      7. ``<claude.json>.axtParkedMcpServers``        → scope ``user``, ``parked=True``

    Sources 1-5 are opt-out: a server whose name appears in the project's
    ``disabledMcpServers`` is kept but flagged ``disabled=True``. Built-in
    servers (source 6) are opt-in: flagged ``disabled=True`` unless the name is
    in the project's ``enabledMcpServers``. ``claude_config_path`` /
    ``project_dir`` default to ``PATHS.claude_config`` and the current directory.
    """
    cfg_path = Path(claude_config_path) if claude_config_path is not None else PATHS.claude_config
    proj = Path(project_dir) if project_dir is not None else Path.cwd()

    servers: list[McpServerInfo] = list(list_mcp_servers(installed_plugins))

    config = read_json_dict(cfg_path)
    project_entry = _project_entry(config, str(proj))
    disabled = _disabled_mcp_names(project_entry)
    enabled = _enabled_mcp_names(project_entry)

    def _ingest(mcp_map: Any, scope: str) -> None:
        if not isinstance(mcp_map, dict):
            return
        for name, definition in mcp_map.items():
            info = _mcp_info_from_def(name, definition, scope=scope, disabled=str(name) in disabled)
            if info is not None:
                servers.append(info)

    _ingest(config.get("mcpServers"), "user")
    _ingest(project_entry.get("mcpServers"), "project")

    mcp_json = read_json(proj / ".mcp.json", fallback={})
    if isinstance(mcp_json, dict):
        _ingest(mcp_json.get("mcpServers"), "project-file")

    # claude.ai cloud connectors: only the name is known locally (the definition
    # lives server-side), so synthesize a remote entry. Opt-out, like plugins.
    connectors = config.get("claudeAiMcpEverConnected")
    if isinstance(connectors, list):
        for name in connectors:
            servers.append(McpServerInfo(
                name=str(name),
                plugin_id="",
                command="",
                args=(),
                env=(),
                scope="claude.ai",
                transport="remote",
                disabled=str(name) in disabled,
            ))

    # Globally parked user servers: listed so they can be restored, never loaded.
    # A parked copy identical to the live definition is a stale leftover (the
    # park was undone by something rewriting `mcpServers`, e.g. a running
    # Claude Code session): the live one is what loads, so list it only once.
    parked = config.get(PARKED_MCP_KEY)
    live_user = config.get("mcpServers")
    if not isinstance(live_user, dict):
        live_user = {}
    if isinstance(parked, dict):
        for name, definition in parked.items():
            if name in live_user and live_user[name] == definition:
                continue
            info = _mcp_info_from_def(
                str(name), definition, scope="user",
                disabled=str(name) in disabled, parked=True,
            )
            if info is not None:
                servers.append(info)

    # Built-in (dynamic) servers: opt-in, enabled only if listed per-project.
    for name in BUILTIN_MCP_SERVERS:
        servers.append(McpServerInfo(
            name=name,
            plugin_id="",
            command="",
            args=(),
            env=(),
            scope="built-in",
            transport="built-in",
            disabled=name not in enabled,
        ))

    return servers


def set_mcp_disabled(
    name: str,
    *,
    disabled: bool,
    claude_config_path: os.PathLike[str] | str | None = None,
    project_dir: os.PathLike[str] | str | None = None,
) -> None:
    """Toggle a server's enabled state in the project's ``~/.claude.json`` entry.

    Mirrors Claude Code's native per-project MCP switches. For most scopes
    (plugin/user/project/project-file/claude.ai) the server is opt-out: the name
    lives in ``projects[<dir>].disabledMcpServers`` while disabled. Built-in
    (``BUILTIN_MCP_SERVERS``) servers are opt-in instead: the name lives in
    ``enabledMcpServers`` while enabled. This routes ``disabled`` to the right
    list so the call means the same thing for every scope. ``claude_config_path``
    / ``project_dir`` default to ``PATHS.claude_config`` and the current directory.
    """
    cfg_path = Path(claude_config_path) if claude_config_path is not None else PATHS.claude_config
    proj = str(Path(project_dir) if project_dir is not None else Path.cwd())

    config = read_json_dict(cfg_path)
    entry = _project_entry(config, proj, create=True)

    # Built-in servers are opt-in: presence in `enabledMcpServers` == enabled, so
    # the name is added when enabling and removed when disabling (inverted list).
    if name in BUILTIN_MCP_SERVERS:
        key, present = "enabledMcpServers", not disabled
    else:
        key, present = "disabledMcpServers", disabled

    _toggle_membership(entry, key, name, present)
    write_json_atomic(cfg_path, config)


class McpParkError(ValueError):
    """`set_mcp_global_disabled` refused the move; the message says why."""


def set_mcp_global_disabled(
    name: str,
    *,
    disabled: bool,
    claude_config_path: os.PathLike[str] | str | None = None,
) -> None:
    """Turn a user-scope server off (or back on) for every project.

    ``disabled=True`` moves ``mcpServers[name]`` into ``PARKED_MCP_KEY``;
    ``False`` moves it back. The definition (env tokens included) is moved
    as-is, so the round trip is lossless. Raises ``McpParkError`` when the name
    is not in the source map, or when the destination already holds that name
    with a different definition (e.g. the user re-added the server with
    ``claude mcp add`` after parking) — never overwrites a definition. An
    identical copy at the destination is a duplicate: the source copy is
    dropped, which loses nothing. Only user-scope servers can be parked; the
    other scopes live in files Claude Code reads per project or that axt does
    not own.
    """
    cfg_path = Path(claude_config_path) if claude_config_path is not None else PATHS.claude_config
    src_key, dst_key = ("mcpServers", PARKED_MCP_KEY) if disabled else (PARKED_MCP_KEY, "mcpServers")

    config = read_json_dict(cfg_path)
    src = config.get(src_key)
    dst = config.get(dst_key)
    if not isinstance(dst, dict):
        dst = {}
    if not isinstance(src, dict) or name not in src:
        if name in dst:
            state = "already disabled globally" if disabled else "already enabled globally"
        else:
            state = "not a user-scope server" if disabled else "not globally disabled"
        raise McpParkError(f'MCP "{name}" is {state}')
    if name in dst and dst[name] != src[name]:
        where = "parked copy" if disabled else "user-scope server"
        raise McpParkError(f'MCP "{name}" already has a {where}; resolve it in {cfg_path} first')

    # An identical copy already at the destination is a duplicate, not a
    # conflict: dropping the source copy loses nothing.
    dst[name] = src.pop(name)
    config[dst_key] = dst
    # Prune only axt's own key when it empties; `mcpServers` stays as `{}`,
    # which is what Claude Code itself writes.
    if not src and src_key == PARKED_MCP_KEY:
        config.pop(src_key, None)
    write_json_atomic(cfg_path, config)


# ─── Skill ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SkillInfo:
    name: str
    path: str
    is_symlink: bool
    source: str  # "user" | "project" | "plugin" | "vault" (in vault, not linked anywhere)
    target: Optional[str] = None
    plugin: Optional[str] = None
    version: str = ""
    # Captured by the same frontmatter read that yields `version`, so the
    # context collector does not have to open SKILL.md a second time.
    description: str = ""
    # Frontmatter `name:`, which may differ from the directory name.
    frontmatter_name: str = ""
    # Estimated context cost: `meta_tokens` is the `- name: description` line
    # every session carries; `body_tokens` is the SKILL.md body (frontmatter
    # stripped) loaded when the skill is invoked (-1 = no readable SKILL.md).
    meta_tokens: int = 0
    body_tokens: int = -1
    # Who manages the content: "vault" (lives in vault storage), "installer"
    # (claimed by a `.agents/.skill-lock.json`), "plugin", or "unmanaged".
    # Set by list_all_skills() when it scans the `.agents` trees.
    owner: str = ""
    # Codex reads `.agents/skills` (user + project) and `$CODEX_HOME/skills`;
    # True when one of those resolves to this skill's content.
    codex: bool = False


def _scan_skills_dir(skills_dir: os.PathLike[str] | str, source: str, plugin: Optional[str] = None) -> list[SkillInfo]:
    d = Path(skills_dir)
    if not d.exists() or not d.is_dir():
        return []
    out: list[SkillInfo] = []
    try:
        entries = sorted(d.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for entry in entries:
        if entry.name.startswith("."):
            continue
        try:
            lstat = entry.lstat()
        except OSError:
            continue
        is_symlink = entry.is_symlink()
        # Require directory OR symlink (potentially to a directory).
        if not is_symlink and not entry.is_dir():
            continue
        target: Optional[str] = None
        if is_symlink:
            try:
                target = os.readlink(entry)
            except OSError:
                target = None
        display_name = f"{plugin}:{entry.name}" if plugin else entry.name
        # Resolve symlinks so SKILL.md is read at the link target.
        try:
            skill_root = entry.resolve() if is_symlink else entry
        except OSError:
            skill_root = entry
        (version, fm_name, fm_desc), body = (
            _read_skill_md(skill_root) if skill_root.is_dir()
            else (("", "", ""), None))
        out.append(
            SkillInfo(
                name=display_name,
                path=str(entry),
                is_symlink=is_symlink,
                source=source,
                target=target,
                plugin=plugin,
                version=version,
                description=fm_desc,
                frontmatter_name=fm_name,
                meta_tokens=estimate_tokens(f"- {fm_name or display_name}: {fm_desc}"),
                body_tokens=estimate_tokens(body) if body is not None else -1,
            )
        )
    return out


def list_skills(skills_dir: os.PathLike[str] | str) -> list[SkillInfo]:
    """Scan a single directory (TS `listSkills`)."""
    return _scan_skills_dir(skills_dir, "user")


def _scan_dot_agents_skills(dot_agents_dir: os.PathLike[str] | str, source: str) -> list[SkillInfo]:
    """Scan a `.agents` directory for skills.

    Third-party skill installers (e.g. vercel-labs/skills, tracked via a
    `.skill-lock.json` next to it) nest skills under `.agents/skills/`. Older
    setups place skill folders directly under `.agents/`. Prefer the nested
    layout when present so its folder isn't itself mistaken for a skill.
    """
    d = Path(dot_agents_dir)
    nested = d / "skills"
    if nested.is_dir():
        return _scan_skills_dir(nested, source)
    return _scan_skills_dir(d, source)


def _is_home_dot_agents(dot_agents_dir: Path) -> bool:
    """True when a project-level `.agents` path is actually the user-level
    `~/.agents` — happens when axt runs from HOME. Scanning it under both
    the "user" and "project" sources would list every item twice."""
    try:
        return dot_agents_dir.resolve() == (HOME / ".agents").resolve()
    except OSError:
        return False


def _same_path(a: os.PathLike[str] | str, b: os.PathLike[str] | str) -> bool:
    """True when two paths name the same file or dir. Launching axt from HOME
    makes each project-scope path (`<cwd>/.claude/...`) the user-scope one, and
    scanning both would list every item twice."""
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return False


def list_all_skills(*, project_dir: Optional[os.PathLike[str] | str] = None,
                     include_agents_dir: bool = True) -> list[SkillInfo]:
    """User (~/.claude/skills + ~/.agents) + project + enabled-plugin skills.

    `include_agents_dir=False` skips the `.agents` cross-agent mirror tree —
    Claude Code itself never reads it (only Gemini CLI/Codex/vercel-labs-style
    tools do), so callers modeling what Claude actually loads (the Context
    tab's token accounting) must pass False. Mirrors the reasoning in
    `list_vault_only_items`.

    With the `.agents` trees included, a `.agents` entry that a `.claude/skills`
    link already resolves to is folded into that link's row, and every row
    carries `owner` / `codex` (see `_annotate_skill_ownership`)."""
    out: list[SkillInfo] = []
    agents_rows: list[SkillInfo] = []
    agents_dirs: list[Path] = []
    out += _scan_skills_dir(PATHS.skills, "user")
    if include_agents_dir:
        agents_dirs.append(HOME / ".agents")
        agents_rows += _scan_dot_agents_skills(HOME / ".agents", "user")
        out += agents_rows
    if project_dir:
        proj_skills = Path(project_dir) / ".claude" / "skills"
        if not _same_path(proj_skills, PATHS.skills):
            out += _scan_skills_dir(proj_skills, "project")
    if include_agents_dir:
        # `.agents` next to the project, defaulting to cwd when project_dir missing.
        proj_agents = Path(project_dir or os.getcwd()) / ".agents"
        if not _is_home_dot_agents(proj_agents):
            agents_dirs.append(proj_agents)
            proj_rows = _scan_dot_agents_skills(proj_agents, "project")
            agents_rows += proj_rows
            out += proj_rows
    if agents_rows:
        # A `.claude/skills` link into `.agents` is the same skill seen from
        # Claude's side: keep that row (it is what Claude loads and what `g`/`p`
        # toggle) and drop the `.agents` duplicate.
        agents_ids = {id(s) for s in agents_rows}
        claude_seen = {_realpath(s.path) for s in out if id(s) not in agents_ids}
        out = [s for s in out
               if id(s) not in agents_ids or _realpath(s.path) not in claude_seen]
    if agents_dirs:
        out = _annotate_skill_ownership(out, agents_dirs)

    for p in _active_plugins():
        out += [dc_replace(s, owner="plugin") for s in
                _scan_skills_dir(Path(p.install_path) / "skills", "plugin", p.name)]
    return out


def _realpath(path: os.PathLike[str] | str) -> str:
    try:
        return os.path.realpath(path)
    except OSError:
        return str(path)


def _dir_entry_names(d: Path) -> list[str]:
    """Non-hidden entry names in `d`; empty when it is missing or unreadable."""
    try:
        return [e.name for e in d.iterdir() if not e.name.startswith(".")]
    except OSError:
        return []


def codex_skill_roots(dot_agents_dirs: list[Path]) -> list[Path]:
    """Directories Codex scans for skills: each `.agents/skills` plus
    `$CODEX_HOME/skills` (default `~/.codex/skills`)."""
    codex_home = Path(os.environ.get("CODEX_HOME") or HOME / ".codex")
    return [d / "skills" for d in dot_agents_dirs] + [codex_home / "skills"]


def _annotate_skill_ownership(skills: list[SkillInfo], dot_agents_dirs: list[Path]) -> list[SkillInfo]:
    """Copies of non-plugin `skills` with `owner` and `codex` filled in."""
    vault = getattr(PATHS, "vault", None)
    vault_skills = _realpath(Path(vault) / "skills") if vault else None
    # Installer-claimed entries, keyed by the resolved `.agents/skills/<name>`.
    installer: set[str] = set()
    for d in dot_agents_dirs:
        names = skill_lock_names(d)
        nested = d / "skills"
        if names is None:  # unreadable lock — treat every entry as claimed
            names = frozenset(_dir_entry_names(nested))
        installer.update(_realpath(nested / n) for n in names)
    codex_seen: set[str] = set()
    for root in codex_skill_roots(dot_agents_dirs):
        codex_seen.update(_realpath(root / n) for n in _dir_entry_names(root))
    out: list[SkillInfo] = []
    for s in skills:
        real = _realpath(s.path)
        if vault_skills and (real == vault_skills or real.startswith(vault_skills + os.sep)):
            owner = "vault"
        elif real in installer:
            owner = "installer"
        else:
            owner = "unmanaged"
        out.append(dc_replace(s, owner=owner, codex=real in codex_seen))
    return out


def is_symlink_supported() -> bool:
    return not IS_WINDOWS


def link_skill(skills_dir: os.PathLike[str] | str, target_path: os.PathLike[str] | str, name: Optional[str] = None) -> None:
    """Create `<skills_dir>/<name>` as a symlink to `target_path` (POSIX only)."""
    if IS_WINDOWS:
        raise OSError("Skill linking via symlink is not supported on Windows.")
    target = Path(target_path)
    if not target.exists():
        # Without this a typo plants a dangling symlink that `axt` itself later
        # reports as a broken link, while `skill link` claims success.
        raise ValueError(f"Path does not exist: {target}")
    skill_name = name or target.name
    Path(skills_dir).mkdir(parents=True, exist_ok=True)
    link_path = safe_child(skills_dir, skill_name)
    os.symlink(str(target), str(link_path))


def unlink_skill(skills_dir: os.PathLike[str] | str, name: str) -> None:
    if IS_WINDOWS:
        raise OSError("Skill unlinking is not supported on Windows.")
    full_path = safe_child(skills_dir, name)
    if not full_path.is_symlink():
        raise ValueError(f'"{name}" is not a symlink. Use rm to remove directories.')
    full_path.unlink()


# ─── Commands ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class CommandInfo:
    name: str
    source: str  # "user" | "project" | "plugin" | "vault" (in vault, not linked anywhere)
    source_path: str
    description: str
    content: str
    plugin: Optional[str] = None
    version: str = ""
    # `source_path` itself is a symlink (e.g. a vault item linked into
    # `.claude/commands/`); `target` is its raw `readlink` value.
    is_symlink: bool = False
    target: Optional[str] = None
    argument_hint: str = ""  # frontmatter `argument-hint:`


# Regex twins of the TS `description:` extraction.
_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---", re.DOTALL)
_DESC_LINE_RE = re.compile(r'^(?P<indent>[ \t]*)description:[ \t]*(?P<val>.*)$', re.MULTILINE)
# YAML block scalar indicator: `|`/`>` with optional chomping/indent (`-`, `+`, digit).
_BLOCK_SCALAR_RE = re.compile(r'^[|>][+\-0-9]*$')


def _extract_md_description(raw: str) -> str:
    """Extract description from frontmatter; fall back to first non-empty content line.

    Handles YAML block scalars (`description: >` / `description: |`), whose value
    lives on the following more-indented lines — a naive `key: value` grab would
    capture only the `>`/`|` indicator. Folded into one space-joined string for
    display (the detail panel wraps it anyway)."""
    fm = _FRONTMATTER_RE.match(raw)
    if fm:
        block = fm.group(1)
        m = _DESC_LINE_RE.search(block)
        if m:
            val = m.group("val").strip()
            if _BLOCK_SCALAR_RE.match(val):
                key_indent = len(m.group("indent"))
                folded: list[str] = []
                for line in block[m.end():].split("\n"):
                    if not line.strip():
                        continue
                    if len(line) - len(line.lstrip()) <= key_indent:
                        break  # next sibling key — block scalar ends
                    folded.append(line.strip())
                if folded:
                    return " ".join(folded)
            elif val:
                return val.strip('"').strip("'")
    for line in raw.split("\n"):
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and not stripped.startswith("---"):
            return stripped[:80]
    return ""


def _scan_md_dir(
    dir_path: os.PathLike[str] | str,
    source: str,
    plugin: Optional[str] = None,
    *,
    factory,
    plugin_version: str = "",
):
    """Generic `.md` scanner shared by commands/agents. Falls back to the
    parent plugin's manifest version (mirrors mcp/hook) when the file itself
    declares no `version:` frontmatter — commands/agents rarely carry one."""
    d = Path(dir_path)
    if not d.exists() or not d.is_dir():
        return []
    out = []
    try:
        entries = sorted(d.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for entry in entries:
        if not entry.is_file() or entry.suffix != ".md":
            continue
        try:
            raw = entry.read_text(encoding="utf-8")
        except OSError:
            continue
        name = entry.stem
        display_name = f"{plugin}:{name}" if plugin else name
        description = _extract_md_description(raw)
        fm = _FRONTMATTER_BLOCK_RE.match(raw.replace("\r\n", "\n").replace("\r", "\n"))
        version = (parse_yaml_version(fm.group(1)) if fm else "") or plugin_version
        out.append(factory(display_name, source, str(entry), plugin, description, raw, version))
    return out


def _link_target(path: str) -> tuple[bool, Optional[str]]:
    """``(is_symlink, readlink target)`` for a scanned `.md` entry."""
    if not os.path.islink(path):
        return False, None
    try:
        return True, os.readlink(path)
    except OSError:
        return True, None


def _make_command(name, source, path, plugin, description, raw, version):
    is_link, target = _link_target(path)
    return CommandInfo(name=name, source=source, source_path=path, plugin=plugin,
                       description=description, content=raw, version=version,
                       is_symlink=is_link, target=target,
                       argument_hint=parse_frontmatter_value(raw, "argument-hint"))


def list_commands(*, project_dir: Optional[os.PathLike[str] | str] = None) -> list[CommandInfo]:
    out: list[CommandInfo] = []
    out += _scan_md_dir(PATHS.claude_dir / "commands", "user", factory=_make_command)
    proj_commands = Path(project_dir) / ".claude" / "commands" if project_dir else None
    if proj_commands and not _same_path(proj_commands, PATHS.claude_dir / "commands"):
        out += _scan_md_dir(proj_commands, "project", factory=_make_command)
    for p in _active_plugins():
        out += _scan_md_dir(Path(p.install_path) / "commands", "plugin", p.name,
                             factory=_make_command, plugin_version=p.version or "")
    return out


# ─── Agents ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class AgentInfo:
    name: str
    source: str  # "user" | "project" | "plugin" | "vault" (in vault, not linked anywhere)
    source_path: str
    description: str
    plugin: Optional[str] = None
    version: str = ""
    is_symlink: bool = False  # see CommandInfo
    target: Optional[str] = None
    model: str = ""  # frontmatter `model:` (sonnet / opus / inherit …)
    tools: str = ""  # frontmatter `tools:`, normalized to "A, B, C"


def _make_agent(name, source, path, plugin, description, raw, version):
    is_link, target = _link_target(path)
    return AgentInfo(name=name, source=source, source_path=path, plugin=plugin,
                     description=description, version=version,
                     is_symlink=is_link, target=target,
                     model=parse_frontmatter_value(raw, "model"),
                     tools=parse_frontmatter_value(raw, "tools"))


def list_all_agents(*, project_dir: Optional[os.PathLike[str] | str] = None,
                     include_agents_dir: bool = True) -> list[AgentInfo]:
    """`include_agents_dir=False` skips the `.agents` cross-agent mirror tree —
    Claude Code itself never reads it (only Gemini CLI/Codex/vercel-labs-style
    tools do), so callers modeling what Claude actually loads (the Context
    tab's token accounting) must pass False."""
    out: list[AgentInfo] = []
    out += _scan_md_dir(PATHS.claude_dir / "agents", "user", factory=_make_agent)
    if include_agents_dir:
        out += _scan_md_dir(HOME / ".agents", "user", factory=_make_agent)
    proj_agents_md = Path(project_dir) / ".claude" / "agents" if project_dir else None
    if proj_agents_md and not _same_path(proj_agents_md, PATHS.claude_dir / "agents"):
        out += _scan_md_dir(proj_agents_md, "project", factory=_make_agent)
    if include_agents_dir:
        proj_agents = Path(project_dir or os.getcwd()) / ".agents"
        if not _is_home_dot_agents(proj_agents):
            out += _scan_md_dir(proj_agents, "project", factory=_make_agent)
    for p in _active_plugins():
        out += _scan_md_dir(Path(p.install_path) / "agents", "plugin", p.name,
                             factory=_make_agent, plugin_version=p.version or "")
    return out


def list_vault_only_items(sub: str, existing: list) -> list:
    """Vault-stored items no listed entry resolves to (nothing links to them
    yet), tagged source="vault". Merged into the Skills/Commands/Agents
    sub-tabs and `axt skill list` so vault content stays discoverable — and
    can be activated — even before it is linked anywhere. Deliberately NOT
    part of list_all_skills()/list_commands()/list_all_agents(): Claude never
    reads ~/.axt/vault/ directly, so the Context tab and update checker must
    not count these as active.

    `sub` is the plural sub-tab key ("skills" | "commands" | "agents").
    Resolves the subdir from PATHS.vault at call time: ~/.axt/vault/<sub>
    may itself be a symlink to external storage."""
    def _disk(item) -> str:
        return item.path if sub == "skills" else item.source_path

    vault_dir = Path(PATHS.vault) / sub
    if sub == "skills":
        # Same validity rule as the Vault tab: a skill is a dir carrying
        # index.md/SKILL.md (nested repo clones included), not any stray
        # folder in vault storage.
        wanted = _vault_skill_entries(vault_dir)
        vault_items = []
        for parent in sorted({e.parent for e in wanted}):
            keep = {e for e in wanted if e.parent == parent}
            vault_items += [dc_replace(s, owner="vault") for s in _scan_skills_dir(parent, "vault")
                            if Path(s.path) in keep]
        vault_items.sort(key=lambda s: s.name)
    elif sub == "commands":
        vault_items = _scan_md_dir(vault_dir, "vault", factory=_make_command)
    elif sub == "agents":
        vault_items = _scan_md_dir(vault_dir, "vault", factory=_make_agent)
    else:
        return []
    linked: set = set()
    for it in existing:
        try:
            linked.add(Path(_disk(it)).resolve())
        except OSError:
            continue
    out = []
    for v in vault_items:
        try:
            resolved = Path(_disk(v)).resolve()
        except OSError:
            continue
        if resolved not in linked:
            out.append(v)
    return out


# ─── Hooks ───────────────────────────────────────────────────────────────────
#
# 28 known hook events. We treat the event names as a closed set, mirroring
# src/core/hooks.ts; new event types in upstream Claude Code require a code
# change here too (acceptable tradeoff vs. silent acceptance of unknown
# events leaking through).


HOOK_EVENTS: tuple[str, ...] = (
    "SessionStart", "Setup", "UserPromptSubmit", "UserPromptExpansion",
    "PreToolUse", "PermissionRequest", "PermissionDenied",
    "PostToolUse", "PostToolUseFailure", "PostToolBatch",
    "Stop", "StopFailure",
    "SubagentStart", "SubagentStop",
    "TaskCreated", "TaskCompleted", "TeammateIdle",
    "InstructionsLoaded", "ConfigChange", "CwdChanged", "FileChanged",
    "WorktreeCreate", "WorktreeRemove",
    "PreCompact", "PostCompact",
    "Elicitation", "ElicitationResult",
    "SessionEnd", "Notification",
)

HOOK_TYPES = frozenset({"command", "http", "mcp_tool", "prompt", "agent"})


@dataclass(frozen=True)
class HookInfo:
    event: str
    matcher: str
    source: str  # "user" | "project" | "local" | "plugin"
    source_path: str
    type: str  # one of HOOK_TYPES; defaults to "command"
    command: Optional[str] = None
    url: Optional[str] = None
    server: Optional[str] = None
    tool: Optional[str] = None
    prompt: Optional[str] = None
    model: Optional[str] = None
    timeout: Optional[int] = None
    status_message: Optional[str] = None
    async_: Optional[bool] = None
    async_rewake: Optional[bool] = None
    condition: Optional[str] = None
    once: Optional[bool] = None
    version: str = ""  # parent plugin's version when source=="plugin"
    disabled: bool = False  # parked under `disabledHooks` (axt's off switch)


def _extract_hooks(
    settings: dict[str, Any], source: str, source_path: str, *, version: str = "",
) -> list[HookInfo]:
    """Pull hook definitions out of one settings/hooks.json blob.

    Reads the live ``hooks`` map and axt's parked ``disabledHooks`` mirror
    (same shape); the latter yields ``HookInfo`` with ``disabled=True``.
    Claude Code itself ignores ``disabledHooks``, so a parked hook never runs.
    """
    out: list[HookInfo] = []
    for map_key, is_disabled in (("hooks", False), ("disabledHooks", True)):
        raw_map = settings.get(map_key)
        if not isinstance(raw_map, dict):
            continue
        for event in HOOK_EVENTS:
            rules = raw_map.get(event)
            if not isinstance(rules, list):
                continue
            for rule in rules:
                if not isinstance(rule, dict):
                    continue
                matcher = rule.get("matcher") or "*"
                hooks_list = rule.get("hooks")
                if not isinstance(hooks_list, list):
                    continue
                for hook in hooks_list:
                    if not isinstance(hook, dict):
                        continue
                    hook_type = hook.get("type") if hook.get("type") in HOOK_TYPES else "command"
                    out.append(
                        HookInfo(
                            event=event,
                            matcher=matcher,
                            source=source,
                            source_path=source_path,
                            type=hook_type,
                            command=hook.get("command"),
                            url=hook.get("url"),
                            server=hook.get("server"),
                            tool=hook.get("tool"),
                            prompt=hook.get("prompt"),
                            model=hook.get("model"),
                            timeout=hook.get("timeout"),
                            status_message=hook.get("statusMessage"),
                            async_=hook.get("async") or None,
                            async_rewake=hook.get("asyncRewake") or None,
                            condition=hook.get("if"),
                            once=hook.get("once") or None,
                            version=version,
                            disabled=is_disabled,
                        )
                    )
    return out


def list_hooks(
    *,
    user_settings_path: os.PathLike[str] | str,
    project_dir: Optional[os.PathLike[str] | str] = None,
    installed_plugins_path: Optional[os.PathLike[str] | str] = None,
) -> list[HookInfo]:
    out: list[HookInfo] = []
    user = read_json(user_settings_path, fallback={})
    if isinstance(user, dict):
        out += _extract_hooks(user, "user", str(user_settings_path))

    if project_dir:
        proj_path = Path(project_dir) / ".claude" / "settings.json"
        if proj_path.exists() and not _same_path(proj_path, user_settings_path):
            data = read_json(proj_path, fallback={})
            if isinstance(data, dict):
                out += _extract_hooks(data, "project", str(proj_path))
        local_path = Path(project_dir) / ".claude" / "settings.local.json"
        if local_path.exists():
            data = read_json(local_path, fallback={})
            if isinstance(data, dict):
                out += _extract_hooks(data, "local", str(local_path))

    if installed_plugins_path and Path(installed_plugins_path).exists():
        for plugin in list_installed_plugins(installed_plugins_path):
            hooks_path = Path(plugin.install_path) / "hooks" / "hooks.json"
            if not hooks_path.exists():
                continue
            data = read_json(hooks_path, fallback={})
            if isinstance(data, dict):
                out += _extract_hooks(data, "plugin", str(hooks_path), version=plugin.version or "")

    return out


@dataclass(frozen=True)
class HookPreviewResult:
    type: str
    summary: str
    output: Optional[str] = None
    error: Optional[str] = None
    exit_code: Optional[int] = None


def _sample_payload(hook: HookInfo) -> dict[str, Any]:
    payload: dict[str, Any] = {"session_id": "axt-preview", "hook_event": hook.event}
    if hook.event in ("PreToolUse", "PostToolUse"):
        payload["tool_name"] = hook.matcher if hook.matcher != "*" else "Bash"
        payload["tool_input"] = {}
    if hook.event == "UserPromptSubmit":
        payload["user_prompt"] = "(preview)"
    return payload


def preview_hook(hook: HookInfo, *, timeout_ms: int = 5000) -> HookPreviewResult:
    """Dry-run a hook. Command hooks actually execute via `sh -c`; HTTP/MCP/
    prompt/agent hooks just return a formatted preview string."""
    import subprocess

    if hook.type == "command":
        if not hook.command:
            return HookPreviewResult(type="command", summary="(no command)")
        payload = json.dumps(_sample_payload(hook))
        try:
            proc = subprocess.run(
                ["sh", "-c", hook.command],
                input=payload,
                capture_output=True,
                text=True,
                timeout=timeout_ms / 1000,
                env={**os.environ, "HOOK_EVENT": hook.event},
                check=False,
            )
            return HookPreviewResult(
                type="command",
                summary=hook.command,
                output=proc.stdout.strip() or None,
                error=proc.stderr.strip() or None,
                exit_code=proc.returncode,
            )
        except subprocess.TimeoutExpired as e:
            return HookPreviewResult(type="command", summary=hook.command, error=f"timeout after {timeout_ms}ms")
        except OSError as e:
            return HookPreviewResult(type="command", summary=hook.command, error=str(e))

    if hook.type == "http":
        body = json.dumps(_sample_payload(hook), indent=2)
        url = hook.url or "(no url)"
        return HookPreviewResult(
            type="http",
            summary=url,
            output=f"POST {url}\nContent-Type: application/json\nBody: {body}",
        )

    if hook.type == "mcp_tool":
        return HookPreviewResult(
            type="mcp_tool",
            summary=f"{hook.server}:{hook.tool}",
            output=f"Server: {hook.server}\nTool: {hook.tool}",
        )

    return HookPreviewResult(type=hook.type, summary=hook.type, output=hook.prompt or "(no prompt)")


def get_hook_detail(hook: HookInfo) -> str:
    """Single-line summary used in the TUI Hooks tab."""
    if hook.type == "command":
        return hook.command or ""
    if hook.type == "http":
        return hook.url or ""
    if hook.type == "mcp_tool":
        return f"{hook.server}:{hook.tool}"
    if hook.type in ("prompt", "agent"):
        return (hook.prompt or "")[:60]
    return ""


def _hook_identity(hook: HookInfo) -> dict[str, Any]:
    """Identifying subset of an inner hook dict: its type + payload field."""
    ident: dict[str, Any] = {"type": hook.type}
    for field_name, value in (
        ("command", hook.command),
        ("url", hook.url),
        ("server", hook.server),
        ("tool", hook.tool),
        ("prompt", hook.prompt),
    ):
        if value is not None:
            ident[field_name] = value
    return ident


def _hook_dict_matches(hook_dict: dict[str, Any], ident: dict[str, Any]) -> bool:
    """True when a raw hook dict carries the same type + payload as ``ident``."""
    hook_type = hook_dict.get("type") if hook_dict.get("type") in HOOK_TYPES else "command"
    if hook_type != ident.get("type"):
        return False
    for key, value in ident.items():
        if key == "type":
            continue
        if hook_dict.get(key) != value:
            return False
    return True


def _remove_hook_from_map(
    src_map: dict[str, Any], hook: HookInfo, ident: dict[str, Any]
) -> Optional[dict[str, Any]]:
    """Pop the inner hook matching `ident` from `src_map[event]`, pruning the
    enclosing rule (and the event) once empty. Returns the removed hook dict, or
    None when nothing matched."""
    rules = src_map.get(hook.event)
    if not isinstance(rules, list):
        return None
    moved: Optional[dict[str, Any]] = None
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        if (rule.get("matcher") or "*") != hook.matcher:
            continue
        hooks_list = rule.get("hooks")
        if not isinstance(hooks_list, list):
            continue
        for i, hook_dict in enumerate(hooks_list):
            if isinstance(hook_dict, dict) and _hook_dict_matches(hook_dict, ident):
                moved = hooks_list.pop(i)
                break
        if moved is not None:
            if not hooks_list:
                rules.remove(rule)
            break
    if moved is None:
        return None
    if not rules:
        src_map.pop(hook.event, None)
    return moved


def _insert_hook_into_map(
    dst_map: dict[str, Any], hook: HookInfo, moved: dict[str, Any]
) -> None:
    """Append `moved` to `dst_map[event]`, merging into a same-matcher rule when
    one exists so duplicate matcher blocks don't accumulate."""
    dst_rules = dst_map.get(hook.event)
    if not isinstance(dst_rules, list):
        dst_rules = []
        dst_map[hook.event] = dst_rules
    target_rule = None
    for rule in dst_rules:
        if (
            isinstance(rule, dict)
            and (rule.get("matcher") or "*") == hook.matcher
            and isinstance(rule.get("hooks"), list)
        ):
            target_rule = rule
            break
    if target_rule is None:
        target_rule = {"matcher": hook.matcher, "hooks": []}
        dst_rules.append(target_rule)
    target_rule["hooks"].append(moved)


def set_hook_disabled(
    settings_path: os.PathLike[str] | str,
    hook: HookInfo,
    *,
    disabled: bool,
) -> bool:
    """Move one hook between the live ``hooks`` map and a parked ``disabledHooks``
    mirror inside the SAME settings file.

    Claude Code has no native per-hook switch: an entry under ``hooks`` always
    runs. axt's off switch relocates the entry to a sibling ``disabledHooks``
    key (identical shape) that Claude Code ignores and our atomic writer
    preserves — so a disabled hook stops running while its full definition
    survives for a lossless re-enable. ``disabled=True`` moves hooks→disabled,
    ``False`` moves it back.

    Operates at single-hook granularity: only the matching inner hook dict is
    moved, splitting/merging the enclosing matcher rule as needed. Returns True
    when a matching hook was found and moved; False when nothing matched (it is
    already in the requested state, or no longer present in the file).

    Plugin-sourced hooks live in a plugin's ``hooks/hooks.json`` and are not
    file-managed here — callers must refuse ``hook.source == "plugin"``.
    """
    src_key = "hooks" if disabled else "disabledHooks"
    dst_key = "disabledHooks" if disabled else "hooks"

    settings = _read_settings(settings_path)
    src_map = settings.get(src_key)
    if not isinstance(src_map, dict):
        return False

    moved = _remove_hook_from_map(src_map, hook, _hook_identity(hook))
    if moved is None:
        return False
    if not src_map:  # prune the now-empty source container
        settings.pop(src_key, None)

    dst_map = settings.get(dst_key)
    if not isinstance(dst_map, dict):
        dst_map = {}
        settings[dst_key] = dst_map
    _insert_hook_into_map(dst_map, hook, moved)

    write_json_atomic(settings_path, settings)
    return True


# ── Section 5: Vault ─────────────────────────────────────────────────────────
#
# Largest single source module. Three responsibilities:
#   (a) YAML-frontmatter description extraction — explicit hand-rolled parser
#       (no PyYAML), handling block scalars (`|`/`>`), single/double-quoted
#       multi-line strings with line continuation, and CRLF endings.
#   (b) Per-project profile (`.axt-profile.json`) read/write + sync.
#   (c) Symlink management to both project (`.claude/<type>s/<name>`) and
#       global (`~/.claude/<type>s/<name>`) directories.
#
# Mirrors src/core/vault.ts. Symlink ops raise OSError on Windows (TS parity).

from datetime import datetime, timedelta, timezone

VAULT_PROFILE_NAME = ".axt-profile.json"
VAULT_TYPES: tuple[str, ...] = ("skill", "command", "agent", "plugin")


@dataclass
class VaultItem:
    """Mutable — `isLinked`/`isGlobalLinked` are enriched after construction."""
    name: str
    type: str
    path: str
    description: str
    is_linked: bool = False
    is_global_linked: bool = False
    is_agents_linked: bool = False  # skill mirrored into ~/.agents/skills (points at this vault item)
    is_project_agents_linked: bool = False  # skill mirrored into <project>/.agents/skills (points at this vault item)
    in_vault: Optional[bool] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    version: str = ""  # YAML frontmatter `version:` (skill/cmd/agent) or plugin manifest version


@dataclass(frozen=True)
class AxtProfile:
    skills: tuple[str, ...] = ()
    commands: tuple[str, ...] = ()
    agents: tuple[str, ...] = ()
    plugins: tuple[str, ...] = ()
    # Skills also mirrored into `<project>/.agents/skills/` for cross-agent
    # tools (see the `.agents/skills` mirror section). Serialized under the
    # `agentsMirror` key; profiles written before it existed read as `()`.
    agents_mirror: tuple[str, ...] = ()

    def as_json(self) -> dict[str, Any]:
        ext: dict[str, Any] = {
            "skills": list(self.skills),
            "commands": list(self.commands),
            "agents": list(self.agents),
            "plugins": list(self.plugins),
        }
        # Only emitted when used, so an untouched profile keeps its old shape.
        if self.agents_mirror:
            ext["agentsMirror"] = list(self.agents_mirror)
        return {"extensions": ext}

    @classmethod
    def empty(cls) -> "AxtProfile":
        return cls()

    @classmethod
    def from_json(cls, data: Any) -> "AxtProfile":
        if not isinstance(data, dict):
            return cls.empty()
        ext = data.get("extensions") or {}
        if not isinstance(ext, dict):
            return cls.empty()
        def _list(key: str) -> tuple[str, ...]:
            v = ext.get(key)
            return tuple(str(x) for x in v) if isinstance(v, list) else ()
        return cls(skills=_list("skills"), commands=_list("commands"), agents=_list("agents"),
                   plugins=_list("plugins"), agents_mirror=_list("agentsMirror"))

    def with_added(self, key: str, name: str) -> "AxtProfile":
        current = getattr(self, key)
        if name in current:
            return self
        return self._replace(**{key: current + (name,)})

    def with_removed(self, key: str, name: str) -> "AxtProfile":
        current = getattr(self, key)
        if name not in current:
            return self
        return self._replace(**{key: tuple(x for x in current if x != name)})

    def _replace(self, **kw) -> "AxtProfile":
        # dataclass(frozen=True) without `eq` we can't use dataclasses.replace
        # on a tuple field cleanly, but we can construct fresh.
        merged = {"skills": self.skills, "commands": self.commands, "agents": self.agents,
                  "plugins": self.plugins, "agents_mirror": self.agents_mirror}
        merged.update(kw)
        return AxtProfile(**merged)


@dataclass(frozen=True)
class SyncResult:
    linked: tuple[str, ...] = ()
    unlinked: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()


@dataclass(frozen=True)
class MigrateResult:
    moved: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    broken: tuple[str, ...] = ()


@dataclass(frozen=True)
class PluginRef:
    id: str
    name: str
    description: str = ""
    install_path: str = ""
    version: str = ""


# ─── YAML-frontmatter description parser ─────────────────────────────────────


def _normalize_description(s: str) -> str:
    """Collapse all whitespace to single spaces (multi-line YAML → 1-line TUI)."""
    return " ".join(s.split())


def _read_double_quoted(lines: list[str], i: int, start: str) -> str:
    """Multi-line `"..."` scalar. Honors `\\n`, `\\t`, `\\\\`, line continuation
    via trailing backslash (joins without space), folded line breaks → space."""
    buf: list[str] = []
    line = start
    idx = i
    while True:
        k = 0
        continued = False
        closed = False
        while k < len(line):
            ch = line[k]
            if ch == "\\":
                if k + 1 >= len(line):
                    continued = True
                    k += 1
                    break
                nx = line[k + 1]
                buf.append("\n" if nx == "n" else "\t" if nx == "t" else nx)
                k += 2
                continue
            if ch == '"':
                closed = True
                break
            buf.append(ch)
            k += 1
        if closed or idx + 1 >= len(lines):
            break
        if not continued:
            buf.append(" ")
        idx += 1
        line = lines[idx].lstrip()
    return "".join(buf)


def _read_single_quoted(lines: list[str], i: int, start: str) -> str:
    """Multi-line `'...'` scalar. `''` is a literal quote; line breaks → space."""
    buf: list[str] = []
    line = start
    idx = i
    while True:
        k = 0
        closed = False
        while k < len(line):
            if line[k] == "'":
                if k + 1 < len(line) and line[k + 1] == "'":
                    buf.append("'")
                    k += 2
                    continue
                closed = True
                break
            buf.append(line[k])
            k += 1
        if closed or idx + 1 >= len(lines):
            break
        buf.append(" ")
        idx += 1
        line = lines[idx].lstrip()
    return "".join(buf)


_DESC_RE = re.compile(r"^(\s*)description:(.*)$")
_BLOCK_INDICATOR_RE = re.compile(r"^[|>][0-9+-]*$")


def parse_yaml_description(frontmatter: str) -> str:
    """Extract `description: ...` value. Handles plain, single/double-quoted
    (multi-line, with escapes / continuation), block scalars (`|` / `>` with
    chomping & indent indicators), and CRLF line endings."""
    lines = frontmatter.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for i, line in enumerate(lines):
        m = _DESC_RE.match(line)
        if not m:
            continue
        key_indent = len(m.group(1))
        rest = m.group(2).strip()

        # Block scalar: `|` or `>` followed by optional chomping/indent.
        if _BLOCK_INDICATOR_RE.match(rest):
            folded = rest[0] == ">"
            block: list[str] = []
            for j in range(i + 1, len(lines)):
                ln = lines[j]
                if ln.strip() == "":
                    block.append("")
                    continue
                indent = len(ln) - len(ln.lstrip())
                if indent <= key_indent:
                    break
                block.append(ln)
            while block and block[-1] == "":
                block.pop()
            non_empty = [x for x in block if x.strip() != ""]
            if not non_empty:
                return ""
            common = min(len(x) - len(x.lstrip()) for x in non_empty)
            dedented = [x[common:] for x in block]
            joined = (" " if folded else "\n").join(dedented)
            return _normalize_description(joined)

        if rest == "":
            return ""
        if rest[0] == '"':
            return _normalize_description(_read_double_quoted(lines, i, rest[1:]))
        if rest[0] == "'":
            return _normalize_description(_read_single_quoted(lines, i, rest[1:]))
        return _normalize_description(rest)
    return ""


_FRONTMATTER_BLOCK_RE = re.compile(r"^---\s*\n(.*?)\n---", re.DOTALL)


def _read_description(file_path: os.PathLike[str] | str) -> str:
    """Open `file_path`, extract YAML frontmatter, return parsed description."""
    p = Path(file_path)
    try:
        content = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""
    content = content.replace("\r\n", "\n").replace("\r", "\n")
    m = _FRONTMATTER_BLOCK_RE.match(content)
    if not m:
        return ""
    return parse_yaml_description(m.group(1))


def _read_description_for_item(full_path: Path, item_type: str) -> str:
    """Skill items look for `index.md` then `SKILL.md`; everything else is
    the file itself."""
    if item_type == "skill":
        for candidate in ("index.md", "SKILL.md"):
            desc = _read_description(full_path / candidate)
            if desc:
                return desc
        return ""
    return _read_description(full_path)


_VERSION_RE = re.compile(r"^(\s*)version:\s*(.*)$")


def parse_yaml_version(frontmatter: str) -> str:
    """Extract `version: ...` value. Plain or single/double-quoted scalar."""
    for line in frontmatter.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        m = _VERSION_RE.match(line)
        if not m:
            continue
        rest = m.group(2).strip()
        if not rest:
            return ""
        if len(rest) >= 2 and rest[0] == rest[-1] and rest[0] in ("'", '"'):
            return rest[1:-1]
        return rest
    return ""


def parse_frontmatter_value(text: str, key: str) -> str:
    """One top-level frontmatter value as display text ("" when absent).

    Only `tools` is read as a list, comma-joined whichever YAML shape it uses:
    `a, b`, `["a", "b"]`, or an indented `- a` block under `key:`."""
    m = _FRONTMATTER_BLOCK_RE.match(text.replace("\r\n", "\n").replace("\r", "\n"))
    if not m:
        return ""
    lines = m.group(1).split("\n")
    for i, line in enumerate(lines):
        if not line.startswith(f"{key}:"):
            continue
        rest = line[len(key) + 1:].strip()
        if key != "tools":
            # Scalars only: `argument-hint: [a] [b]` is a hint, not a YAML list.
            return rest.strip("'\"")
        if rest.startswith("[") and rest.endswith("]"):
            items = rest[1:-1].split(",")
        elif rest:
            items = rest.split(",")
        else:
            items = []
            for nxt in lines[i + 1:]:
                if not nxt.strip().startswith("- "):
                    break
                items.append(nxt.strip()[2:])
        return ", ".join(v for v in (x.strip().strip("'\"") for x in items) if v)
    return ""


def _parse_frontmatter_fields(content: str) -> tuple[tuple[str, str, str], str]:
    """Split normalized file text into ((version, name, description), body).

    `body` is everything after the frontmatter block (the whole text when
    there is none); the fields are empty strings without a block."""
    m = _FRONTMATTER_BLOCK_RE.match(content)
    if not m:
        return ("", "", ""), content
    fm = m.group(1)
    nm = _FM_NAME_RE.search(fm)
    return ((parse_yaml_version(fm),
             nm.group(1).strip().strip('"') if nm else "",
             parse_yaml_description(fm)),
            content[m.end():])


def _read_text_normalized(file_path: os.PathLike[str] | str) -> Optional[str]:
    try:
        content = Path(file_path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return content.replace("\r\n", "\n").replace("\r", "\n")


def _read_frontmatter_fields(file_path: os.PathLike[str] | str) -> tuple[str, str, str]:
    """Return (version, name, description) from one read of `file_path`.

    The frontmatter block is already parsed here to get the version, so
    handing back the other two fields costs nothing. Keeping only the version
    is what forced `collect_context_sources` to open every SKILL.md a second
    time just to recover the description.
    """
    content = _read_text_normalized(file_path)
    if content is None:
        return "", "", ""
    return _parse_frontmatter_fields(content)[0]


def _read_version(file_path: os.PathLike[str] | str) -> str:
    return _read_frontmatter_fields(file_path)[0]


def _read_item_frontmatter(full_path: Path, item_type: str) -> tuple[str, str, str]:
    """Skills probe `index.md` then `SKILL.md`; commands/agents read the file
    itself. Returns (version, name, description)."""
    if item_type == "skill":
        for candidate in ("index.md", "SKILL.md"):
            fields = _read_frontmatter_fields(full_path / candidate)
            if any(fields):
                return fields
        return "", "", ""
    return _read_frontmatter_fields(full_path)


def _read_skill_md(skill_root: Path) -> tuple[tuple[str, str, str], Optional[str]]:
    """`_read_item_frontmatter(..., "skill")` plus the SKILL.md body, from the
    same single read per file, so the Skills list can show what invoking the
    skill costs in context without opening SKILL.md twice. The body is None
    when SKILL.md is missing or unreadable (Claude has nothing to load)."""
    fields: tuple[str, str, str] = ("", "", "")
    body: Optional[str] = None
    for candidate in ("index.md", "SKILL.md"):
        content = _read_text_normalized(skill_root / candidate)
        if content is None:
            continue
        cand_fields, cand_body = _parse_frontmatter_fields(content)
        if candidate == "SKILL.md":
            body = cand_body
        if not any(fields) and any(cand_fields):
            fields = cand_fields
    return fields, body


def _read_version_for_item(full_path: Path, item_type: str) -> str:
    """Skills probe `index.md` then `SKILL.md`; commands/agents read the file itself."""
    return _read_item_frontmatter(full_path, item_type)[0]


# ─── Profile read/write ──────────────────────────────────────────────────────


def empty_profile() -> AxtProfile:
    return AxtProfile.empty()


def read_profile(project_dir: os.PathLike[str] | str) -> Optional[AxtProfile]:
    """Parse `.axt-profile.json`, or None when the project has no profile.

    A corrupt profile must NOT read as an empty one. The profile is the
    declared set that `sync_project` reconciles against, so an empty read means
    "nothing is declared" and every existing link is treated as an orphan and
    removed. `None` (no file) and `{}` (broken file) have to stay distinct.
    """
    p = Path(project_dir) / VAULT_PROFILE_NAME
    if not p.exists():
        return None
    data, corrupt = read_json_checked(p, fallback={})
    if corrupt:
        raise CorruptSettingsError(
            f"{p} is not valid JSON — refusing to act on it. "
            f"Fix or remove the file, then retry."
        )
    return AxtProfile.from_json(data)


def write_profile(project_dir: os.PathLike[str] | str, profile: AxtProfile) -> None:
    write_json_atomic(Path(project_dir) / VAULT_PROFILE_NAME, profile.as_json())


# ─── Vault item listing ──────────────────────────────────────────────────────


def _stat_times(p: Path) -> tuple[Optional[datetime], Optional[datetime]]:
    """Return (created_at, updated_at). Falls back to ctime on Linux."""
    try:
        s = p.stat()
    except OSError:
        return None, None
    # birthtime is available on macOS / Windows / BSD; not on Linux.
    born = getattr(s, "st_birthtime", None)
    if born is None:
        born = s.st_ctime
    return (
        datetime.fromtimestamp(born, tz=timezone.utc),
        datetime.fromtimestamp(s.st_mtime, tz=timezone.utc),
    )


_TYPE_TO_DIR = {"skill": "skills", "command": "commands", "agent": "agents"}


def _type_to_dir(item_type: str) -> str:
    """Map vault item type → its subdir. `plugin` is not linkable."""
    if item_type not in _TYPE_TO_DIR:
        raise ValueError(f'Cannot link type "{item_type}" — plugins use enabledPlugins')
    return _TYPE_TO_DIR[item_type]


# Canonical (subdir, item_type) pairs for the linkable extension kinds. Derived
# from _TYPE_TO_DIR so the ordering and membership stay in one place; iterate
# this instead of hand-writing the 3-tuple (which previously drifted between
# (sub, type) and (type, sub) orderings across the file).
LINKABLE_TYPES: tuple[tuple[str, str], ...] = tuple(
    (sub, item_type) for item_type, sub in _TYPE_TO_DIR.items()
)


def _path_is_dir(p: Path) -> bool:
    """`Path.is_dir()` that answers False for a path it cannot stat.

    pathlib only swallows the "not there" errnos (ENOENT and friends) — it
    re-raises EACCES — so a single 0o000 directory under a scan root would
    otherwise abort the whole enumeration and hide every sibling item.
    """
    try:
        return p.is_dir()
    except OSError:
        return False


def _path_is_file(p: Path) -> bool:
    """`Path.is_file()` with the same unreadable-path contract as
    :func:`_path_is_dir`."""
    try:
        return p.is_file()
    except OSError:
        return False


def _iter_item_entries(dir_path: Path) -> list[Path]:
    """Sorted, dotfile-free entries of `dir_path`, or [] if missing/unreadable."""
    if not _path_is_dir(dir_path):
        return []
    try:
        entries = sorted(dir_path.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    return [e for e in entries if not e.name.startswith(".")]


def _entry_is_item(entry: Path, item_type: str) -> bool:
    """Whether `entry` is a valid item of `item_type` (skill=dir containing
    index.md/SKILL.md, else .md file). An entry we cannot stat is not an
    item — it is skipped, never raised over."""
    if item_type == "skill":
        return _path_is_dir(entry) and any(
            _path_is_file(entry / c) for c in ("index.md", "SKILL.md"))
    return _path_is_file(entry) and entry.suffix == ".md"


def _manifest_skill_candidates(repo: Path) -> list[Path]:
    """Dirs that may be skills under the paths `repo`'s plugin manifest lists
    in `skills` (a string or a list of strings).

    Each declared path is either a skill dir itself or a folder of them. Paths
    that leave the repo (absolute, `..`, or through a symlink) are ignored:
    the manifest is third-party content."""
    try:
        declared = _read_plugin_manifest(repo).get("skills")
    except OSError:  # unreadable repo: skip it, never hide its siblings
        return []
    if isinstance(declared, str):
        declared = [declared]
    if not isinstance(declared, list):
        return []
    out: list[Path] = []
    for rel in declared:
        if not isinstance(rel, str) or not rel:
            continue
        path = Path(os.path.normpath(repo / rel))
        try:
            path.resolve().relative_to(repo.resolve())
        except (OSError, RuntimeError, ValueError):
            continue
        out += [path] if _entry_is_item(path, "skill") else _iter_item_entries(path)
    return out


def _vault_skill_entries(skills_dir: Path) -> list[Path]:
    """Skill dirs stored in the vault skills dir, sorted by name.

    Besides `<skills_dir>/<name>/SKILL.md`, a whole-repo clone kept for
    `git pull` updates (e.g. heydamir/unslop) carries its skills one level
    down as `<repo>/skills/<name>/SKILL.md`, or wherever its plugin manifest's
    `skills` field points (ui-ux-pro-max-skill: `./.claude/skills/`); those
    inner dirs count too when the repo root is not itself a skill. A top-level skill always wins a name
    clash, then the first nested one in sorted order — links are keyed by
    name, so one name must map to one path."""
    entries = _iter_item_entries(skills_dir)
    top = [e for e in entries if _entry_is_item(e, "skill")]
    taken = {e.name for e in top}
    nested: list[Path] = []
    for repo in entries:
        if _entry_is_item(repo, "skill") or not _path_is_dir(repo):
            continue
        for child in _iter_item_entries(repo / "skills") + _manifest_skill_candidates(repo):
            if child.name not in taken and _entry_is_item(child, "skill"):
                taken.add(child.name)
                nested.append(child)
    return sorted(top + nested, key=lambda p: p.name)


def vault_skill_path(vault_dir: os.PathLike[str] | str, name: str) -> Path:
    """Storage path of the vault skill `name`, nested repo clones included
    (see `_vault_skill_entries`). Falls back to `<vault>/skills/<name>` when
    no such skill exists, so callers keep their own "not found" handling."""
    skills_dir = Path(vault_dir) / "skills"
    direct = skills_dir / name
    if _entry_is_item(direct, "skill"):
        return direct
    for entry in _vault_skill_entries(skills_dir):
        if entry.name == name:
            return entry
    return direct


def _make_vault_item(entry: Path, item_type: str, **flags: Any) -> VaultItem:
    """Build a VaultItem from a filesystem entry; `flags` override state fields."""
    created, updated = _stat_times(entry)
    return VaultItem(
        name=entry.name,
        type=item_type,
        path=str(entry),
        description=_read_description_for_item(entry, item_type),
        created_at=created,
        updated_at=updated,
        version=_read_version_for_item(entry, item_type),
        **flags,
    )


def _scan_vault_dir(vault_dir: Path, sub: str, item_type: str) -> list[VaultItem]:
    out: list[VaultItem] = []
    if item_type == "skill":
        return [_make_vault_item(e, item_type, in_vault=True)
                for e in _vault_skill_entries(vault_dir / sub)]
    for entry in _iter_item_entries(vault_dir / sub):
        if not _entry_is_item(entry, item_type):
            continue
        out.append(_make_vault_item(entry, item_type, in_vault=True))
    return out


def list_vault_items(vault_dir: os.PathLike[str] | str) -> list[VaultItem]:
    vd = Path(vault_dir)
    items: list[VaultItem] = []
    for sub, item_type in LINKABLE_TYPES:
        items += _scan_vault_dir(vd, sub, item_type)
    return items


# ─── Symlink ops ─────────────────────────────────────────────────────────────


def _ensure_no_real_file(link_path: Path, where: Path) -> None:
    """If link_path exists but is a real file/dir, raise. Otherwise unlink."""
    try:
        s = link_path.lstat()
    except FileNotFoundError:
        return
    if not link_path.is_symlink():
        raise FileExistsError(f'"{link_path.name}" already exists as a real file in {where}')
    link_path.unlink()


def link_to_project(project_dir: os.PathLike[str] | str, item: VaultItem) -> None:
    if IS_WINDOWS:
        raise OSError("Vault linking is not supported on Windows.")
    if item.type == "plugin":
        raise ValueError("Plugins use enabledPlugins, not symlinks.")
    sub = _type_to_dir(item.type)
    target_dir = Path(project_dir) / ".claude" / sub
    target_dir.mkdir(parents=True, exist_ok=True)
    link_path = safe_child(target_dir, item.name)
    _ensure_no_real_file(link_path, target_dir)
    os.symlink(item.path, link_path)

    profile = read_profile(project_dir) or empty_profile()
    profile = profile.with_added(sub, item.name)
    write_profile(project_dir, profile)


def unlink_from_project(project_dir: os.PathLike[str] | str, item: VaultItem) -> None:
    if IS_WINDOWS:
        raise OSError("Vault linking is not supported on Windows.")
    if item.type == "plugin":
        raise ValueError("Plugins use enabledPlugins, not symlinks.")
    sub = _type_to_dir(item.type)
    link_path = safe_child(Path(project_dir) / ".claude" / sub, item.name)
    try:
        if link_path.is_symlink():
            link_path.unlink()
    except FileNotFoundError:
        pass
    profile = read_profile(project_dir) or empty_profile()
    profile = profile.with_removed(sub, item.name)
    write_profile(project_dir, profile)


def link_to_global(global_dir: os.PathLike[str] | str, item: VaultItem) -> None:
    if IS_WINDOWS:
        raise OSError("Vault linking is not supported on Windows.")
    if item.type == "plugin":
        raise ValueError("Plugins use enabledPlugins, not symlinks.")
    sub = _type_to_dir(item.type)
    target_dir = Path(global_dir) / sub
    target_dir.mkdir(parents=True, exist_ok=True)
    link_path = safe_child(target_dir, item.name)
    _ensure_no_real_file(link_path, target_dir)
    os.symlink(item.path, link_path)


def unlink_from_global(global_dir: os.PathLike[str] | str, item: VaultItem) -> None:
    if IS_WINDOWS:
        raise OSError("Vault linking is not supported on Windows.")
    if item.type == "plugin":
        raise ValueError("Plugins use enabledPlugins, not symlinks.")
    sub = _type_to_dir(item.type)
    link_path = safe_child(Path(global_dir) / sub, item.name)
    try:
        if link_path.is_symlink():
            link_path.unlink()
    except FileNotFoundError:
        pass


# ─── Cross-agent (.agents/skills) mirror ─────────────────────────────────────
#
# A vault skill can be exposed to non-Claude agents (Gemini CLI, Codex, …) that
# read `~/.agents/skills/` by symlinking the vault content there in addition to
# `~/.claude/skills/`. The guard below keeps axt from fighting a third-party
# installer (e.g. vercel-labs/skills) that manages the same tree via a
# `.skill-lock.json` sitting next to `skills/`.

SKILL_LOCK_NAME = ".skill-lock.json"


def skill_lock_names(dot_agents_dir: os.PathLike[str] | str) -> Optional[frozenset[str]]:
    """Skill names a `.skill-lock.json` in the `.agents` directory claims.

    The installer owns only the entries it lists, so axt may still manage the
    rest of the tree. Returns an empty set when there is no lock, and None when
    a lock exists but cannot be read — callers treat that as "owns everything"
    so an unreadable lock never lets axt overwrite installer content."""
    lock = Path(dot_agents_dir) / SKILL_LOCK_NAME
    if not lock.exists():
        return frozenset()
    data = read_json(lock, fallback=None)
    if not isinstance(data, dict):
        return None
    skills = data.get("skills")
    return frozenset(skills) if isinstance(skills, dict) else frozenset()


def skill_lock_owns(dot_agents_dir: os.PathLike[str] | str, name: str) -> bool:
    """True when the `.agents` installer lock claims `name` (or is unreadable).
    axt must not write over such an entry or the two managers fight."""
    names = skill_lock_names(dot_agents_dir)
    return names is None or name in names


def link_to_agents(
    dot_agents_dir: os.PathLike[str] | str,
    item: VaultItem,
    *,
    force: bool = False,
) -> tuple[bool, str]:
    """Mirror a vault skill into `<.agents>/skills/<name>` as a symlink to
    `item.path`, so agents that read `.agents/skills` also see it.

    Guarded: refuses when `.skill-lock.json` claims this skill name as
    installer-owned (pass ``force=True`` to override); names the lock does not
    list stay mirrorable. Only skills mirror — `.agents/skills` is
    the cross-agent skill convention. The link points straight at the vault
    content (no chain through `.claude/skills`). Returns ``(linked, message)``
    and only raises on unsupported platform / an existing real file collision,
    so callers can batch the guard/skip cases."""
    if IS_WINDOWS:
        raise OSError("Vault linking is not supported on Windows.")
    if item.type != "skill":
        return False, f"Only skills mirror to .agents/skills (got {item.type})"
    d = Path(dot_agents_dir)
    if skill_lock_owns(d, item.name) and not force:
        return False, f"{SKILL_LOCK_NAME} claims {item.name} — installer-managed (use force to override)"
    target_dir = d / "skills"
    target_dir.mkdir(parents=True, exist_ok=True)
    link_path = target_dir / item.name
    _ensure_no_real_file(link_path, target_dir)
    os.symlink(item.path, link_path)
    return True, f"Mirrored {item.name} to .agents/skills"


def unlink_from_agents(
    dot_agents_dir: os.PathLike[str] | str,
    item: VaultItem,
) -> tuple[bool, str]:
    """Remove the `.agents/skills/<name>` symlink axt created for `item`.

    When `item.path` is known, only a symlink that resolves to it is removed, so
    a real skill dir or a foreign installer's symlink is never touched. With no
    path (a bare lookup item) it falls back to removing the symlink by name. The
    lockfile guard does NOT block removal — cleaning up our own link is always
    safe. Returns ``(removed, message)``."""
    if IS_WINDOWS:
        raise OSError("Vault linking is not supported on Windows.")
    link_path = Path(dot_agents_dir) / "skills" / item.name
    if not link_path.is_symlink():
        return False, f"No axt symlink at .agents/skills/{item.name}"
    if item.path:
        try:
            points_here = os.path.realpath(link_path) == os.path.realpath(item.path)
        except OSError:
            points_here = False
        if not points_here:
            return False, f".agents/skills/{item.name} points elsewhere — left as is"
    try:
        link_path.unlink()
    except OSError as exc:
        return False, f"Unlink failed: {exc}"
    return True, f"Removed .agents/skills/{item.name}"


def project_agents_dir(project_dir: os.PathLike[str] | str) -> Path:
    """The project-level cross-agent tree: `<project>/.agents`."""
    return Path(project_dir) / ".agents"


def _project_agents_is_home(project_dir: os.PathLike[str] | str) -> bool:
    """True when the project's `.agents` IS `~/.agents` (axt run from HOME).
    Managing that tree as a *project* mirror would fight the global mirror
    (`G` / `vault link-global --mirror-agents`), so callers skip it."""
    try:
        return project_agents_dir(project_dir).resolve() == (HOME / ".agents").resolve()
    except OSError:
        return False


def link_to_project_agents(
    project_dir: os.PathLike[str] | str,
    item: VaultItem,
    *,
    force: bool = False,
) -> tuple[bool, str]:
    """Mirror a vault skill into `<project>/.agents/skills/<name>` and record
    it under `agentsMirror` in `.axt-profile.json` so `sync_project` keeps it.

    Same guards as `link_to_agents` (skills only, `.skill-lock.json` unless
    ``force``); additionally refuses when the project `.agents` is `~/.agents`.
    The profile entry is written only after the symlink exists, so a guarded
    skip leaves the profile untouched. Returns ``(linked, message)``."""
    if item.type != "skill":
        return False, f"Only skills mirror to .agents/skills (got {item.type})"
    if _project_agents_is_home(project_dir):
        return False, "Project .agents is ~/.agents — use the global mirror (G / link-global --mirror-agents)"
    ok, msg = link_to_agents(project_agents_dir(project_dir), item, force=force)
    if not ok:
        return ok, msg
    profile = read_profile(project_dir) or empty_profile()
    write_profile(project_dir, profile.with_added("agents_mirror", item.name))
    return True, f"Mirrored {item.name} to .agents/skills (project)"


def unlink_from_project_agents(
    project_dir: os.PathLike[str] | str,
    item: VaultItem,
) -> tuple[bool, str]:
    """Remove the `<project>/.agents/skills/<name>` mirror and drop its
    `agentsMirror` profile entry.

    The profile entry goes regardless of the link outcome — un-declaring is
    the user's intent — while the symlink itself follows `unlink_from_agents`
    (only a link pointing at this vault item is removed). Returns
    ``(removed, message)`` for the symlink."""
    if _project_agents_is_home(project_dir):
        return False, "Project .agents is ~/.agents — use the global mirror (G / unlink-global --mirror-agents)"
    profile = read_profile(project_dir)
    if profile is not None and item.name in profile.agents_mirror:
        write_profile(project_dir, profile.with_removed("agents_mirror", item.name))
    return unlink_from_agents(project_agents_dir(project_dir), item)


# ─── Sync / Migrate / Import ─────────────────────────────────────────────────


def sync_project(project_dir: os.PathLike[str] | str, vault_dir: os.PathLike[str] | str) -> SyncResult:
    if IS_WINDOWS:
        raise OSError("Vault linking is not supported on Windows.")
    profile = read_profile(project_dir) or empty_profile()
    linked: list[str] = []
    unlinked: list[str] = []
    errors: list[str] = []

    for sub, item_type in LINKABLE_TYPES:
        vault_sub = Path(vault_dir) / sub
        project_sub = Path(project_dir) / ".claude" / sub
        project_sub.mkdir(parents=True, exist_ok=True)
        declared = set(getattr(profile, sub))

        # Ensure declared items are linked.
        for name in declared:
            vp = vault_skill_path(vault_dir, name) if item_type == "skill" else vault_sub / name
            lp = project_sub / name
            if not vp.exists():
                errors.append(f"{item_type}:{name} not found in vault")
                continue
            if lp.is_symlink():
                continue
            try:
                os.symlink(vp, lp)
                linked.append(f"{item_type}:{name}")
            except OSError as e:
                errors.append(f"{item_type}:{name}: {e}")

        # Remove orphaned symlinks pointing into the vault subdir.
        if not project_sub.exists():
            continue
        try:
            entries = list(project_sub.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_symlink():
                continue
            try:
                target = os.readlink(entry)
            except OSError:
                continue
            if not target.startswith(str(vault_sub)):
                continue
            if entry.name not in declared:
                try:
                    entry.unlink()
                    unlinked.append(f"{item_type}:{entry.name}")
                except OSError:
                    pass

    _sync_project_agents_mirror(project_dir, vault_dir, profile, linked, unlinked, errors)
    return SyncResult(tuple(linked), tuple(unlinked), tuple(errors))


def _sync_project_agents_mirror(
    project_dir: os.PathLike[str] | str,
    vault_dir: os.PathLike[str] | str,
    profile: AxtProfile,
    linked: list[str],
    unlinked: list[str],
    errors: list[str],
) -> None:
    """Reconcile `<project>/.agents/skills/` with the profile's `agentsMirror`.

    Entries are tagged `skill:<name> (.agents)` so they read apart from the
    `.claude/skills` links. Declared mirrors are created (unless the tree is
    `.skill-lock.json`-guarded, reported as an error rather than forced), and
    symlinks into the vault skills dir that are no longer declared are removed
    — foreign links and real dirs are left alone. Nothing happens when the
    project has no mirrors and no `.agents/skills` dir, and the whole step is
    skipped when the project `.agents` is `~/.agents`."""
    declared = set(profile.agents_mirror)
    dot_agents = project_agents_dir(project_dir)
    agents_skills = dot_agents / "skills"
    if not declared and not agents_skills.is_dir():
        return
    if _project_agents_is_home(project_dir):
        if declared:
            errors.append("agentsMirror: project .agents is ~/.agents — skipped (use the global mirror)")
        return
    vault_sub = Path(vault_dir) / "skills"

    for name in sorted(declared):
        tag = f"skill:{name} (.agents)"
        vp = vault_skill_path(vault_dir, name)
        if not vp.exists():
            errors.append(f"{tag} not found in vault")
            continue
        if (agents_skills / name).is_symlink():
            continue
        item = VaultItem(name=name, type="skill", path=str(vp), description="")
        try:
            ok, msg = link_to_agents(dot_agents, item)
        except (OSError, FileExistsError) as e:
            errors.append(f"{tag}: {e}")
            continue
        (linked if ok else errors).append(tag if ok else f"{tag}: {msg}")

    if not agents_skills.is_dir():
        return
    try:
        entries = list(agents_skills.iterdir())
    except OSError:
        return
    for entry in entries:
        if not entry.is_symlink() or entry.name in declared:
            continue
        try:
            target = os.readlink(entry)
        except OSError:
            continue
        if not target.startswith(str(vault_sub)):
            continue
        try:
            entry.unlink()
            unlinked.append(f"skill:{entry.name} (.agents)")
        except OSError:
            pass


def _move_path(src: Path, dest: Path, *, is_dir: bool) -> None:
    """Move `src`→`dest` via os.rename, falling back to copy+remove when rename
    fails (e.g. across devices)."""
    try:
        os.rename(src, dest)
    except OSError:
        import shutil
        if is_dir:
            shutil.copytree(src, dest)
            shutil.rmtree(src)
        else:
            shutil.copy2(src, dest)
            src.unlink()


def import_to_vault(
    global_dir: os.PathLike[str] | str,
    vault_dir: os.PathLike[str] | str,
    item: VaultItem,
) -> None:
    """Move an item into the vault and leave a symlink behind.

    Source location is taken from ``item.path`` so this supports both
    ``~/.claude/<sub>/`` (global) and ``<project>/.claude/<sub>/`` sources.
    The ``global_dir`` argument is retained for API compatibility but is no
    longer required to locate the source.
    """
    if item.type == "plugin":
        raise ValueError("Plugins cannot be imported to vault.")
    sub = _type_to_dir(item.type)
    src_path = Path(item.path) if item.path else (Path(global_dir) / sub / item.name)
    dest_path = Path(vault_dir) / sub / item.name
    (Path(vault_dir) / sub).mkdir(parents=True, exist_ok=True)

    if dest_path.exists():
        raise FileExistsError(f'"{item.name}" already exists in vault')

    if src_path.is_symlink():
        resolved = src_path.resolve()
        os.symlink(resolved, dest_path)
        return

    _move_path(src_path, dest_path, is_dir=(item.type == "skill"))
    # Leave a symlink behind so Claude Code keeps finding it.
    os.symlink(dest_path, src_path)


# ─── Skill / command / agent rows across scopes (shared by CLI and TUI) ─────
#
# A "file item" is one row of the Skills / Commands / Agents listings: a skill
# directory or a command/agent `.md` file, found in ~/.claude, the project's
# .claude, the `.agents` mirror trees, an enabled plugin, or vault storage.
# The TUI's p/g/i keys and the CLI's link/unlink/import subcommands both act
# on these rows through the helpers below.

FILE_ITEM_SUBS: tuple[str, ...] = ("skills", "commands", "agents")


class ItemActionRefused(ValueError):
    """A guard refused the action (the item is plugin-bundled, installer-owned,
    already in the vault, not a symlink…) — as opposed to an I/O failure."""


class ItemAlreadyInVault(ItemActionRefused):
    """Import found nothing to do: the content is already vault-managed."""


def file_item_type(sub: str) -> str:
    """`skills` → `skill` (the vault item type for a listing sub-key)."""
    return dict(LINKABLE_TYPES)[sub]


def file_item_disk_path(sub: str, item: Any) -> str:
    return item.path if sub == "skills" else item.source_path


def file_item_base_name(sub: str, item: Any) -> str:
    """Scope-independent identity: dir name for skills, stem for .md files.
    (Display names of plugin-sourced items carry a `plugin:` prefix, so the
    on-disk name is the cross-scope match key.)"""
    p = Path(file_item_disk_path(sub, item))
    return p.name if sub == "skills" else p.stem


def file_scope_dir(sub: str, scope: str, project_dir: os.PathLike[str] | str) -> Path:
    """Directory holding scope links: global → ~/.claude/<sub>,
    project → <project>/.claude/<sub>."""
    if sub == "skills":
        return Path(PATHS.skills) if scope == "global" else Path(project_dir) / ".claude" / "skills"
    return (Path(PATHS.claude_dir) / sub) if scope == "global" else Path(project_dir) / ".claude" / sub


def file_item_in_scope(sub: str, item: Any, scope: str) -> bool:
    """True when the row is an entry Claude loads in `scope`. `.agents` rows
    share the "user"/"project" source but Claude never reads that tree, so
    they must not count as active nor be what an unlink removes."""
    if item.source != ("user" if scope == "global" else "project"):
        return False
    return ".agents" not in Path(file_item_disk_path(sub, item)).parts


def file_item_in_vault(sub: str, item: Any) -> bool:
    """The row's content lives in vault storage.

    Compares against the resolved per-type vault SUBDIR, not the vault root:
    `~/.axt/vault/<sub>` may itself be a symlink to external storage, in
    which case fully-resolved item paths never contain the vault root but do
    land inside the subdir's target."""
    if sub not in FILE_ITEM_SUBS:
        return False
    try:
        p = Path(file_item_disk_path(sub, item)).resolve()
        vault_sub = (Path(PATHS.vault) / sub).resolve()
    except OSError:
        return False
    return p.is_relative_to(vault_sub)


def list_file_items(sub: str, project_dir: os.PathLike[str] | str) -> list:
    """Every row of a Skills / Commands / Agents listing: all discoverable
    locations plus vault-stored items nothing links to yet."""
    if sub == "skills":
        items: list = list_all_skills(project_dir=project_dir)
    elif sub == "commands":
        items = list_commands(project_dir=project_dir)
    elif sub == "agents":
        items = list_all_agents(project_dir=project_dir)
    else:
        raise ValueError(f"Unknown item kind: {sub}")
    return items + list_vault_only_items(sub, items)


def link_file_item(sub: str, item: Any, scope: str,
                   project_dir: os.PathLike[str] | str,
                   *, name: Optional[str] = None,
                   record_profile: bool = False) -> Path:
    """Symlink the row's resolved content into the scope directory.

    The link keeps the row's on-disk entry name (resolving may change the
    basename) unless `name` overrides it. With `record_profile`, a project
    link whose target lives in the vault is recorded in `.axt-profile.json`
    so `axt project sync` keeps it instead of removing it as an orphan."""
    disk = Path(file_item_disk_path(sub, item))
    try:
        target = disk.resolve()
    except OSError:
        target = disk
    entry = name or disk.name
    dest_dir = file_scope_dir(sub, scope, project_dir)
    link_path = safe_child(dest_dir, entry)
    if link_path.is_symlink() or link_path.exists():
        raise ItemActionRefused(f"{entry} already exists in {scope} scope ({link_path})")
    record = record_profile and scope == "project" and file_item_in_vault(sub, item)
    if record and entry != disk.name:
        # The profile names vault entries; `project sync` could not find an
        # alias in the vault and would remove the link as an orphan.
        raise ItemActionRefused(
            f"A vault {file_item_type(sub)} keeps its vault name in project scope "
            f"({disk.name}); omit -n/--name")
    link_skill(dest_dir, target, name=entry)
    if record:
        profile = read_profile(project_dir) or empty_profile()
        write_profile(project_dir, profile.with_added(sub, entry))
    return link_path


def unlink_file_item(sub: str, item: Any, scope: str,
                     project_dir: Optional[os.PathLike[str] | str] = None) -> Path:
    """Remove the row's scope entry when it is a symlink. Real files and
    directories are never deleted. With `project_dir`, a matching
    `.axt-profile.json` entry is dropped too so `project sync` does not
    recreate the link."""
    p = Path(file_item_disk_path(sub, item))
    if not p.is_symlink():
        raise ItemActionRefused(
            f"{file_item_base_name(sub, item)} is not a symlink in {scope} scope (cannot unlink)")
    p.unlink()
    if project_dir is not None and scope == "project":
        profile = read_profile(project_dir)
        if profile is not None and p.name in getattr(profile, sub):
            write_profile(project_dir, profile.with_removed(sub, p.name))
    return p


def import_file_item(sub: str, item: Any, project_dir: os.PathLike[str] | str) -> str:
    """Move one row's content into vault storage, leaving a symlink behind.
    Returns the imported entry name.

    Raises :class:`ItemActionRefused` for plugin-bundled, installer-owned and
    already-vaulted rows; I/O failures propagate as OSError/FileExistsError."""
    if item.source == "plugin":
        raise ItemActionRefused("Plugin-bundled items stay with their plugin (not importable)")
    if getattr(item, "owner", "") == "installer":
        raise ItemActionRefused(
            f"{SKILL_LOCK_NAME} manages {item.name} — update it with its installer; "
            "link it into a scope instead (TUI g/p, `axt skill link`)")
    if file_item_in_vault(sub, item):
        raise ItemAlreadyInVault("Already in vault")
    disk = Path(file_item_disk_path(sub, item))
    if disk.is_symlink():
        # A linked source is registered, not moved: import_to_vault makes the
        # vault entry a link to the same content. A second import must read
        # as "already there", not as a name collision.
        stored = Path(PATHS.vault) / sub / disk.name
        try:
            same = stored.exists() and stored.resolve() == disk.resolve()
        except OSError:
            same = False
        if same:
            raise ItemAlreadyInVault(f"Already in vault (as a link to {disk.resolve()})")
    vitem = VaultItem(name=disk.name, type=file_item_type(sub), path=str(disk), description="")
    import_to_vault(PATHS.claude_dir, PATHS.vault, vitem)
    if item.source == "project":
        # import_to_vault left a symlink at the project path; record it in
        # .axt-profile.json so sync_project won't unlink it as an orphan.
        # `.claude/<sub>/` sources go under their type key; a skill that lived
        # in the project `.agents/skills/` goes under `agentsMirror`, which is
        # the set sync_project reconciles that tree against.
        pd = Path(project_dir)
        key = None
        if (pd / ".claude") in disk.parents:
            key = sub
        elif sub == "skills" and project_agents_dir(pd) in disk.parents:
            key = "agents_mirror"
        if key:
            profile = read_profile(pd) or empty_profile()
            write_profile(pd, profile.with_added(key, disk.name))
    return disk.name


def migrate_to_vault(
    global_dir: os.PathLike[str] | str,
    vault_dir: os.PathLike[str] | str,
) -> MigrateResult:
    """Bulk move every global skill/command/agent into the vault."""
    moved: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []
    broken: list[str] = []
    gd = Path(global_dir)
    vd = Path(vault_dir)
    for sub, _item_type in LINKABLE_TYPES:
        (vd / sub).mkdir(parents=True, exist_ok=True)

    for sub, item_type in LINKABLE_TYPES:
        is_dir = item_type == "skill"
        for entry in _iter_item_entries(gd / sub):
            if entry.is_symlink() and not entry.exists():
                # Dangling symlink (e.g. vault was deleted). Report it instead
                # of silently skipping — otherwise `m` looks like a no-op.
                broken.append(f"{item_type}:{entry.name}")
                continue
            if not _entry_is_item(entry, item_type):
                continue
            dest = vd / sub / entry.name
            if dest.exists():
                skipped.append(f"{item_type}:{entry.name}")
                continue
            try:
                if entry.is_symlink():
                    os.symlink(entry.resolve(), dest)
                else:
                    _move_path(entry, dest, is_dir=is_dir)
                moved.append(f"{item_type}:{entry.name}")
            except OSError as e:
                errors.append(f"{item_type}:{entry.name}: {e}")

    return MigrateResult(tuple(moved), tuple(skipped), tuple(errors), tuple(broken))


def find_broken_links(claude_dir: os.PathLike[str] | str) -> list[str]:
    """Dangling symlinks under `<claude_dir>/{skills,commands,agents}`.

    Returns sorted ``"{item_type}:{name}"`` labels for symlinks whose target no
    longer exists (e.g. a vault that was deleted or moved). Missing subdirs are
    ignored. Read-only — nothing is deleted.
    """
    cd = Path(claude_dir)
    out: list[str] = []
    for sub, item_type in LINKABLE_TYPES:
        for entry in _iter_item_entries(cd / sub):
            if entry.is_symlink() and not entry.exists():
                out.append(f"{item_type}:{entry.name}")
    return sorted(out)


# ─── Enriched listing for the TUI ────────────────────────────────────────────


def list_vault_items_with_project_state(
    vault_dir: os.PathLike[str] | str,
    project_dir: os.PathLike[str] | str,
    global_dir: Optional[os.PathLike[str] | str] = None,
    agents_dir: Optional[os.PathLike[str] | str] = None,
    project_agents_dir: Optional[os.PathLike[str] | str] = None,
) -> list[VaultItem]:
    """`listVaultItems` enriched with project/global symlink state for the
    Extensions/Vault TUI tab.

    Vault-only by design: rows are what physically lives in the vault.
    Plugins are never vaulted (enabledPlugins, not symlinks) and live on the
    Plugins sub-tab; items existing only in `~/.claude/<sub>/` or
    `<project>/.claude/<sub>/` are surfaced on the Skills/Commands/Agents
    sub-tabs instead, where `i` imports them.

    When `agents_dir` (a `.agents` directory) is given, skills also get
    `is_agents_linked` — true only when `<agents_dir>/skills/<name>` is a
    symlink resolving to this vault item, so a foreign installer's symlink or a
    real dir does not read as our mirror. `project_agents_dir` (the project's
    `.agents`) fills `is_project_agents_linked` the same way."""
    items = list_vault_items(vault_dir)
    pd = Path(project_dir)
    gd = Path(global_dir) if global_dir else None
    ad = Path(agents_dir) if agents_dir else None
    pad = Path(project_agents_dir) if project_agents_dir else None
    claude_dir = pd / ".claude"

    for item in items:
        sub = _type_to_dir(item.type)
        link_path = claude_dir / sub / item.name
        item.is_linked = link_path.is_symlink() if link_path.exists() or link_path.is_symlink() else False
        if gd:
            g_link = gd / sub / item.name
            item.is_global_linked = g_link.is_symlink() if g_link.exists() or g_link.is_symlink() else False
        if ad and item.type == "skill":
            item.is_agents_linked = _agents_mirror_points_here(ad, item)
        if pad and item.type == "skill":
            item.is_project_agents_linked = _agents_mirror_points_here(pad, item)

    return items


def _agents_mirror_points_here(dot_agents_dir: Path, item: VaultItem) -> bool:
    """True only when `<dot_agents_dir>/skills/<name>` is a symlink resolving to
    this vault item — a foreign installer's link or a real dir is not ours."""
    a_link = dot_agents_dir / "skills" / item.name
    if not a_link.is_symlink():
        return False
    try:
        return os.path.realpath(a_link) == os.path.realpath(item.path)
    except OSError:
        return False


# ─── Marketplace ─────────────────────────────────────────────────────────────
#
# Sources are one of:
#   github:<owner>/<repo>     — clone via HTTPS or download tarball via API
#   git:<url>                 — clone an arbitrary git URL
#   dir:<absolute_path>       — point at an already-extracted directory
#
# Sync uses `git pull --ff-only` when the install dir is a git repo, or the
# GitHub tarball API otherwise. The plain GitHub repo+folder cases write a
# `.gcs-sha` file recording which commit was extracted.

import subprocess
import tempfile
import urllib.error
import urllib.request


GCS_SHA_FILE = ".gcs-sha"
DEFAULT_POOL_CONCURRENCY = 4


@dataclass(frozen=True)
class MarketplaceSource:
    """Tagged union. Exactly one of `repo`/`url`/`path` is set per `kind`."""
    kind: str  # "github" | "git" | "directory"
    repo: Optional[str] = None
    url: Optional[str] = None
    path: Optional[str] = None

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"source": self.kind}
        if self.repo is not None:
            out["repo"] = self.repo
        if self.url is not None:
            out["url"] = self.url
        if self.path is not None:
            out["path"] = self.path
        return out

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "MarketplaceSource":
        return cls(
            kind=str(data.get("source", "")),
            repo=data.get("repo"),
            url=data.get("url"),
            path=data.get("path"),
        )


@dataclass(frozen=True)
class MarketplaceInfo:
    name: str
    source: MarketplaceSource
    install_location: str
    last_updated: str


@dataclass(frozen=True)
class SyncMarketplaceResult:
    before: str
    after: str
    updated: bool


@dataclass(frozen=True)
class VersionInfo:
    current: str
    remote: str
    updatable: bool
    error: Optional[str] = None


def parse_marketplace_source(input_str: str) -> MarketplaceSource:
    """Mirror the TS parser. Bare `owner/repo` defaults to github."""
    if input_str.startswith("github:"):
        return MarketplaceSource(kind="github", repo=input_str[len("github:"):])
    if input_str.startswith("git:"):
        return MarketplaceSource(kind="git", url=input_str[len("git:"):])
    if input_str.startswith("dir:"):
        return MarketplaceSource(kind="directory", path=input_str[len("dir:"):])
    if "/" in input_str and ":" not in input_str:
        return MarketplaceSource(kind="github", repo=input_str)
    raise ValueError(f"Invalid source format: {input_str}. Use github:user/repo, git:url, or dir:/path")


def _iso_now() -> str:
    """RFC3339-ish UTC timestamp with millisecond precision."""
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def _read_known(km_path: os.PathLike[str] | str) -> dict[str, Any]:
    return read_json_dict(km_path)


def list_marketplaces(km_path: os.PathLike[str] | str) -> list[MarketplaceInfo]:
    data = _read_known(km_path)
    out: list[MarketplaceInfo] = []
    for name, entry in data.items():
        if not isinstance(entry, dict):
            continue
        src = entry.get("source")
        if not isinstance(src, dict):
            continue
        out.append(
            MarketplaceInfo(
                name=name,
                source=MarketplaceSource.from_json(src),
                install_location=str(entry.get("installLocation", "")),
                last_updated=str(entry.get("lastUpdated", "")),
            )
        )
    return out


def is_git_repo(directory: os.PathLike[str] | str) -> bool:
    return (Path(directory) / ".git").exists()


def read_sha_file(directory: os.PathLike[str] | str) -> Optional[str]:
    p = Path(directory) / GCS_SHA_FILE
    try:
        sha = p.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return sha or None


def _git(args: list[str], cwd: Optional[Path] = None) -> tuple[int, str, str]:
    """Run `git ...`, capture stdout/stderr. Returns (exit_code, stdout, stderr)."""
    try:
        proc = subprocess.run(
            args,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as e:
        return 127, "", f"git not found on PATH: {e}"
    return proc.returncode, proc.stdout, proc.stderr


def _git_short_hash(directory: os.PathLike[str] | str) -> str:
    code, out, err = _git(["git", "-C", str(directory), "rev-parse", "--short", "HEAD"])
    if code != 0:
        raise RuntimeError(f"git rev-parse failed in {directory} (exit {code}): {err.strip()}")
    h = out.strip()
    if not h:
        raise RuntimeError(f"git rev-parse returned empty in {directory}")
    return h


def _fetch_github_head_sha(repo: str) -> str:
    """GET https://api.github.com/repos/<owner/repo>/commits/HEAD with the
    sha media type to receive just the commit hash."""
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/commits/HEAD",
        headers={"Accept": "application/vnd.github.sha"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"GitHub API error: {e.code} {e.reason}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"GitHub API error: {e.reason}") from e
    return body.strip()


def _is_within_dir(path: Path, base: Path) -> bool:
    """True when `path` (resolved) is `base` itself or nested under it."""
    try:
        path.resolve().relative_to(base.resolve())
        return True
    except ValueError:
        return False


def mask_env(env: dict) -> dict[str, str]:
    """Return `env` with every value replaced by a fixed redaction marker.

    MCP server env blocks routinely hold API tokens. `mcp info` and the TUI
    detail panel are exactly the surfaces shown during screen shares and pasted
    into issues, so the values never belong on screen. Key names are kept —
    knowing that `GITHUB_TOKEN` is configured is the diagnostic value; knowing
    its contents is not.
    """
    return {str(k): "••••••" for k in (env or {})}


def safe_child(base: os.PathLike[str] | str, name: str) -> Path:
    """Return `<base>/<name>`, refusing any `name` that is not a plain child.

    Extension names arrive from CLI flags (`skill link -n`), from
    `.axt-profile.json`, and from vault items — all of which a user can hand-
    edit. `Path(base) / name` happily accepts `../../pwn` or an absolute path
    and silently escapes the directory axt manages, turning link/unlink into an
    arbitrary symlink-drop and symlink-delete primitive (CWE-22).

    A name is a single path component: no separators, no `.`/`..`, not
    absolute, and it must land directly inside `base`.
    """
    if not name or name in (".", ".."):
        raise ValueError(f"Invalid name: {name!r}")
    if os.sep in name or (os.altsep and os.altsep in name) or "/" in name:
        raise ValueError(f"Name must not contain a path separator: {name!r}")
    if Path(name).is_absolute() or Path(name).anchor:
        raise ValueError(f"Name must not be an absolute path: {name!r}")
    base_path = Path(base)
    child = base_path / name
    # Compare parents, not the child itself: the child may be a symlink whose
    # target is legitimately elsewhere (that is the whole point of the vault).
    if child.parent.resolve() != base_path.resolve():
        raise ValueError(f"Name escapes {base_path}: {name!r}")
    return child


def _safe_tar_extractall(tf, dest: Path) -> None:
    """Extract every member of `tf` into `dest`, refusing any member whose
    resolved path — or symlink/hardlink target — escapes `dest`. Guards against
    `../` traversal, absolute member names, and link escapes (CWE-22). Prefers
    the stdlib hardened `data` filter on Python 3.12+, and otherwise validates
    each member's destination explicitly for 3.9–3.11."""
    import tarfile

    dest = dest.resolve()
    # Validate first, on every interpreter. The stdlib `data` filter keeps the
    # extraction inside `dest`, but it *sanitizes* rather than refuses — an
    # absolute member like `/abs/evil.txt` silently becomes `dest/abs/evil.txt`
    # on 3.12+ while 3.9–3.11 rejects it. Same input, two behaviours. Checking
    # up front makes a hostile archive an error everywhere; a legitimate
    # GitHub tarball never carries absolute or escaping members.
    for member in tf.getmembers():
        name = member.name
        if PurePosixPath(name).is_absolute() or ntpath.isabs(name):
            raise RuntimeError(f"Unsafe path in tarball: {name!r}")
        if not _is_within_dir(dest / name, dest):
            raise RuntimeError(f"Unsafe path in tarball: {name!r}")
        if member.issym() or member.islnk():
            link_dest = (dest / name).parent / member.linkname
            if not _is_within_dir(link_dest, dest):
                raise RuntimeError(
                    f"Unsafe link in tarball: {name!r} -> {member.linkname!r}"
                )
    if getattr(tarfile, "data_filter", None) is not None:  # Python 3.12+
        try:
            tf.extractall(dest, filter="data")
        except tarfile.FilterError as e:
            raise RuntimeError(f"Unsafe tarball member: {e}") from e
        return
    for member in tf.getmembers():
        if not _is_within_dir(dest / member.name, dest):
            raise RuntimeError(f"Unsafe path in tarball: {member.name!r}")
        if member.issym() or member.islnk():
            link_dest = (dest / member.name).parent / member.linkname
            if not _is_within_dir(link_dest, dest):
                raise RuntimeError(
                    f"Unsafe link in tarball: {member.name!r} -> {member.linkname!r}"
                )
    tf.extractall(dest)


def download_and_extract_tarball(repo: str, dest: os.PathLike[str] | str) -> str:
    """Download `<repo>` HEAD tarball, extract to `dest`, write `.gcs-sha`.
    Returns the full commit SHA."""
    import shutil
    import tarfile

    sha = _fetch_github_head_sha(repo)
    url = f"https://api.github.com/repos/{repo}/tarball/{sha}"
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})

    tmp_dir = Path(tempfile.mkdtemp(prefix="axt-tarball-"))
    try:
        archive = tmp_dir / "archive.tar.gz"
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                with archive.open("wb") as f:
                    shutil.copyfileobj(resp, f)
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"Tarball download failed: {e.code} {e.reason}") from e
        except urllib.error.URLError as e:
            raise RuntimeError(f"Tarball download failed: {e.reason}") from e

        extract = tmp_dir / "extract"
        extract.mkdir()
        with tarfile.open(archive, "r:gz") as tf:
            _safe_tar_extractall(tf, extract)

        entries = [p for p in extract.iterdir() if p.is_dir()]
        if not entries:
            raise RuntimeError("Tarball extracted empty")
        src_dir = entries[0]

        dest_path = Path(dest)
        if dest_path.exists():
            shutil.rmtree(dest_path)
        dest_path.mkdir(parents=True)
        for item in src_dir.iterdir():
            target = dest_path / item.name
            if item.is_dir():
                shutil.copytree(item, target)
            else:
                shutil.copy2(item, target)
        (dest_path / GCS_SHA_FILE).write_text(sha, encoding="utf-8")
        return sha
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def get_local_version(km_path: os.PathLike[str] | str, name: str) -> str:
    data = _read_known(km_path)
    entry = data.get(name)
    if not isinstance(entry, dict):
        return "?"
    src = MarketplaceSource.from_json(entry.get("source", {}))
    if src.kind == "directory":
        return "local"
    install = entry.get("installLocation", "")
    if is_git_repo(install):
        try:
            return _git_short_hash(install)
        except RuntimeError:
            return "error"
    sha = read_sha_file(install)
    return sha[:7] if sha else "unknown"


def get_marketplace_version(km_path: os.PathLike[str] | str, name: str) -> VersionInfo:
    data = _read_known(km_path)
    entry = data.get(name)
    if not isinstance(entry, dict):
        return VersionInfo(current="?", remote="?", updatable=False, error=f'"{name}" not found')
    src = MarketplaceSource.from_json(entry.get("source", {}))
    if src.kind == "directory":
        return VersionInfo(current="local", remote="local", updatable=False)
    install = entry.get("installLocation", "")

    if is_git_repo(install):
        try:
            current = _git_short_hash(install)
            code, _, err = _git(["git", "-C", install, "fetch", "--quiet"])
            if code != 0:
                return VersionInfo(current="?", remote="?", updatable=False, error=err.strip())
            code, out, err = _git(["git", "-C", install, "rev-parse", "--short", "@{u}"])
            if code != 0:
                return VersionInfo(current=current, remote="?", updatable=False, error=err.strip() or "no upstream")
            remote = out.strip()
            return VersionInfo(current=current, remote=remote, updatable=current != remote)
        except RuntimeError as e:
            return VersionInfo(current="?", remote="?", updatable=False, error=str(e))

    if src.kind == "github" and src.repo:
        try:
            local_sha = read_sha_file(install)
            current = local_sha[:7] if local_sha else "unknown"
            remote_sha = _fetch_github_head_sha(src.repo)
            remote = remote_sha[:7]
            return VersionInfo(current=current, remote=remote, updatable=current != remote)
        except RuntimeError as e:
            return VersionInfo(current="?", remote="?", updatable=False, error=str(e))

    return VersionInfo(current="?", remote="?", updatable=False, error="Non-git source without .git directory")


def add_marketplace(
    km_path: os.PathLike[str] | str,
    marketplaces_dir: os.PathLike[str] | str,
    name: str,
    source: MarketplaceSource,
) -> None:
    data = _read_known(km_path)
    if name in data:
        raise ValueError(f'Marketplace "{name}" already exists')

    if source.kind == "directory":
        if not source.path or not Path(source.path).exists():
            raise FileNotFoundError(f"Directory not found: {source.path}")
        install_location = source.path
    else:
        install_location = str(Path(marketplaces_dir) / name)
        if source.kind == "github":
            url = f"https://github.com/{source.repo}.git"
        elif source.kind == "git":
            url = source.url or ""
        else:
            raise ValueError(f"Unknown source kind: {source.kind}")
        code, _, err = _git(["git", "clone", "--depth", "1", url, install_location])
        if code != 0:
            raise RuntimeError(f"git clone failed (exit {code}): {err.strip()}")

    data[name] = {
        "source": source.to_json(),
        "installLocation": install_location,
        "lastUpdated": _iso_now(),
    }
    write_json_atomic(km_path, data)


def remove_marketplace(
    km_path: os.PathLike[str] | str,
    marketplaces_dir: os.PathLike[str] | str,
    name: str,
) -> None:
    import shutil
    data = _read_known(km_path)
    if name not in data:
        raise KeyError(f'Marketplace "{name}" not found')
    install_location = str(data[name].get("installLocation", ""))
    del data[name]
    write_json_atomic(km_path, data)
    # `startswith` made `.../marketplaces-backup` look like a child of
    # `.../marketplaces` and rmtree'd the user's sibling directory. Ownership is
    # a path containment question, not a string-prefix one.
    if install_location and _is_within_dir(Path(install_location), Path(marketplaces_dir)):
        shutil.rmtree(install_location, ignore_errors=True)


_KNOWN_MARKETPLACES_LOCK = threading.Lock()


def sync_marketplace(km_path: os.PathLike[str] | str, name: str) -> SyncMarketplaceResult:
    data = _read_known(km_path)
    entry = data.get(name)
    if not isinstance(entry, dict):
        raise KeyError(f'Marketplace "{name}" not found')
    src = MarketplaceSource.from_json(entry.get("source", {}))
    install = entry.get("installLocation", "")

    if src.kind == "directory":
        before = after = "local"
    elif is_git_repo(install):
        before = _git_short_hash(install)
        # The install dir is a managed cache: Claude Code's own updater
        # overwrites files in place WITHOUT committing, so the tree is
        # routinely dirty and `pull --ff-only` refuses to merge. Hard-sync
        # to the upstream head instead — local edits here are updater
        # artifacts, not user work.
        code, _, err = _git(["git", "-C", install, "fetch", "--quiet"])
        if code != 0:
            raise RuntimeError(f'git fetch failed for "{name}" (exit {code}): {err.strip()}')
        code, _, err = _git(["git", "-C", install, "reset", "--hard", "@{u}"])
        if code != 0:
            raise RuntimeError(f'git reset failed for "{name}" (exit {code}): {err.strip()}')
        after = _git_short_hash(install)
    elif src.kind == "github" and src.repo:
        local_sha = read_sha_file(install)
        before = local_sha[:7] if local_sha else "unknown"
        new_sha = download_and_extract_tarball(src.repo, install)
        after = new_sha[:7]
    else:
        raise RuntimeError(f'Cannot sync "{name}": not a git repo and not a github source')

    # Re-read under the lock: syncs of other marketplaces run in parallel
    # (axt update) and each rewrites this shared file; writing back the copy
    # read before the slow git/network step would drop their lastUpdated.
    with _KNOWN_MARKETPLACES_LOCK:
        data = _read_known(km_path)
        entry = data.get(name)
        if isinstance(entry, dict):
            entry["lastUpdated"] = _iso_now()
            write_json_atomic(km_path, data)
    return SyncMarketplaceResult(before=before, after=after, updated=before != after)


@dataclass(frozen=True)
class PooledError:
    item: Any
    error: Exception


@dataclass(frozen=True)
class PooledResult:
    results: dict[Any, Any]
    errors: tuple[PooledError, ...]


def pooled_map(
    items: list[Any],
    fn,
    *,
    concurrency: int = DEFAULT_POOL_CONCURRENCY,
    on_result=None,
    on_error=None,
) -> PooledResult:
    """Concurrent fan-out using ThreadPoolExecutor.

    The TS version is async-await with a shared queue; for Python's blocking
    git/urllib calls, threads are the natural primitive. Result order inside
    `results` is unspecified — recover via the input list when ordering
    matters.
    """
    from concurrent.futures import ThreadPoolExecutor

    results: dict[Any, Any] = {}
    errors: list[PooledError] = []
    workers = max(1, min(concurrency, len(items))) if items else 1
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(fn, item): item for item in items}
        for fut in futures:
            item = futures[fut]
            try:
                value = fut.result()
            except Exception as e:  # noqa: BLE001 — funnel into PooledError
                err = e if isinstance(e, Exception) else Exception(str(e))
                errors.append(PooledError(item=item, error=err))
                if on_error:
                    on_error(item, err)
            else:
                results[item] = value
                if on_result:
                    on_result(item, value)
    return PooledResult(results=results, errors=tuple(errors))


# ── Section 6: Usage Parsers ─────────────────────────────────────────────────
#
# Claude usage normalized into `UnifiedUsageEntry`:
#   Claude — JSONL per session under ~/.claude/projects/<proj>/<session>.jsonl
#            with mtime-based per-file cache at ~/.config/axt/cache/claude-usage.json
#
# Cache:
#   Claude per-file mtime cache (5-min validity).


# ─── Unified usage entry & rate limit ────────────────────────────────────────


PLATFORMS: tuple[str, ...] = ("claude",)


@dataclass(frozen=True)
class UnifiedUsageEntry:
    platform: str  # one of PLATFORMS
    model: str
    timestamp: str
    session_id: str
    project_path: str
    input_tokens: int
    output_tokens: int
    cache_write_tokens: int
    cache_read_tokens: int
    reasoning_tokens: int = 0
    tool_tokens: int = 0


@dataclass(frozen=True)
class RateLimitInfo:
    platform: str
    used_percent: float
    window_minutes: int
    resets_at: Optional[str]  # ISO string or None


@dataclass(frozen=True)
class RateLimitData:
    """Decoded `usage-snapshot.json` (Claude). Both five_hour/seven_day are
    optional. `None` percentages mean the snapshot is stale or absent."""
    five_hour: Optional[int]
    seven_day: Optional[int]
    five_hour_reset_at: Optional[datetime]
    seven_day_reset_at: Optional[datetime]


# ─── Claude usage parser + cache ─────────────────────────────────────────────


@dataclass(frozen=True)
class ClaudeUsageEntry:
    """Native Claude shape before normalization. Kept distinct so the cache
    on disk can roundtrip without ambiguity."""
    model: str
    input_tokens: int
    output_tokens: int
    cache_creation_tokens: int
    cache_read_tokens: int
    session_id: str
    project_path: str
    timestamp: str


def _ts_ms(iso: str) -> Optional[int]:
    """Parse an ISO timestamp into ms since epoch, or None if unparseable."""
    if not iso:
        return None
    try:
        # Python 3.11+ accepts trailing 'Z' in fromisoformat; older versions
        # need it replaced.
        s = iso.replace("Z", "+00:00") if iso.endswith("Z") else iso
        dt = datetime.fromisoformat(s)
        return int(dt.timestamp() * 1000)
    except (ValueError, TypeError):
        return None


def parse_claude_jsonl(file_path: os.PathLike[str] | str) -> list[ClaudeUsageEntry]:
    """Iterate each line, yield `assistant` records' usage block."""
    p = Path(file_path)
    project_path = p.parent.name
    out: list[ClaudeUsageEntry] = []
    try:
        with p.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict) or rec.get("type") != "assistant":
                    continue
                msg = rec.get("message")
                if not isinstance(msg, dict):
                    continue
                usage = msg.get("usage")
                if not isinstance(usage, dict):
                    continue
                out.append(
                    ClaudeUsageEntry(
                        model=str(msg.get("model") or "unknown"),
                        input_tokens=int(usage.get("input_tokens") or 0),
                        output_tokens=int(usage.get("output_tokens") or 0),
                        cache_creation_tokens=int(usage.get("cache_creation_input_tokens") or 0),
                        cache_read_tokens=int(usage.get("cache_read_input_tokens") or 0),
                        session_id=str(rec.get("sessionId") or ""),
                        project_path=project_path,
                        timestamp=str(rec.get("timestamp") or ""),
                    )
                )
    except OSError:
        pass
    return out


def filter_by_timestamp_ms(
    entries: list,
    since_ms: Optional[int],
    until_ms: Optional[int],
    *,
    key=lambda e: e.timestamp,
) -> list:
    """Claude semantics: millisecond compare via parsed timestamp."""
    if since_ms is None and until_ms is None:
        return entries
    out = []
    for e in entries:
        ts = _ts_ms(key(e))
        if ts is None:
            continue
        if since_ms is not None and ts < since_ms:
            continue
        if until_ms is not None and ts > until_ms:
            continue
        out.append(e)
    return out


def filter_by_date_string(
    entries: list,
    since: Optional[str],
    until: Optional[str],
    *,
    key=lambda e: e.timestamp,
) -> list:
    """YYYY-MM-DD prefix compare (10-char string slice)."""
    if not since and not until:
        return entries
    out = []
    for e in entries:
        date = key(e)[:10]
        if since and date < since:
            continue
        if until and date > until:
            continue
        out.append(e)
    return out


# ─── Cache helpers ───────────────────────────────────────────────────────────


CACHE_DIR_FOR_USAGE: Path = AXT_CONFIG_DIR / "cache"


def _cache_path(platform: str) -> Path:
    return CACHE_DIR_FOR_USAGE / f"{platform}-usage.json"


def _file_mtime_ms(path: os.PathLike[str] | str) -> float:
    try:
        return Path(path).stat().st_mtime * 1000
    except OSError:
        return 0.0


def load_cached_usage(platform: str) -> dict[str, Any]:
    return read_json(
        _cache_path(platform),
        fallback={"version": 1, "lastUpdated": "", "files": {}},
    )


def save_cached_usage(platform: str, cache: dict[str, Any]) -> None:
    cache["lastUpdated"] = _iso_now()
    write_json_atomic(_cache_path(platform), cache, compact=True, backup=False)


def is_cache_valid(cache: dict[str, Any], max_age_ms: int = 5 * 60 * 1000) -> bool:
    last_updated = cache.get("lastUpdated")
    if not last_updated:
        return False
    ts = _ts_ms(last_updated)
    if ts is None:
        return False
    age = int(datetime.now(timezone.utc).timestamp() * 1000) - ts
    return age < max_age_ms


# Compact cache schema (version 2). The verbose v1 layout repeated 8 string
# keys + the 36-char sessionId + the projectPath on *every* one of ~180k
# entries, then pretty-printed it — ~70MB on a heavy user. v2 strips that:
#
#   - projectPath is the file's parent dir name → derived from the key, not stored.
#   - model strings and sessionIds are interned into top-level `models` /
#     `sessions` tables (append-only, so indices stay stable across the
#     incremental per-file refresh that keeps unchanged files' rows verbatim).
#   - each entry is a positional row
#     [modelIdx, sessionIdx, in, out, cacheCreate, cacheRead, ts].
#   - written minified (see save_cached_usage).
#
# Net effect on the same data: ~70MB → ~10MB, with zero loss of queryable
# history (every session, however old, is still retained).

CLAUDE_CACHE_VERSION = 2


def _intern(value: str, table: list[str], index: dict[str, int]) -> int:
    i = index.get(value)
    if i is None:
        i = len(table)
        table.append(value)
        index[value] = i
    return i


def _lookup(idx: Any, table: list[str], default: str = "") -> str:
    if isinstance(idx, int) and 0 <= idx < len(table):
        return table[idx]
    return default


def _encode_claude_file(
    entries: list[ClaudeUsageEntry],
    mtime: float,
    models: list[str],
    model_index: dict[str, int],
    sessions: list[str],
    session_index: dict[str, int],
) -> dict[str, Any]:
    """Encode one session file's entries into the compact v2 file object.

    projectPath is the file's parent dir name, recovered on decode — never
    stored. model/sessionId go through the shared intern tables.
    """
    rows = [
        [
            _intern(e.model, models, model_index),
            _intern(e.session_id, sessions, session_index),
            e.input_tokens,
            e.output_tokens,
            e.cache_creation_tokens,
            e.cache_read_tokens,
            e.timestamp,
        ]
        for e in entries
    ]
    return {"m": mtime, "e": rows}


def _decode_claude_file(
    abs_path: str,
    fdict: dict[str, Any],
    models: list[str],
    sessions: list[str],
) -> list[ClaudeUsageEntry]:
    """Inverse of `_encode_claude_file`. projectPath is recovered from the key."""
    project_path = Path(abs_path).parent.name
    out: list[ClaudeUsageEntry] = []
    for row in fdict.get("e") or []:
        try:
            mi, si, in_tok, out_tok, cc, cr, ts = row
        except (ValueError, TypeError):
            continue
        out.append(
            ClaudeUsageEntry(
                model=_lookup(mi, models, "unknown"),
                input_tokens=int(in_tok or 0),
                output_tokens=int(out_tok or 0),
                cache_creation_tokens=int(cc or 0),
                cache_read_tokens=int(cr or 0),
                session_id=_lookup(si, sessions, ""),
                project_path=project_path,
                timestamp=str(ts or ""),
            )
        )
    return out


def load_all_claude_usage(
    projects_dir: os.PathLike[str] | str,
    *,
    since: Optional[str] = None,
    until: Optional[str] = None,
    project: Optional[str] = None,
    force_refresh: bool = False,
) -> list[ClaudeUsageEntry]:
    """Cached per-file Claude loader.

    Cache shape (v2, compact):
      { version: 2, lastUpdated, projectsDir,
        models: [<model>, ...], sessions: [<sessionId>, ...],
        files: { <abs>: { m: <mtime>, e: [[modelIdx, sessionIdx, in, out,
                          cacheCreate, cacheRead, ts], ...] } } }
    A cache written by an older version (or for a different projectsDir) is
    discarded and rebuilt; no migration of stale rows is attempted.
    """
    projects_dir = str(projects_dir)
    since_ms = _ts_ms(since) if since else None
    until_ms = _ts_ms(until) if until else None

    cache = load_cached_usage("claude")
    stale = (
        cache.get("version") != CLAUDE_CACHE_VERSION
        or cache.get("projectsDir") != projects_dir
    )
    if stale:
        cache = {
            "version": CLAUDE_CACHE_VERSION,
            "lastUpdated": "",
            "projectsDir": projects_dir,
            "models": [],
            "sessions": [],
            "files": {},
        }

    models: list[str] = cache.setdefault("models", [])
    sessions: list[str] = cache.setdefault("sessions", [])
    file_cache: dict[str, dict[str, Any]] = cache.setdefault("files", {})

    if not stale and not force_refresh and is_cache_valid(cache):
        all_cached: list[ClaudeUsageEntry] = []
        for abs_path, fdict in file_cache.items():
            all_cached.extend(_decode_claude_file(abs_path, fdict, models, sessions))
        return _claude_filter(all_cached, since_ms, until_ms, project)

    pd = Path(projects_dir)
    if not pd.exists() or not pd.is_dir():
        return []

    # Glob `*/*.jsonl` (one level deep, like the TS `*/*.jsonl` pattern).
    files = sorted(str(f) for f in pd.glob("*/*.jsonl"))
    if not files:
        return []

    changed = False
    model_index: dict[str, int] = {m: i for i, m in enumerate(models)}
    session_index: dict[str, int] = {s: i for i, s in enumerate(sessions)}

    for file_path in files:
        proj_name = Path(file_path).parent.name
        if project and proj_name != project:
            continue
        mtime = _file_mtime_ms(file_path)
        cached_file = file_cache.get(file_path)
        if cached_file and float(cached_file.get("m", 0)) >= mtime:
            continue
        entries = parse_claude_jsonl(file_path)
        file_cache[file_path] = _encode_claude_file(
            entries, mtime, models, model_index, sessions, session_index
        )
        changed = True

    if changed:
        save_cached_usage("claude", cache)

    all_entries: list[ClaudeUsageEntry] = []
    for abs_path, fdict in file_cache.items():
        all_entries.extend(_decode_claude_file(abs_path, fdict, models, sessions))
    return _claude_filter(all_entries, since_ms, until_ms, project)


def _claude_filter(
    entries: list[ClaudeUsageEntry],
    since_ms: Optional[int],
    until_ms: Optional[int],
    project: Optional[str],
) -> list[ClaudeUsageEntry]:
    if project:
        entries = [e for e in entries if e.project_path == project]
    return filter_by_timestamp_ms(entries, since_ms, until_ms)


# ─── Rate-limit snapshot ─────────────────────────────────────────────────────


def _parse_percent(value: Any) -> Optional[int]:
    if not isinstance(value, (int, float)):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if not (v == v):  # NaN check
        return None
    return round(max(0.0, min(100.0, v)))


def _parse_date(value: Any) -> Optional[datetime]:
    if isinstance(value, (int, float)) and value > 0:
        ms = value if value > 1e12 else value * 1000
        try:
            return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
        except (OSError, ValueError, OverflowError):
            return None
    if isinstance(value, str) and value.strip():
        try:
            s = value.replace("Z", "+00:00") if value.endswith("Z") else value
            return datetime.fromisoformat(s)
        except ValueError:
            return None
    return None


def read_rate_limits(
    snapshot_path: os.PathLike[str] | str,
    *,
    freshness_ms: int = 5 * 60 * 1000,
) -> Optional[RateLimitData]:
    """Read `usage-snapshot.json`. Returns `None` if missing, malformed, or
    stale (older than `freshness_ms`)."""
    p = Path(snapshot_path)
    try:
        raw = p.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        snap = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(snap, dict):
        return None

    updated_at = _parse_date(snap.get("updated_at"))
    if not updated_at:
        return None
    age_ms = int((datetime.now(timezone.utc) - updated_at).total_seconds() * 1000)
    if age_ms > freshness_ms:
        return None

    five = snap.get("five_hour") or {}
    seven = snap.get("seven_day") or {}
    five_pct = _parse_percent(five.get("used_percentage") if isinstance(five, dict) else None)
    seven_pct = _parse_percent(seven.get("used_percentage") if isinstance(seven, dict) else None)
    if five_pct is None and seven_pct is None:
        return None
    return RateLimitData(
        five_hour=five_pct,
        seven_day=seven_pct,
        five_hour_reset_at=_parse_date(five.get("resets_at") if isinstance(five, dict) else None),
        seven_day_reset_at=_parse_date(seven.get("resets_at") if isinstance(seven, dict) else None),
    )


# ─── Unified loader + claude→unified adapter ─────────────────────────────────


def claude_to_unified(e: ClaudeUsageEntry) -> UnifiedUsageEntry:
    return UnifiedUsageEntry(
        platform="claude",
        model=e.model,
        timestamp=e.timestamp,
        session_id=e.session_id,
        project_path=e.project_path,
        input_tokens=e.input_tokens,
        output_tokens=e.output_tokens,
        cache_write_tokens=e.cache_creation_tokens,
        cache_read_tokens=e.cache_read_tokens,
        reasoning_tokens=0,
        tool_tokens=0,
    )


def _unified_to_claude(e: UnifiedUsageEntry) -> ClaudeUsageEntry:
    """Inverse of :func:`claude_to_unified` — adapter for aggregators
    (``aggregate_daily``, ``aggregate_by_session``, ``compute_blocks``)
    that operate on the Claude shape. Used by the CLI usage subcommands
    and the TUI Usage tab.
    """
    return ClaudeUsageEntry(
        model=e.model,
        input_tokens=e.input_tokens,
        output_tokens=e.output_tokens,
        cache_creation_tokens=e.cache_write_tokens,
        cache_read_tokens=e.cache_read_tokens,
        session_id=e.session_id,
        project_path=e.project_path,
        timestamp=e.timestamp,
    )


def load_unified_usage(
    *,
    claude_projects_dir: os.PathLike[str] | str,
    since: Optional[str] = None,
    until: Optional[str] = None,
    project: Optional[str] = None,
    force_refresh: bool = False,
) -> list[UnifiedUsageEntry]:
    """Load Claude usage, normalize to UnifiedUsageEntry, and sort by ts."""
    entries: list[UnifiedUsageEntry] = []
    try:
        claude_entries = load_all_claude_usage(
            claude_projects_dir,
            since=since,
            until=until,
            project=project,
            force_refresh=force_refresh,
        )
        entries += [claude_to_unified(e) for e in claude_entries]
    except OSError:
        pass
    return sorted(entries, key=lambda e: e.timestamp)


# ─── Aggregation: daily / session / 5-hour blocks ────────────────────────────


@dataclass(frozen=True)
class DailyUsage:
    date: str  # YYYY-MM-DD (in caller's timezone)
    sessions: int
    models: tuple[str, ...]
    input_tokens: int
    output_tokens: int
    cache_creation_tokens: int
    cache_read_tokens: int


@dataclass(frozen=True)
class SessionUsage:
    session_id: str
    project_path: str
    models: tuple[str, ...]
    input_tokens: int
    output_tokens: int
    cache_creation_tokens: int
    cache_read_tokens: int
    first_timestamp: str
    last_timestamp: str
    message_count: int


@dataclass(frozen=True)
class BlockUsage:
    start_time: str  # ISO
    end_time: str  # ISO
    duration_hours: int  # always 5
    total_tokens: int
    input_tokens: int
    output_tokens: int
    cache_creation_tokens: int
    cache_read_tokens: int
    is_active: bool
    burn_rate_per_min: Optional[float]
    cost: float = 0.0  # USD, summed per-entry via the pricing table (model-aware)


def _date_in_tz(iso: str, tz: str) -> str:
    """Convert ISO timestamp to YYYY-MM-DD in `tz`. Falls back to UTC slice."""
    try:
        from zoneinfo import ZoneInfo
    except ImportError:  # Python 3.8 lacks zoneinfo, fall back to UTC.
        return iso[:10]
    try:
        s = iso.replace("Z", "+00:00") if iso.endswith("Z") else iso
        dt = datetime.fromisoformat(s)
        return dt.astimezone(ZoneInfo(tz)).strftime("%Y-%m-%d")
    except (ValueError, KeyError, Exception):  # noqa: BLE001
        return iso[:10]


def _today_in_tz(tz: str) -> str:
    """Today's date (YYYY-MM-DD) in `tz`. Falls back to UTC on errors."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(tz)).strftime("%Y-%m-%d")
    except Exception:  # noqa: BLE001
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _days_ago_in_tz(days: int, tz: str) -> str:
    """The date (YYYY-MM-DD) `days` days before now in `tz` — the counterpart
    of `_today_in_tz` so period cutoffs compare against `_date_in_tz` dates
    in the same timezone. Falls back to UTC on errors."""
    try:
        from zoneinfo import ZoneInfo
        return (datetime.now(ZoneInfo(tz)) - timedelta(days=days)).strftime("%Y-%m-%d")
    except Exception:  # noqa: BLE001
        return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")


def aggregate_daily(entries: list[ClaudeUsageEntry], timezone_name: str) -> list[DailyUsage]:
    buckets: dict[str, dict[str, Any]] = {}
    for e in entries:
        date = _date_in_tz(e.timestamp, timezone_name)
        b = buckets.setdefault(
            date,
            {
                "input": 0,
                "output": 0,
                "cw": 0,
                "cr": 0,
                "sessions": set(),
                "models": set(),
            },
        )
        b["input"] += e.input_tokens
        b["output"] += e.output_tokens
        b["cw"] += e.cache_creation_tokens
        b["cr"] += e.cache_read_tokens
        b["sessions"].add(e.session_id)
        b["models"].add(e.model)
    return [
        DailyUsage(
            date=date,
            sessions=len(b["sessions"]),
            models=tuple(sorted(b["models"])),
            input_tokens=b["input"],
            output_tokens=b["output"],
            cache_creation_tokens=b["cw"],
            cache_read_tokens=b["cr"],
        )
        for date, b in sorted(buckets.items())
    ]


def aggregate_by_session(entries: list[ClaudeUsageEntry]) -> list[SessionUsage]:
    buckets: dict[str, dict[str, Any]] = {}
    for e in entries:
        b = buckets.setdefault(
            e.session_id,
            {
                "project": e.project_path,
                "models": set(),
                "input": 0,
                "output": 0,
                "cw": 0,
                "cr": 0,
                "count": 0,
                "timestamps": [],
            },
        )
        b["input"] += e.input_tokens
        b["output"] += e.output_tokens
        b["cw"] += e.cache_creation_tokens
        b["cr"] += e.cache_read_tokens
        b["count"] += 1
        b["models"].add(e.model)
        b["timestamps"].append(e.timestamp)
    out: list[SessionUsage] = []
    for sid, b in buckets.items():
        ts_sorted = sorted(b["timestamps"])
        out.append(
            SessionUsage(
                session_id=sid,
                project_path=b["project"],
                models=tuple(sorted(b["models"])),
                input_tokens=b["input"],
                output_tokens=b["output"],
                cache_creation_tokens=b["cw"],
                cache_read_tokens=b["cr"],
                first_timestamp=ts_sorted[0] if ts_sorted else "",
                last_timestamp=ts_sorted[-1] if ts_sorted else "",
                message_count=b["count"],
            )
        )
    return out


BLOCK_HOURS = 5
BLOCK_MS = BLOCK_HOURS * 60 * 60 * 1000


def compute_blocks(entries: list[ClaudeUsageEntry], timezone_name: str) -> list[BlockUsage]:
    """5-hour billing blocks anchored to actual activity.

    Anthropic's 5h window opens with the first request after the previous
    window lapses — it is NOT aligned to wall-clock boundaries. Mirror that
    (ccusage-style): entries sort by timestamp; the first one opens a block
    at its timestamp floored to the hour (UTC) running ``BLOCK_MS``; an entry
    at or past the block's end opens the next block anchored the same way.
    `timezone_name` is accepted for API parity but unused (anchoring is UTC).
    """
    del timezone_name  # noqa: F841 — TS signature parity only

    stamped: list[tuple[int, ClaudeUsageEntry]] = []
    for e in entries:
        ts_ms = _ts_ms(e.timestamp)
        if ts_ms is not None:
            stamped.append((ts_ms, e))
    if not stamped:
        return []
    stamped.sort(key=lambda te: te[0])

    hour_ms = 60 * 60 * 1000
    groups: list[tuple[int, list[ClaudeUsageEntry]]] = []
    block_start = -1
    block_entries: list[ClaudeUsageEntry] = []
    for ts_ms, e in stamped:
        if block_start < 0 or ts_ms >= block_start + BLOCK_MS:
            if block_entries:
                groups.append((block_start, block_entries))
            block_start = ts_ms - (ts_ms % hour_ms)  # floor to the hour
            block_entries = []
        block_entries.append(e)
    groups.append((block_start, block_entries))

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    blocks: list[BlockUsage] = []
    for window_start, window_entries in groups:
        window_end = window_start + BLOCK_MS
        start_iso = datetime.fromtimestamp(window_start / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        end_iso = datetime.fromtimestamp(window_end / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z")

        total_input = sum(e.input_tokens for e in window_entries)
        total_output = sum(e.output_tokens for e in window_entries)
        total_cw = sum(e.cache_creation_tokens for e in window_entries)
        total_cr = sum(e.cache_read_tokens for e in window_entries)
        total = total_input + total_output + total_cw + total_cr
        total_cost = sum(
            calculate_cost(
                TokenUsage(e.input_tokens, e.output_tokens, e.cache_creation_tokens, e.cache_read_tokens),
                e.model,
            )
            for e in window_entries
        )

        is_active = window_start <= now_ms < window_end
        burn: Optional[float] = None
        if is_active:
            elapsed_min = (now_ms - window_start) / 60_000
            burn = total / elapsed_min if elapsed_min > 0 else None

        blocks.append(
            BlockUsage(
                start_time=start_iso,
                end_time=end_iso,
                duration_hours=BLOCK_HOURS,
                total_tokens=total,
                input_tokens=total_input,
                output_tokens=total_output,
                cache_creation_tokens=total_cw,
                cache_read_tokens=total_cr,
                is_active=is_active,
                burn_rate_per_min=burn,
                cost=total_cost,
            )
        )
    blocks.sort(key=lambda b: b.start_time)
    return blocks


# ── Section 7: Pricing, Plans & Config ───────────────────────────────────────
#
# Pricing lives in `pricing.json` (shipped as package data next to this
# module) so updates don't require source edits. Looked up by exact model
# id with a `startswith` fallback for versioned model strings
# ("gpt-5-2026-01-01" → "gpt-5").


@dataclass(frozen=True)
class ModelPricing:
    """Per-million-token rates in USD."""
    input: float
    output: float
    cache_write: float
    cache_read: float
    context_window: Optional[int] = None


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int
    output_tokens: int
    cache_creation_tokens: int = 0
    cache_read_tokens: int = 0


_PRICING_FILE = Path(__file__).resolve().parent / "pricing.json"
_PRICING_CACHE: Optional[dict[str, ModelPricing]] = None


def _pricing_table() -> dict[str, ModelPricing]:
    """Lazy-load pricing.json (shipped as package data next to this module)."""
    global _PRICING_CACHE
    if _PRICING_CACHE is not None:
        return _PRICING_CACHE
    data = read_json(_PRICING_FILE, fallback={"models": {}})
    table: dict[str, ModelPricing] = {}
    for model_id, fields in (data.get("models") or {}).items():
        if not isinstance(fields, dict):
            continue
        table[model_id] = ModelPricing(
            input=float(fields.get("input", 0)),
            output=float(fields.get("output", 0)),
            cache_write=float(fields.get("cacheWrite", 0)),
            cache_read=float(fields.get("cacheRead", 0)),
            context_window=int(fields["contextWindow"]) if "contextWindow" in fields else None,
        )
    _PRICING_CACHE = table
    return table


def reload_pricing_table() -> None:
    """For tests / hot reloads."""
    global _PRICING_CACHE
    _PRICING_CACHE = None


def get_model_pricing(model_id: str) -> Optional[ModelPricing]:
    table = _pricing_table()
    direct = table.get(model_id)
    if direct is not None:
        return direct
    # Prefix match: longest-key-first so `claude-opus-4-7-r1` prefers
    # `claude-opus-4-7` over `claude-opus-4`.
    for key in sorted(table.keys(), key=len, reverse=True):
        if model_id.startswith(key):
            return table[key]
    return None


def get_context_window_size(model_id: str) -> Optional[int]:
    p = get_model_pricing(model_id)
    return p.context_window if p else None


# Fallback when the live model can't be determined. Kept as the current
# latest Claude model so a fresh machine with no transcripts still reads sane.
DEFAULT_MODEL = "claude-opus-4-8"


def _is_real_model(model: str) -> bool:
    """A concrete model id, not the ``unknown`` placeholder or a synthetic
    marker like ``<synthetic>`` that the transcript occasionally records."""
    return bool(model) and model != "unknown" and not model.startswith("<")


def _encode_project_dir_name(project_dir: os.PathLike[str] | str) -> str:
    """Encode an absolute project path to its Claude Code projects-dir name:
    ``/`` and ``.`` both collapse to ``-`` and the leading dash is preserved
    (e.g. ``/Users/x/p.y`` → ``-Users-x-p-y``). Inverse of
    :func:`_decode_project_dir_name`."""
    return str(Path(project_dir)).replace("/", "-").replace(".", "-")


def _project_transcript_dir(project_dir: os.PathLike[str] | str) -> Optional[Path]:
    """Claude transcript dir for a project path, or None if absent.

    Claude Code stores each project's transcripts under ``PATHS.projects``
    in a dir whose name is the absolute path with ``/`` and ``.`` collapsed
    to ``-`` (the inverse of :func:`_decode_project_dir_name`).
    """
    d = Path(PATHS.projects) / _encode_project_dir_name(project_dir)
    return d if d.is_dir() else None


def _latest_transcript_model(search_dir: "Optional[Path]" = None) -> Optional[str]:
    """Best real model id from the most-recently-modified Claude transcript
    under ``search_dir`` (defaults to all of ``PATHS.projects``).

    axt runs as a separate process and can't see the live session, so the
    newest ``.jsonl`` is the closest proxy for "what model am I running
    right now". OSError-safe; returns None when no usable transcript exists.
    """
    try:
        root = search_dir if search_dir is not None else Path(PATHS.projects)
        newest: Optional[Path] = None
        newest_mtime = -1.0
        for p in root.rglob("*.jsonl"):
            try:
                mtime = p.stat().st_mtime
            except OSError:
                continue
            if mtime > newest_mtime:
                newest_mtime, newest = mtime, p
        if newest is None:
            return None
        for e in reversed(parse_claude_jsonl(newest)):
            if _is_real_model(e.model):
                return e.model
    except OSError:
        return None
    return None


def detect_current_model(
    entries: Optional[Sequence[UnifiedUsageEntry]] = None,
    project_dir: "Optional[os.PathLike[str] | str]" = None,
) -> str:
    """Best-effort detection of the model currently in use.

    Priority: ``ANTHROPIC_MODEL`` env override (explicit user intent) → the
    newest transcript in *this* project's dir (``project_dir``) → most recent
    usable entry from ``entries`` → newest transcript anywhere →
    :data:`DEFAULT_MODEL`.

    Scoping to ``project_dir`` first matters because both ``entries`` (loaded
    across all projects) and the global transcript scan can surface a
    *different* project's concurrent session — axt is launched from one
    project, and that project's session is what the user means by "current".
    """
    env = os.environ.get("ANTHROPIC_MODEL")
    if env:
        return env
    if project_dir is not None:
        tdir = _project_transcript_dir(project_dir)
        if tdir is not None:
            scoped = _latest_transcript_model(tdir)
            if scoped:
                return scoped
    if entries:
        for e in reversed(list(entries)):
            if _is_real_model(getattr(e, "model", "")):
                return e.model
    scanned = _latest_transcript_model()
    if scanned:
        return scanned
    return DEFAULT_MODEL


def calculate_cost(usage: TokenUsage, model_id: str) -> float:
    p = get_model_pricing(model_id)
    if p is None:
        return 0.0
    per_m = 1_000_000
    return (
        (usage.input_tokens / per_m) * p.input
        + (usage.output_tokens / per_m) * p.output
        + (usage.cache_creation_tokens / per_m) * p.cache_write
        + (usage.cache_read_tokens / per_m) * p.cache_read
    )


def calculate_cache_savings(usage: TokenUsage, model_id: str) -> float:
    """USD saved by serving `usage.cache_read_tokens` from cache instead of
    paying the full input rate for them. Cache writes cost more than plain
    input (recouped only across later reads), so they're excluded here."""
    p = get_model_pricing(model_id)
    if p is None:
        return 0.0
    per_m = 1_000_000
    return (usage.cache_read_tokens / per_m) * (p.input - p.cache_read)


def find_unpriced_models(entries: Sequence[Any]) -> dict[str, int]:
    """Model id → entry count for usage entries whose model has no pricing.json
    row. Such entries contribute $0 to every cost aggregate, so callers should
    surface the gap instead of presenting a silently understated total."""
    out: dict[str, int] = {}
    for e in entries:
        model = getattr(e, "model", "")
        if not _is_real_model(model):
            continue
        if get_model_pricing(model) is None:
            out[model] = out.get(model, 0) + 1
    return out


def convert_currency(amount: float, from_ccy: str, to_ccy: str, exchange_rate: float) -> float:
    """Convert between USD and KRW; passthrough otherwise."""
    if from_ccy == to_ccy:
        return amount
    if from_ccy == "usd" and to_ccy == "krw":
        return amount * exchange_rate
    if from_ccy == "krw" and to_ccy == "usd":
        return amount / exchange_rate if exchange_rate else amount
    return amount


# ─── Plans ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PlanConfig:
    plan: str
    monthly_cost: float
    billing_cycle_start: int = 1
    daily_request_limit: Optional[int] = None


@dataclass(frozen=True)
class PlanUsage:
    plan: str
    monthly_cost: float
    current_period_cost: float
    projected_monthly_cost: float
    days_elapsed: int
    days_remaining: int
    daily_avg_cost: float


def project_monthly_cost(current_cost: float, days_elapsed: int, total_days: int) -> float:
    if days_elapsed <= 0:
        return 0.0
    daily_avg = current_cost / days_elapsed
    return daily_avg * total_days


def compute_plan_usage(
    config: PlanConfig,
    current_cost: float,
    days_elapsed: int,
    total_days: int,
) -> PlanUsage:
    daily_avg = current_cost / days_elapsed if days_elapsed > 0 else 0.0
    days_remaining = max(0, total_days - days_elapsed)
    projected = project_monthly_cost(current_cost, days_elapsed, total_days)
    return PlanUsage(
        plan=config.plan,
        monthly_cost=config.monthly_cost,
        current_period_cost=current_cost,
        projected_monthly_cost=projected,
        days_elapsed=days_elapsed,
        days_remaining=days_remaining,
        daily_avg_cost=daily_avg,
    )


def get_days_in_billing_period(billing_start: int, now: Optional[datetime] = None) -> tuple[int, int]:
    """Return (elapsed_days, total_days) for the current billing cycle.

    `billing_start` is a day-of-month [1..28]. The cycle that contains `now`
    starts on the most recent occurrence of that day. Total days = exact
    length of that cycle (UTC).
    """
    n = now or datetime.now(timezone.utc)
    n_utc = n.astimezone(timezone.utc)
    year, month = n_utc.year, n_utc.month
    period_start = datetime(year, month, min(billing_start, 28), tzinfo=timezone.utc)
    if period_start > n_utc:
        # Roll back one month.
        if month == 1:
            period_start = datetime(year - 1, 12, min(billing_start, 28), tzinfo=timezone.utc)
        else:
            period_start = datetime(year, month - 1, min(billing_start, 28), tzinfo=timezone.utc)
    # End of cycle = period_start + 1 month.
    if period_start.month == 12:
        period_end = datetime(period_start.year + 1, 1, period_start.day, tzinfo=timezone.utc)
    else:
        period_end = datetime(period_start.year, period_start.month + 1, period_start.day, tzinfo=timezone.utc)
    total = round((period_end - period_start).total_seconds() / 86400)
    elapsed = max(0, int((n_utc - period_start).total_seconds() // 86400))
    return elapsed, total


# ─── User config ─────────────────────────────────────────────────────────────


# Standard monthly USD price per Claude subscription tier. Used both as the
# fallback cost when none is saved and as the value auto-detection writes when
# it resolves a plan from `~/.claude.json`.
_CLAUDE_TIER_COSTS: dict[str, float] = {
    "free": 0.0,
    "pro": 20.0,
    "max-5x": 100.0,
    "max-20x": 200.0,
    "team": 30.0,
    "enterprise": 0.0,
}


def parse_rate_limit_tier(tier: Any) -> Optional[tuple[str, float]]:
    """Normalize a Claude ``*RateLimitTier`` string into (plan_label, monthly_cost).

    Examples::

        "default_claude_max_20x" → ("max-20x", 200.0)
        "default_claude_max_5x"  → ("max-5x", 100.0)
        "default_claude_pro"     → ("pro", 20.0)

    Returns ``None`` when the tier is empty or unrecognized.
    """
    if not isinstance(tier, str) or not tier:
        return None
    t = tier.lower()
    m = re.search(r"max[_-](\d+)x", t)
    if m:
        label = f"max-{m.group(1)}x"
        return label, _CLAUDE_TIER_COSTS.get(label, 0.0)
    for key in ("pro", "team", "enterprise", "free"):
        if key in t:
            return key, _CLAUDE_TIER_COSTS.get(key, 0.0)
    return None


def detect_claude_plan(
    claude_json_path: os.PathLike[str] | str | None = None,
) -> Optional[tuple[str, float]]:
    """Auto-detect the Claude subscription plan from ``~/.claude.json``.

    Reads ``oauthAccount``, preferring ``userRateLimitTier`` (per-seat override)
    over ``organizationRateLimitTier``. Returns (plan_label, monthly_cost), or
    ``None`` when the file/field is missing or the tier is unrecognized.
    """
    path = claude_json_path if claude_json_path is not None else CLAUDE_CONFIG_FILE
    data = read_json(path, fallback={})
    if not isinstance(data, dict):
        return None
    acct = data.get("oauthAccount")
    if not isinstance(acct, dict):
        return None
    tier = acct.get("userRateLimitTier") or acct.get("organizationRateLimitTier")
    return parse_rate_limit_tier(tier)


@dataclass(frozen=True)
class DeviceConfig:
    """One machine whose Claude usage the Usage tab's Devices table compares.

    ``name`` is the label shown in the table and is matched against this
    machine's own name (`local_device_name`) so the local row is read from
    disk instead of over SSH — never SSH to self. ``ssh`` is the host or SSH
    alias the remote rows are fetched from (empty = same as ``name``).
    """
    name: str
    ssh: str = ""


@dataclass(frozen=True)
class SortPref:
    """One list's remembered sort, keyed by sub-tab in ``AxtConfig.sort``.

    ``column`` is the sort key as `_SORT_COLUMNS` / `_PROJECT_SORT_SPECS`
    name it; ``desc`` is the explicit direction, or None for "that column's
    natural direction" — the same None-means-natural contract the TUI's
    ``vault_sort_desc`` / ``ext_sort_desc`` already use.
    """
    column: str
    desc: Optional[bool] = None


@dataclass(frozen=True)
class AxtConfig:
    currency: tuple[str, ...] = ("usd", "krw")
    exchange_rate: float = 1400.0
    monthly_budget: float = 100.0
    timezone: str = "Asia/Seoul"
    locale: str = "ko-KR"
    start_of_week: str = "monday"  # "monday" | "sunday"
    budget_warning_threshold: float = 0.8
    theme: str = "auto"  # "auto" | "dark" | "light" — TUI color theme
    auto_detect_plan: bool = True  # overlay plan from ~/.claude.json when set
    plans: dict[str, PlanConfig] = field(default_factory=lambda: {
        "claude": PlanConfig(plan="max-5x", monthly_cost=100, billing_cycle_start=1),
    })
    # Last sort the user left each TUI list on, keyed by sub-tab id
    # ("vault" / "skills" / … / "project"). Empty = every list opens on its
    # own default column. Written once when the TUI exits.
    sort: dict[str, SortPref] = field(default_factory=dict)
    # Machines the Usage tab's Devices table compares (empty = table hidden).
    devices: tuple[DeviceConfig, ...] = ()


def _plan_from_json(data: Any) -> Optional[PlanConfig]:
    if not isinstance(data, dict):
        return None
    return PlanConfig(
        plan=str(data.get("plan", "")),
        monthly_cost=float(data.get("monthlyCost", 0)),
        billing_cycle_start=int(data.get("billingCycleStart", 1)),
        daily_request_limit=data.get("dailyRequestLimit"),
    )


def _plan_to_json(p: PlanConfig) -> dict[str, Any]:
    out: dict[str, Any] = {
        "plan": p.plan,
        "monthlyCost": p.monthly_cost,
        "billingCycleStart": p.billing_cycle_start,
    }
    if p.daily_request_limit is not None:
        out["dailyRequestLimit"] = p.daily_request_limit
    return out


def _sort_prefs_from_json(data: Any) -> dict[str, SortPref]:
    """Parse the config's ``sort`` map, dropping anything unusable.

    A hand-edited or half-written config must never take the TUI down, so an
    entry survives only with a non-empty string ``column``; a ``desc`` that
    isn't a real bool falls back to None (the column's natural direction).
    An unknown column name is left alone here — the TUI's own lookup already
    falls back to the sub-tab's first column, so a stale key degrades to the
    default instead of erroring.
    """
    if not isinstance(data, dict):
        return {}
    out: dict[str, SortPref] = {}
    for sub, raw in data.items():
        if not isinstance(raw, dict):
            continue
        column = raw.get("column")
        if not isinstance(column, str) or not column:
            continue
        desc = raw.get("desc")
        out[str(sub)] = SortPref(column=column,
                                 desc=desc if isinstance(desc, bool) else None)
    return out


def _sort_prefs_to_json(prefs: dict[str, SortPref]) -> dict[str, Any]:
    """Serialize sort prefs, omitting ``desc`` when it is the natural one."""
    out: dict[str, Any] = {}
    for sub, pref in prefs.items():
        entry: dict[str, Any] = {"column": pref.column}
        if pref.desc is not None:
            entry["desc"] = pref.desc
        out[sub] = entry
    return out


def _devices_from_json(data: Any) -> tuple[DeviceConfig, ...]:
    """Parse the config's ``devices`` list, dropping unusable entries.

    Accepts ``{"name": ..., "ssh": ...}`` objects or bare strings (a bare
    string is both the label and the SSH host). Duplicate names keep the
    first entry so the table never shows one machine twice.
    """
    if not isinstance(data, list):
        return ()
    out: list[DeviceConfig] = []
    seen: set[str] = set()
    for raw in data:
        if isinstance(raw, str):
            name, ssh = raw.strip(), ""
        elif isinstance(raw, dict):
            name = str(raw.get("name") or "").strip()
            ssh = str(raw.get("ssh") or "").strip()
        else:
            continue
        if not name or name in seen:
            continue
        seen.add(name)
        out.append(DeviceConfig(name=name, ssh=ssh))
    return tuple(out)


def _devices_to_json(devices: Sequence[DeviceConfig]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for d in devices:
        entry = {"name": d.name}
        if d.ssh:
            entry["ssh"] = d.ssh
        out.append(entry)
    return out


def load_config(config_path: os.PathLike[str] | str) -> AxtConfig:
    """Merge the user's config.json over `AxtConfig` defaults."""
    saved = read_json(config_path, fallback={})
    if not isinstance(saved, dict):
        saved = {}
    default = AxtConfig()
    plans = dict(default.plans)
    saved_plans = saved.get("plans")
    if isinstance(saved_plans, dict):
        p = _plan_from_json(saved_plans.get("claude"))
        if p is not None:
            plans["claude"] = p
    return AxtConfig(
        currency=tuple(saved.get("currency", default.currency)),
        exchange_rate=float(saved.get("exchangeRate", default.exchange_rate)),
        monthly_budget=float(saved.get("monthlyBudget", default.monthly_budget)),
        timezone=str(saved.get("timezone", default.timezone)),
        locale=str(saved.get("locale", default.locale)),
        start_of_week=str(saved.get("startOfWeek", default.start_of_week)),
        budget_warning_threshold=float(saved.get("budgetWarningThreshold", default.budget_warning_threshold)),
        theme=str(saved.get("theme", default.theme)),
        auto_detect_plan=bool(saved.get("autoDetectPlan", default.auto_detect_plan)),
        plans=plans,
        sort=_sort_prefs_from_json(saved.get("sort")),
        devices=_devices_from_json(saved.get("devices")),
    )


def save_config(config_path: os.PathLike[str] | str, config: AxtConfig) -> None:
    payload: dict[str, Any] = {
        "currency": list(config.currency),
        "exchangeRate": config.exchange_rate,
        "monthlyBudget": config.monthly_budget,
        "timezone": config.timezone,
        "locale": config.locale,
        "startOfWeek": config.start_of_week,
        "budgetWarningThreshold": config.budget_warning_threshold,
        "theme": config.theme,
        "autoDetectPlan": config.auto_detect_plan,
        "plans": {k: _plan_to_json(v) for k, v in config.plans.items()},
        "sort": _sort_prefs_to_json(config.sort),
    }
    if config.devices:
        payload["devices"] = _devices_to_json(config.devices)
    write_json_atomic(config_path, payload)


# ─── Per-device usage (Usage tab Devices table, `axt usage devices`) ────────
#
# Transcripts (~/.claude/projects) are often synced between machines, so a
# remote machine's own usage total is everyone's total and says nothing about
# which machine did the work. Instead the shared transcripts are summed here
# and every session is attributed to the machine that ran it, using the
# traces Claude Code leaves only on that machine: session-env/<id>,
# file-history/<id> and the sessionId of history.jsonl lines. Remote machines
# report just that ID list over SSH (`axt usage sessions --json`); sessions
# no machine claims land in an "unknown" row.

DEVICE_SSH_CONNECT_TIMEOUT_S = 5
DEVICE_FETCH_TIMEOUT_S = 30
UNKNOWN_DEVICE = "unknown"


@dataclass(frozen=True)
class DeviceUsage:
    name: str
    status: str = "ok"  # ok | unreachable | outdated | error
    sessions: int = 0
    messages: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    cost_usd: float = 0.0
    is_local: bool = False
    error: str = ""

    @property
    def total_tokens(self) -> int:
        return (self.input_tokens + self.output_tokens
                + self.cache_write_tokens + self.cache_read_tokens)


def local_device_name() -> str:
    """This machine's name: macOS ComputerName, else the network node name."""
    if sys.platform == "darwin":
        try:
            r = subprocess.run(["scutil", "--get", "ComputerName"],
                               capture_output=True, text=True, timeout=5)
            name = r.stdout.strip()
            if r.returncode == 0 and name:
                return name
        except (OSError, subprocess.SubprocessError):
            pass
    import platform
    return platform.node() or "local"


def local_session_ids(claude_dir: Optional[Path] = None) -> set[str]:
    """IDs of the sessions that ran on THIS machine.

    Read from the per-machine traces only (session-env/, file-history/,
    history.jsonl) — never from projects/, which may be synced from others.
    """
    root = Path(claude_dir) if claude_dir is not None else PATHS.claude_dir
    ids: set[str] = set()
    for sub in ("session-env", "file-history"):
        try:
            ids.update(p.name for p in (root / sub).iterdir() if not p.name.startswith("."))
        except OSError:
            pass
    try:
        with open(root / "history.jsonl", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    sid = json.loads(line).get("sessionId")
                except (ValueError, AttributeError):
                    continue
                if isinstance(sid, str) and sid:
                    ids.add(sid)
    except OSError:
        pass
    return ids


_SESSION_USAGE_KEYS = ("messages", "inputTokens", "outputTokens",
                       "cacheCreationTokens", "cacheReadTokens", "costUsd")


def session_usage(entries: Sequence[Any], session_ids: Optional[set[str]] = None
                  ) -> dict[str, dict[str, float]]:
    """Per-session totals of `entries` (only `session_ids`, when given).

    This is what a device reports about itself: each machine sums its own
    sessions from its own transcripts, so a machine whose ~/.claude/projects
    is NOT shared is still counted correctly.
    """
    out: dict[str, dict[str, float]] = {}
    for e in entries:
        if session_ids is not None and e.session_id not in session_ids:
            continue
        u = out.setdefault(e.session_id, dict.fromkeys(_SESSION_USAGE_KEYS, 0))
        u["messages"] += 1
        u["inputTokens"] += e.input_tokens
        u["outputTokens"] += e.output_tokens
        u["cacheCreationTokens"] += e.cache_write_tokens
        u["cacheReadTokens"] += e.cache_read_tokens
        u["costUsd"] += calculate_cost(
            TokenUsage(e.input_tokens, e.output_tokens,
                       e.cache_write_tokens, e.cache_read_tokens),
            e.model,
        )
    return out


def _device_row(name: str, per_session: Sequence[dict[str, float]], *,
                is_local: bool = False) -> DeviceUsage:
    def total(key: str) -> float:
        return sum(float(u.get(key, 0) or 0) for u in per_session)
    return DeviceUsage(
        name=name,
        sessions=len(per_session),
        messages=int(total("messages")),
        input_tokens=int(total("inputTokens")),
        output_tokens=int(total("outputTokens")),
        cache_write_tokens=int(total("cacheCreationTokens")),
        cache_read_tokens=int(total("cacheReadTokens")),
        cost_usd=total("costUsd"),
        is_local=is_local,
    )


@dataclass(frozen=True)
class DeviceSessions:
    """One device's answer: which sessions ran on it, and their usage."""
    name: str
    status: str = "ok"  # ok | unreachable | outdated | error
    session_ids: frozenset[str] = frozenset()
    usage: dict[str, dict[str, float]] = field(default_factory=dict)
    error: str = ""


def device_sessions_from_json(name: str, data: Any) -> DeviceSessions:
    """Parse an `axt usage sessions --json` payload; malformed → "outdated"."""
    ids = data.get("sessionIds") if isinstance(data, dict) else None
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(ids, list) or not isinstance(usage, dict):
        return DeviceSessions(name=name, status="outdated",
                              error="remote axt has no `usage sessions --json`")
    clean = {sid: u for sid, u in usage.items()
             if isinstance(sid, str) and isinstance(u, dict)}
    return DeviceSessions(name=name, session_ids=frozenset(i for i in ids if isinstance(i, str)),
                          usage=clean)


def fetch_remote_session_ids(device: DeviceConfig, *, since: str, until: str,
                             timeout: float = DEVICE_FETCH_TIMEOUT_S) -> DeviceSessions:
    """Ask `device` over SSH which sessions ran on it and what they used.

    BatchMode keeps SSH from ever prompting (the TUI owns the terminal);
    exit 255 is SSH's own failure, so it reads as "unreachable".
    """
    import shlex
    remote = ('PATH="$HOME/.local/bin:$PATH" axt usage sessions --json'
              f" --since {shlex.quote(since)} --until {shlex.quote(until)}")
    cmd = ["ssh", "-o", "BatchMode=yes",
           "-o", f"ConnectTimeout={DEVICE_SSH_CONNECT_TIMEOUT_S}",
           device.ssh or device.name, remote]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return DeviceSessions(name=device.name, status="unreachable", error="timeout")
    except OSError as exc:
        return DeviceSessions(name=device.name, status="error", error=str(exc))
    last = (r.stderr.strip().splitlines() or [""])[-1]
    if r.returncode == 255:
        return DeviceSessions(name=device.name, status="unreachable", error=last or "ssh failed")
    if r.returncode != 0:
        # argparse rejects the unknown `sessions` action on an older axt.
        old = "invalid choice" in r.stderr
        return DeviceSessions(name=device.name, status="outdated" if old else "error",
                              error=("remote axt has no `usage sessions`" if old
                                     else last or f"exit {r.returncode}"))
    try:
        data = json.loads(r.stdout)
    except ValueError:
        data = None
    return device_sessions_from_json(device.name, data)


# Devices-table sort columns: (key, keyfunc, natural-desc). Shared by the TUI
# `s` / `S` cycle and `axt usage devices --sort`, so both order rows alike.
# The "unknown" row and rows that could not report sort after every device
# row regardless of direction — an unreachable machine is not a "zero usage"
# machine, and "unknown" is not a machine at all.
DEVICE_SORT_COLUMNS: tuple[tuple[str, Callable[[DeviceUsage], Any], bool], ...] = (
    ("cost",     lambda d: d.cost_usd,          True),
    ("device",   lambda d: d.name.lower(),      False),
    ("tokens",   lambda d: d.total_tokens,      True),
    ("sessions", lambda d: d.sessions,          True),
    ("msgs",     lambda d: d.messages,          True),
)


def device_sort_spec(column: str) -> tuple[str, Callable[[DeviceUsage], Any], bool]:
    """The DEVICE_SORT_COLUMNS entry for `column` (unknown → the first)."""
    return next((c for c in DEVICE_SORT_COLUMNS if c[0] == column), DEVICE_SORT_COLUMNS[0])


def sort_device_usage(rows: Sequence[DeviceUsage], column: str,
                      desc: Optional[bool] = None) -> list[DeviceUsage]:
    """Order Devices-table rows; ``desc=None`` = the column's natural direction."""
    _, keyfn, natural = device_sort_spec(column)
    reverse = natural if desc is None else desc
    ok = sorted((r for r in rows if r.status == "ok" and r.name != UNKNOWN_DEVICE),
                key=keyfn, reverse=reverse)
    unknown = [r for r in rows if r.status == "ok" and r.name == UNKNOWN_DEVICE]
    bad = sorted((r for r in rows if r.status != "ok"), key=lambda r: r.name.lower())
    return ok + unknown + bad


def collect_device_usage(devices: Sequence[DeviceConfig], *, entries: Sequence[Any],
                         since: str, until: str,
                         local_name: Optional[str] = None,
                         local_ids: Optional[set[str]] = None,
                         fetch: Optional[Callable[..., DeviceSessions]] = None) -> list[DeviceUsage]:
    """One row per device, each session counted once, for the device that ran it.

    `entries` are this machine's transcripts for the window (possibly synced
    from others). Every device reports its own sessions' usage, read from
    its own transcripts — remotes over SSH, this machine from disk (never SSH
    to self, prepended when the config does not list it). A session claimed
    by several devices (resumed elsewhere) counts for the first claimant in
    row order. Entries no reachable device claims form a trailing "unknown"
    row; a device that could not answer keeps a status-only row.
    """
    from concurrent.futures import ThreadPoolExecutor
    local_name = local_name or local_device_name()
    fetch = fetch or fetch_remote_session_ids
    order = [d.name for d in devices]
    if local_name not in order:
        order.insert(0, local_name)
    ids = set(local_ids if local_ids is not None else local_session_ids())
    answers: dict[str, DeviceSessions] = {
        local_name: DeviceSessions(name=local_name, session_ids=frozenset(ids),
                                   usage=session_usage(entries, ids)),
    }
    remotes = [d for d in devices if d.name != local_name]
    if remotes:
        with ThreadPoolExecutor(max_workers=min(8, len(remotes))) as pool:
            futs = {d.name: pool.submit(fetch, d, since=since, until=until) for d in remotes}
            for name, fut in futs.items():
                try:
                    answers[name] = fut.result()
                except Exception as exc:  # noqa: BLE001 — one device never sinks the table
                    answers[name] = DeviceSessions(name=name, status="error", error=str(exc))
    counted: set[str] = set()  # sessions already in some device's row
    known: set[str] = set()    # sessions any reachable device ran
    rows: list[DeviceUsage] = []
    for name in order:
        ans = answers[name]
        if ans.status != "ok":
            rows.append(DeviceUsage(name=name, status=ans.status, error=ans.error))
            continue
        mine = [u for sid, u in ans.usage.items() if sid not in counted]
        counted.update(ans.usage)
        known.update(ans.session_ids)
        rows.append(_device_row(name, mine, is_local=name == local_name))
    known |= counted
    unknown = [u for sid, u in session_usage(entries).items() if sid not in known]
    if unknown:
        rows.append(_device_row(UNKNOWN_DEVICE, unknown))
    return rows


def resolve_claude_plan(
    config: AxtConfig, *, detect: bool = True
) -> Optional[PlanConfig]:
    """Return the effective Claude ``PlanConfig`` for display.

    When ``config.auto_detect_plan`` is set, overlays the plan label and
    monthly cost detected from ``~/.claude.json`` onto the saved config —
    preserving the user's billing cycle and daily request limit. Falls back to
    the saved plan when auto-detect is off or detection is unavailable.
    """
    saved = config.plans.get("claude")
    if not (detect and config.auto_detect_plan):
        return saved
    found = detect_claude_plan()
    if found is None:
        return saved
    label, cost = found
    if saved is None:
        return PlanConfig(plan=label, monthly_cost=cost)
    return PlanConfig(
        plan=label,
        monthly_cost=cost,
        billing_cycle_start=saved.billing_cycle_start,
        daily_request_limit=saved.daily_request_limit,
    )


# ─── TUI theme resolution ──────────────────────────────────────────────────────
#
# curses cannot portably query the terminal background, so we make a
# best-effort guess from COLORFGBG (set by some terminals: rxvt, konsole,
# iTerm2-when-enabled, passed through by tmux) and let the user override it
# explicitly. macOS Terminal.app / default iTerm2 do NOT set COLORFGBG, so the
# auto path falls back to dark and the user toggles to light with `t` / --theme.


def _detect_terminal_is_light(env: Optional[dict[str, str]] = None) -> Optional[bool]:
    """Best-effort background detection via ``COLORFGBG``.

    Returns ``True`` (light bg), ``False`` (dark bg), or ``None`` (unknown).
    ``COLORFGBG`` is ``"fg;bg"`` or ``"fg;default;bg"`` — the last field is the
    background color index. A light background uses index 7 (white) or 15
    (bright white); anything else is treated as dark.
    """
    src = os.environ if env is None else env
    raw = (src.get("COLORFGBG") or "").strip()
    if not raw:
        return None
    parts = raw.split(";")
    if len(parts) < 2:
        return None
    bg = parts[-1].strip()
    if not bg.isdigit():
        return None
    return int(bg) in (7, 15)


def resolve_theme(
    config_theme: str,
    cli_override: Optional[str] = None,
    env: Optional[dict[str, str]] = None,
) -> str:
    """Resolve the effective TUI theme to ``"dark"`` or ``"light"``.

    Priority: ``cli_override`` → saved ``config_theme`` (when explicit) →
    ``COLORFGBG`` auto-detect → ``"dark"`` fallback. A value of ``"auto"`` (from
    either source) triggers detection rather than acting as an explicit theme.
    """
    candidate = (cli_override or config_theme or "auto").lower()
    if candidate in ("dark", "light"):
        return candidate
    return "light" if _detect_terminal_is_light(env) else "dark"


# ── Section 8: Context Analysis ──────────────────────────────────────────────
#
# Token estimation + 12-category source collection + cost impact.
# Source order, fixed-token constants, and hint logic mirror src/core/context/.

import unicodedata


FIXED_SYSTEM_PROMPT_TOKENS = 4200
FIXED_USER_CONTEXT_TOKENS = 280
FIXED_HOOK_OUTPUT_TOKENS = 200


def _is_korean(cp: int) -> bool:
    return (
        0xAC00 <= cp <= 0xD7A3
        or 0x3130 <= cp <= 0x318F
        or 0x1100 <= cp <= 0x11FF
    )


def _is_cjk(cp: int) -> bool:
    return _is_korean(cp) or 0x4E00 <= cp <= 0x9FFF or 0x3040 <= cp <= 0x30FF


def estimate_tokens(text: str) -> int:
    """Naive token estimate matching @utils/tokens.ts:
    CJK chars contribute 1/1.5 each; everything else 1/3.5. Total ceil()."""
    if not text:
        return 0
    cjk = 0
    other = 0
    for ch in text:
        if _is_cjk(ord(ch)):
            cjk += 1
        else:
            other += 1
    import math
    return math.ceil(cjk / 1.5 + other / 3.5)


def _safe_read_text(path: os.PathLike[str] | str) -> Optional[str]:
    """Return text content or None on any I/O error / non-file."""
    p = Path(path)
    try:
        if not p.is_file():
            return None
        return p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _safe_listdir(path: os.PathLike[str] | str) -> list[str]:
    try:
        return os.listdir(path)
    except OSError:
        return []


MEMORY_LINE_LIMIT = 200
MEMORY_BYTE_LIMIT = 25 * 1024


def _truncate_memory(content: str) -> str:
    lines = content.split("\n")[:MEMORY_LINE_LIMIT]
    joined = "\n".join(lines)
    if len(joined.encode("utf-8")) <= MEMORY_BYTE_LIMIT:
        return joined
    while len(joined.encode("utf-8")) > MEMORY_BYTE_LIMIT:
        joined = joined[:-100]
    return joined


_MEMORY_INDEX_LINK_RE = re.compile(r"\]\(([^)]+)\)")


def _strip_memory_index_line(index_path: Path, filename: str) -> None:
    """Best-effort: drop the `MEMORY.md` index line that links to `filename`
    (format: `- [Title](filename.md) — hook`). No-op if the index is missing
    or none of its lines reference that file."""
    content = _safe_read_text(index_path)
    if content is None:
        return
    kept = [
        line for line in content.split("\n")
        if (m := _MEMORY_INDEX_LINK_RE.search(line)) is None or m.group(1).strip() != filename
    ]
    new_content = "\n".join(kept)
    if new_content == content:
        return
    tmp_path = index_path.parent / f".tmp-{uuid.uuid4().hex}.md"
    try:
        tmp_path.write_text(new_content, encoding="utf-8")
        os.replace(tmp_path, index_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def project_memory_dir(home: os.PathLike[str] | str,
                       project_dir: os.PathLike[str] | str) -> Path:
    """`<home>/.claude/projects/<encoded project>/memory` — where Claude Code
    keeps a project's auto-memory (the Context tab's `memory` rows)."""
    key = _encode_project_dir_name(os.path.abspath(project_dir))
    return Path(home) / ".claude" / "projects" / key / "memory"


def list_memory_files(home: os.PathLike[str] | str,
                      project_dir: os.PathLike[str] | str) -> list[Path]:
    """A project's memory markdown files: `MEMORY.md` (the index) first, then
    the rest by name. Empty when the project has no memory directory."""
    mem = project_memory_dir(home, project_dir)
    names = sorted(f for f in _safe_listdir(mem) if f.endswith(".md"))
    names.sort(key=lambda f: f != "MEMORY.md")
    return [mem / f for f in names if (mem / f).is_file()]


def delete_memory_file(path: os.PathLike[str] | str) -> None:
    """Delete one memory markdown file (`~/.claude/projects/<key>/memory/*.md`)
    and drop its line from the sibling `MEMORY.md` index, if any."""
    p = Path(path)
    if p.parent.name != "memory":
        raise ValueError(f'"{p}" is not inside a memory/ directory.')
    p.unlink()
    if p.name != "MEMORY.md":
        _strip_memory_index_line(p.parent / "MEMORY.md", p.name)


@dataclass
class ContextSource:
    name: str
    category: str
    path: str
    chars: int
    estimated_tokens: int
    percentage: float
    actionable: bool
    hint: Optional[str] = None
    content: Optional[str] = None
    # "project" = contributed by the current project (project CLAUDE.md/settings,
    # project skills/commands/agents/hooks, memory, git-status). "global" = the
    # baseline injected into every session regardless of cwd (system prompt,
    # global/user CLAUDE.md, global settings, plugins, MCP defs, user context).
    scope: str = "global"


@dataclass(frozen=True)
class CostImpact:
    model: str
    cache_write_cost: float
    cache_read_cost_per_turn: float
    avg_turns_per_session: int
    avg_sessions_per_day: int
    per_session_cost: float
    monthly_cost: float


@dataclass(frozen=True)
class ContextAnalysis:
    total_tokens: int
    context_window_size: int
    used_percent: float
    model: str
    sources: list[ContextSource]
    cost_impact: CostImpact


CATEGORY_LABELS: dict[str, str] = {
    "system-prompt": "System prompt",
    "claude-md": "CLAUDE.md",
    "settings": "Settings",
    "memory": "Memory",
    "skills": "Skills metadata",
    "mcp-tools": "MCP tools",
    "plugins": "Plugins",
    "hooks": "Hooks output",
    "commands": "Commands",
    "agents": "Agents",
    "git-status": "Git status",
    "user-context": "User context",
}


def _make_src(name: str, category: str, path: str, content: str, actionable: bool,
              hint: Optional[str] = None, scope: str = "global") -> ContextSource:
    return ContextSource(
        name=name,
        category=category,
        path=path,
        chars=len(content),
        estimated_tokens=estimate_tokens(content),
        percentage=0.0,
        actionable=actionable,
        hint=hint,
        content=content,
        scope=scope,
    )


def _make_fixed(name: str, category: str, tokens: int, content: Optional[str] = None,
                scope: str = "global") -> ContextSource:
    return ContextSource(
        name=name,
        category=category,
        path="",
        chars=len(content) if content else 0,
        estimated_tokens=tokens,
        percentage=0.0,
        actionable=False,
        hint=None,
        content=content,
        scope=scope,
    )


def _scope_of_source(source: str) -> str:
    """Map an item's `source` field (user/project/local/plugin/…) to the binary
    context scope used by the Context tab: anything tied to the current project
    tree is "project"; user-global, plugin, and built-in sources are "global"."""
    return "project" if source in ("project", "project-file", "local") else "global"


def _collect_listed(
    sources: list[ContextSource],
    list_fn: Callable[[], Sequence[Any]],
    category: str,
    *,
    text_fn: Callable[[Any], str],
    path_fn: Callable[[Any], str],
    actionable: bool,
    scope_fn: Optional[Callable[[Any], str]] = None,
) -> None:
    """Append one ContextSource per item from `list_fn()` (OSError → skip).

    Collapses the structurally identical "list items → one `- name: desc` line
    each" blocks (mcp-tools / commands / agents) in collect_context_sources."""
    try:
        for x in list_fn():
            sources.append(_make_src(
                x.name, category, path_fn(x), text_fn(x),
                actionable=actionable,
                scope=scope_fn(x) if scope_fn else "global",
            ))
    except OSError:
        pass


def get_claude_version() -> str:
    try:
        proc = subprocess.run(["claude", "--version"], capture_output=True, text=True, timeout=3)
        return (proc.stdout or "").strip() or "unknown"
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"


def get_git_status(project_dir: os.PathLike[str] | str) -> str:
    try:
        proc = subprocess.run(["git", "status"], cwd=str(project_dir), capture_output=True, text=True, timeout=5)
        return (proc.stdout or "").strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def build_system_prompt_preview(version: str) -> str:
    return "\n".join([
        f"# Claude Code System Prompt (v{version})",
        "",
        "The base system prompt is embedded in the Claude Code binary and sent",
        "at the start of every API call. It cannot be read directly from disk.",
        "",
        "## Known Sections",
        "",
        "1. Identity — \"You are Claude Code, Anthropic's official CLI for Claude.\"",
        "2. Tool definitions — Bash, Read, Edit, Write, Agent, WebSearch, etc.",
        "3. Safety & permissions — OWASP guidelines, destructive-action guards",
        "4. Git workflow — commit, PR, branch conventions",
        "5. Tone & style — concise, no emojis, file:line references",
        "6. Context management — compression, session guidance",
        "7. Environment — platform, shell, model, working directory",
        "",
        f"Estimated tokens: {FIXED_SYSTEM_PROMPT_TOKENS}",
        "",
        "Note: Use `claude --append-system-prompt <text>` to add custom instructions.",
        "Use `claude --system-prompt <text>` to replace the entire system prompt.",
    ])


def build_user_context_preview(home_dir: os.PathLike[str] | str, project_dir: os.PathLike[str] | str) -> str:
    email = os.environ.get("USER_EMAIL") or os.environ.get("EMAIL") or "—"
    today = datetime.now().strftime("%Y-%m-%d")
    return "\n".join([
        "# User Context",
        "",
        "Dynamic per-session values injected by Claude Code:",
        "",
        f"- userEmail: {email}",
        f"- currentDate: {today}",
        f"- homeDir: {home_dir}",
        f"- projectDir: {project_dir}",
        f"- platform: {sys.platform}",
        f"- shell: {os.environ.get('SHELL', '—')}",
        "",
        f"Estimated tokens: {FIXED_USER_CONTEXT_TOKENS}",
    ])


def build_hook_preview(hook: HookInfo) -> str:
    lines = [f"# Hook: {hook.event}", "", f"Type: {hook.type}"]
    if hook.matcher:
        lines.append(f"Matcher: {hook.matcher}")
    if hook.command:
        lines.append(f"Command: {hook.command}")
    if hook.url:
        lines.append(f"URL: {hook.url}")
    if hook.server:
        lines.append(f"MCP Server: {hook.server}")
    if hook.tool:
        lines.append(f"Tool: {hook.tool}")
    if hook.timeout:
        lines.append(f"Timeout: {hook.timeout}ms")
    lines.append("")
    lines.append(f"Estimated output tokens: {FIXED_HOOK_OUTPUT_TOKENS}")
    return "\n".join(lines)


_FM_NAME_RE = re.compile(r'name:\s*"?([^"\n]+)"?')


def collect_context_sources(
    *,
    home_dir: os.PathLike[str] | str,
    project_dir: os.PathLike[str] | str,
    installed_plugins_path: os.PathLike[str] | str,
) -> list[ContextSource]:
    """Twelve-category collector matching src/core/context/collect.ts."""
    home = Path(home_dir)
    proj = Path(project_dir)
    sources: list[ContextSource] = []

    # 1. system-prompt (fixed)
    sources.append(_make_fixed(
        "System Prompt",
        "system-prompt",
        FIXED_SYSTEM_PROMPT_TOKENS,
        build_system_prompt_preview(get_claude_version()),
    ))

    # 2. claude-md
    candidates_claude_md = [
        ("CLAUDE.md (global)", home / "CLAUDE.md", "global"),
        ("CLAUDE.md (user)", home / ".claude" / "CLAUDE.md", "global"),
        ("CLAUDE.md (project)", proj / "CLAUDE.md", "project"),
        ("CLAUDE.md (project/.claude)", proj / ".claude" / "CLAUDE.md", "project"),
        ("CLAUDE.local.md (local)", proj / "CLAUDE.local.md", "project"),
    ]
    # From HOME, the project candidates are the global files again: count once.
    seen_ctx_files: set[str] = set()
    for name, p, scope in candidates_claude_md:
        if _realpath(p) in seen_ctx_files:
            continue
        seen_ctx_files.add(_realpath(p))
        content = _safe_read_text(p)
        if content is not None:
            sources.append(_make_src(name, "claude-md", str(p), content, actionable=True, scope=scope))

    # 3. settings. Project settings live in the project tree
    # (<proj>/.claude/settings*.json) — that's what Claude Code actually
    # reads; ~/.claude/projects/<key>/ only holds transcripts and memory.
    candidates_settings = [
        ("settings.json (global)", home / ".claude" / "settings.json", "global"),
        ("settings.local.json (global)", home / ".claude" / "settings.local.json", "global"),
        ("settings.json (project)", proj / ".claude" / "settings.json", "project"),
        ("settings.local.json (project)", proj / ".claude" / "settings.local.json", "project"),
    ]
    for name, p, scope in candidates_settings:
        if _realpath(p) in seen_ctx_files:
            continue
        seen_ctx_files.add(_realpath(p))
        content = _safe_read_text(p)
        if content is not None:
            sources.append(_make_src(name, "settings", str(p), content, actionable=True, scope=scope))

    # 4. memory
    memory_dir = project_memory_dir(home, proj)
    main = memory_dir / "MEMORY.md"
    main_content = _safe_read_text(main)
    if main_content is not None:
        sources.append(_make_src("MEMORY.md", "memory", str(main), _truncate_memory(main_content), actionable=True, scope="project"))
    for f in _safe_listdir(memory_dir):
        if not f.endswith(".md") or f == "MEMORY.md":
            continue
        p = memory_dir / f
        c = _safe_read_text(p)
        if c is not None:
            stem = Path(f).stem
            sources.append(_make_src(f"Memory: {stem}", "memory", str(p), c, actionable=True, scope="project"))

    # 5. skills
    try:
        # The same vault skill can be reachable twice (e.g. linked into both
        # ~/.claude/skills/<name> and <proj>/.claude/skills/<name>); count its
        # tokens once. First occurrence wins — scan order puts the user entry
        # first. include_agents_dir=False: Claude Code never reads .agents/skills
        # (that tree is for other agent tools), so it must not inflate this count.
        seen_skill_roots: set[str] = set()
        for skill in list_all_skills(project_dir=proj, include_agents_dir=False):
            try:
                skill_root = str(Path(skill.path).resolve())
            except OSError:
                skill_root = skill.path
            if skill_root in seen_skill_roots:
                continue
            seen_skill_roots.add(skill_root)
            # Both fields came from the frontmatter read `list_all_skills`
            # already did; re-opening SKILL.md here doubled the I/O of the
            # Context tab's first paint (400 reads at 200 skills).
            name = skill.frontmatter_name or skill.name
            description = skill.description
            text = f"- {name}: {description}"
            sources.append(_make_src(skill.name, "skills", skill.path, text, actionable=True,
                                     scope=_scope_of_source(skill.source)))
    except OSError:
        pass

    # 6. mcp-tools — every locally registered server (plugin manifests, user
    # ~/.claude.json, project entry, <proj>/.mcp.json, claude.ai connectors,
    # built-ins), mirroring the Extensions MCP sub-tab. Disabled servers are
    # skipped — they never load into a session.
    try:
        for srv in collect_mcp_servers(
            list_installed_plugins(installed_plugins_path),
            claude_config_path=home / ".claude.json",
            project_dir=proj,
        ):
            if not srv.active:
                continue
            origin = srv.plugin_id or srv.scope
            sources.append(_make_src(
                srv.name, "mcp-tools", "", f"- {srv.name} ({origin})",
                # Adjustable: `axt mcp disable <name>` turns a server off for
                # this project, and MCP tool definitions are one of the largest
                # reducible slices of the window. `actionable` is consumed only
                # by `context --json`, whose readers are asking exactly "what
                # can I cut" — marking these false pointed them away from it.
                actionable=True, scope=_scope_of_source(srv.scope),
            ))
    except OSError:
        pass

    # 7. plugins
    try:
        plugins = list_installed_plugins(installed_plugins_path)
        user_settings = home / ".claude" / "settings.json"
        for p in plugins:
            # Same precedence the rest of axt now uses: a plugin disabled for
            # this project must not be counted against its context budget.
            if not resolve_plugin_enabled(p.id, user_settings=user_settings, cwd=proj):
                continue
            text = f"Plugin: {p.name} v{p.version} — {p.description or ''}"
            # Adjustable for the same reason: `axt plugin disable <id>`.
            sources.append(_make_src(p.name, "plugins", p.install_path, text, actionable=True))
    except OSError:
        pass

    # 8. hooks (only SessionStart / UserPromptSubmit; estimated output tokens)
    try:
        hooks = list_hooks(
            user_settings_path=home / ".claude" / "settings.json",
            project_dir=proj,
            installed_plugins_path=installed_plugins_path,
        )
        for h in hooks:
            if h.event not in ("SessionStart", "UserPromptSubmit"):
                continue
            name = f"Hook: {h.event} ({h.type})"
            sources.append(_make_fixed(name, "hooks", FIXED_HOOK_OUTPUT_TOKENS, build_hook_preview(h),
                                       scope=_scope_of_source(h.source)))
    except OSError:
        pass

    # 9. commands
    _collect_listed(
        sources,
        lambda: list_commands(project_dir=proj),
        "commands",
        text_fn=lambda c: f"- {c.name}: {c.description}",
        path_fn=lambda c: c.source_path,
        actionable=True,
        scope_fn=lambda c: _scope_of_source(c.source),
    )

    # 10. agents
    _collect_listed(
        sources,
        lambda: list_all_agents(project_dir=proj, include_agents_dir=False),
        "agents",
        text_fn=lambda a: f"- {a.name}: {a.description}",
        path_fn=lambda a: a.source_path,
        actionable=True,
        scope_fn=lambda a: _scope_of_source(a.source),
    )

    # 11. git-status — estimated from the actual `git status` output so the
    # token figure matches the preview content (0 when there's no repo).
    git = get_git_status(proj)
    if git:
        sources.append(_make_src("Git Status", "git-status", "", git,
                                 actionable=False, scope="project"))
    else:
        sources.append(_make_fixed("Git Status", "git-status", 0,
                                   "No git repository or git not available.", scope="project"))

    # 12. user-context (fixed)
    sources.append(_make_fixed(
        "User Context",
        "user-context",
        FIXED_USER_CONTEXT_TOKENS,
        build_user_context_preview(home, proj),
    ))

    # Percentage of total.
    total = sum(s.estimated_tokens for s in sources)
    if total > 0:
        for s in sources:
            s.percentage = (s.estimated_tokens / total) * 100
    return sources


def add_context_hints(sources: list[ContextSource]) -> None:
    """Annotate sources with optimization hints (mutates in place)."""
    sorted_by_tokens = sorted(sources, key=lambda s: s.estimated_tokens, reverse=True)
    top_names = {s.name for s in sorted_by_tokens[:3]}

    for s in sources:
        cat = s.category
        if cat == "system-prompt":
            s.hint = f"{s.estimated_tokens} tok (fixed, cannot reduce)"
        elif cat == "user-context":
            s.hint = f"{s.estimated_tokens} tok (fixed)"
        elif cat == "git-status":
            s.hint = f"{s.estimated_tokens} tok (live estimate)"
        elif cat == "claude-md":
            if s.estimated_tokens > 500:
                s.hint = f"{s.estimated_tokens} tok — review for unnecessary sections"
        elif cat == "memory":
            if s.path:
                try:
                    mtime = Path(s.path).stat().st_mtime
                    days_old = int((datetime.now(timezone.utc).timestamp() - mtime) / 86400)
                    if days_old > 90:
                        s.hint = f"{s.estimated_tokens} tok — not modified in {days_old} days (>90 days)"
                except OSError:
                    pass
            if not s.hint and s.estimated_tokens > 100:
                s.hint = f"{s.estimated_tokens} tok"
        elif cat == "skills":
            if s.name in top_names:
                s.hint = f"{s.estimated_tokens} tok — top context consumer"
        elif cat == "hooks":
            s.hint = f"~{s.estimated_tokens} tok estimated output"
        elif cat == "mcp-tools":
            s.hint = "deferred — minimal context impact"
        else:
            if s.estimated_tokens > 100:
                s.hint = f"{s.estimated_tokens} tok"


def analyze_context(
    *,
    home_dir: os.PathLike[str] | str,
    project_dir: os.PathLike[str] | str,
    installed_plugins_path: os.PathLike[str] | str,
    model: str = DEFAULT_MODEL,
    avg_turns_per_session: int = 30,
    avg_sessions_per_day: int = 5,
) -> ContextAnalysis:
    sources = collect_context_sources(
        home_dir=home_dir,
        project_dir=project_dir,
        installed_plugins_path=installed_plugins_path,
    )
    total = sum(s.estimated_tokens for s in sources)
    window = get_context_window_size(model) or 1_000_000
    used_pct = (total / window) * 100 if window else 0

    pricing = get_model_pricing(model)
    cache_write = (total / 1_000_000) * pricing.cache_write if pricing else 0.0
    cache_read = (total / 1_000_000) * pricing.cache_read if pricing else 0.0
    per_session = cache_write + (avg_turns_per_session - 1) * cache_read
    monthly = per_session * avg_sessions_per_day * 30

    add_context_hints(sources)

    return ContextAnalysis(
        total_tokens=total,
        context_window_size=window,
        used_percent=used_pct,
        model=model,
        sources=sources,
        cost_impact=CostImpact(
            model=model,
            cache_write_cost=cache_write,
            cache_read_cost_per_turn=cache_read,
            avg_turns_per_session=avg_turns_per_session,
            avg_sessions_per_day=avg_sessions_per_day,
            per_session_cost=per_session,
            monthly_cost=monthly,
        ),
    )


# ── Section 9: Project Usage Index ───────────────────────────────────────────
#
# Walks ~/.claude/projects/* and merges each project's `.axt-profile.json`
# extensions + symlinks under `.claude/<sub>/` pointing into the vault into
# a single `{type:name → projects[]}` map.


@dataclass(frozen=True)
class ProjectRef:
    path: str
    name: str


@dataclass
class ExtensionUsage:
    type: str  # "skill" | "command" | "agent" | "plugin"
    name: str
    projects: list[ProjectRef]


def _decode_project_dir_name(encoded: str, *, fs_root: str = "/") -> Optional[str]:
    """Reverse `/` and `.` → `-` encoding by walking the filesystem.

    Claude Code's encoding is lossy: `tlog.net` and `tlog/net` produce the
    same `tlog-net`. We resolve by trying child names of the current dir,
    preferring the longest match.
    """
    if not encoded.startswith("-"):
        return None
    segments = encoded[1:].split("-")
    current = fs_root
    i = 0
    while i < len(segments):
        try:
            entries = os.listdir(current)
        except OSError:
            return None
        best: Optional[tuple[str, int]] = None
        for name in entries:
            parts = name.replace(".", "-").split("-")
            if len(parts) > len(segments) - i:
                continue
            match = True
            for j, part in enumerate(parts):
                if part != segments[i + j]:
                    match = False
                    break
            if not match:
                continue
            if best is None or len(parts) > best[1]:
                best = (name, len(parts))
        if not best:
            return None
        nxt = os.path.join(current, best[0])
        if not os.path.isdir(nxt):
            return None
        current = nxt
        i += best[1]
    return current


def _usage_key(type_: str, name: str) -> str:
    return f"{type_}:{name}"


def _project_name_from_path(p: str) -> str:
    parts = [x for x in p.split("/") if x]
    return parts[-1] if parts else p


UsageIndex = dict[str, ExtensionUsage]


def _add_to_index(index: UsageIndex, type_: str, name: str, ref: ProjectRef) -> None:
    key = _usage_key(type_, name)
    entry = index.get(key)
    if entry is None:
        entry = ExtensionUsage(type=type_, name=name, projects=[])
        index[key] = entry
    if not any(p.path == ref.path for p in entry.projects):
        entry.projects.append(ref)


def _scan_profile_at(project_path: str, index: UsageIndex, ref: ProjectRef) -> None:
    profile_path = Path(project_path) / VAULT_PROFILE_NAME
    try:
        data = read_json(profile_path)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return
    profile = AxtProfile.from_json(data)
    for name in profile.skills:
        _add_to_index(index, "skill", name, ref)
    for name in profile.commands:
        _add_to_index(index, "command", name, ref)
    for name in profile.agents:
        _add_to_index(index, "agent", name, ref)
    for name in profile.plugins:
        _add_to_index(index, "plugin", name, ref)


def _scan_symlinks_at(project_path: str, vault_dir: str, index: UsageIndex, ref: ProjectRef) -> None:
    for sub, type_ in LINKABLE_TYPES:
        dir_path = Path(project_path) / ".claude" / sub
        for entry in _iter_item_entries(dir_path):
            try:
                if not entry.is_symlink():
                    continue
                target = os.readlink(entry)
            except OSError:
                continue
            if target.startswith(vault_dir):
                _add_to_index(index, type_, entry.name, ref)


def _scan_plugin_settings_at(project_path: str, index: UsageIndex, ref: ProjectRef) -> None:
    settings_path = Path(project_path) / ".claude" / "settings.json"
    if not _path_is_file(settings_path):
        return
    enabled = read_enabled_plugins(settings_path)
    for plugin_id, val in enabled.items():
        if val:
            _add_to_index(index, "plugin", plugin_id, ref)


def scan_project_usage(
    projects_dir: os.PathLike[str] | str,
    vault_dir: os.PathLike[str] | str,
    *,
    mode: str = "default",  # "default" | "full"
) -> UsageIndex:
    """Walk all Claude projects and build the type:name → projects[] index."""
    index: UsageIndex = {}
    try:
        dir_names = os.listdir(projects_dir)
    except OSError:
        return index

    vault_dir_str = str(vault_dir)
    for dir_name in dir_names:
        if not dir_name.startswith("-"):
            continue
        decoded = _decode_project_dir_name(dir_name)
        if not decoded:
            continue
        ref = ProjectRef(path=decoded, name=_project_name_from_path(decoded))
        _scan_profile_at(decoded, index, ref)
        _scan_symlinks_at(decoded, vault_dir_str, index, ref)
        if mode == "full":
            _scan_plugin_settings_at(decoded, index, ref)
    return index


def get_project_count(index: UsageIndex, type_: str, name: str) -> int:
    entry = index.get(_usage_key(type_, name))
    return len(entry.projects) if entry else 0


def get_projects(index: UsageIndex, type_: str, name: str) -> list[ProjectRef]:
    entry = index.get(_usage_key(type_, name))
    return list(entry.projects) if entry else []


_SCAN_SUMMARY_TYPES: tuple[str, ...] = ("skill", "command", "agent", "plugin")
_SCAN_TITLE_ABBREV: dict[str, str] = {"command": "cmd"}


def scan_counts_by_type(index: UsageIndex) -> dict[str, int]:
    """Tally an index by ExtensionUsage type in display order (skill/command/agent/plugin)."""
    counts: dict[str, int] = {t: 0 for t in _SCAN_SUMMARY_TYPES}
    for entry in index.values():
        if entry.type in counts:
            counts[entry.type] += 1
        else:
            counts[entry.type] = 1
    return counts


def format_scan_summary(index: UsageIndex, *, style: str) -> str:
    """style='title' → 'skill:64 cmd:0 agent:4 plugin:5'
    style='toast' → '64 skill · 0 command · 4 agent · 5 plugin'."""
    counts = scan_counts_by_type(index)
    if style == "title":
        return " ".join(
            f"{_SCAN_TITLE_ABBREV.get(t, t)}:{counts[t]}" for t in counts
        )
    return " · ".join(f"{counts[t]} {t}" for t in counts)


# ── Section 10: CLI Commands (argparse) — moved to axt/cli.py ───────────────
#
# The argparse tree, `cli_*` handlers, and `main` live in axt/cli.py. The
# shared color/format helpers below are referenced by both the CLI module
# (via ``from axt.core import *``) and by the TUI sections that follow,
# so they stay here in core.


# ─── Color helpers (shared by CLI + TUI) ─────────────────────────────────────


def _color_enabled() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    return sys.stdout.isatty()


def _c(code: str) -> str:
    return code if _color_enabled() else ""


C_RESET = "\x1b[0m"
C_BOLD = "\x1b[1m"
C_DIM = "\x1b[2m"
C_RED = "\x1b[31m"
C_GREEN = "\x1b[32m"
C_YELLOW = "\x1b[33m"
C_CYAN = "\x1b[36m"
C_GRAY = "\x1b[90m"


def _bold(s: str) -> str:
    return f"{_c(C_BOLD)}{s}{_c(C_RESET)}"


def _dim(s: str) -> str:
    return f"{_c(C_DIM)}{s}{_c(C_RESET)}"


def _green(s: str) -> str:
    return f"{_c(C_GREEN)}{s}{_c(C_RESET)}"


def _yellow(s: str) -> str:
    return f"{_c(C_YELLOW)}{s}{_c(C_RESET)}"


def _red(s: str) -> str:
    return f"{_c(C_RED)}{s}{_c(C_RESET)}"


def _cyan(s: str) -> str:
    return f"{_c(C_CYAN)}{s}{_c(C_RESET)}"


# ─── Formatting helpers (shared by CLI + TUI) ────────────────────────────────


def format_tokens(n: float) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(int(n))


def format_cost(usd: float, exchange_rate: float) -> str:
    krw = convert_currency(usd, "usd", "krw", exchange_rate)
    return f"${usd:.2f} / ₩{round(krw):,}"


def render_bar(filled: int, width: int, fill_char: str = "█", empty_char: str = "░") -> str:
    filled = max(0, min(filled, width))
    return fill_char * filled + empty_char * (width - filled)


def budget_bar(used: float, budget: float, width: int = 25) -> str:
    if budget <= 0:
        return ""
    pct = min(used / budget, 1.5)
    bar = render_bar(round(min(pct, 1) * width), width)
    label = f"${used:.2f}/${budget} ({pct * 100:.0f}%)"
    if pct >= 1:
        return f"{_red(bar)} {_red(label)} ⛔"
    if pct >= 0.8:
        return f"{_yellow(bar)} {_yellow(label)} ⚠"
    return f"{_green(bar)} {_green(label)}"


# ── Sections 11-14: TUI helpers, widgets, tabs, main loop ──────────────────
#
# Sections 11-12 → axt/tui/widgets.py
# Section 13    → axt/tui/tabs.py
# Section 14    → axt/tui/loop.py
#
# After C5 those modules no longer need anything mirrored back into core,
# so the transitional re-import shims that used to live here are gone.
# Anything tests reach via ``axt.<name>`` is provided by the package-level
# mirror in :mod:`axt/__init__.py`, which walks the submodules in order.


# ── Section 15: Entry Point — moved to axt/cli.py (main()) ─────────────────
