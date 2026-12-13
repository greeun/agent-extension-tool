#!/usr/bin/env python3
"""axt — Agent eXtension Tool — update orchestration (Section 4.5).

A per-type Updater registry over the extension inventory. Two entry points:
``check_all_updates`` (dry-run report) and ``apply_updates`` (perform).
Capability tiers: 1 auto-apply, 2 report-only, 3 delegate.

Both entry points fan out over threads (every check and apply is dominated by
git / network / subprocess wait). Shared state is guarded so parallel work
never races: one lock per git working tree (fetch/pull on the same repo would
collide on `index.lock`), one lock around `installed_plugins.json`
read-modify-write, and apply runs each marketplace's own work (its sync plus
the plugins it ships) serially inside one lane.
"""
from __future__ import annotations

import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Optional

from axt.core import (
    AXT_CONFIG_DIR, PATHS, __version__,
    list_marketplaces, get_marketplace_version, sync_marketplace, pooled_map,
    read_json, write_json_atomic, list_installed_plugins, find_plugin_source_dir,
    get_marketplace_plugin_entry,
    _read_plugin_manifest, _parse_plugin_id, is_git_repo, read_sha_file, _git,
    update_installed_plugin,
    get_marketplace_plugin_source, clone_plugin_source,
    source_pinned_shas, source_git_url,
    list_all_skills, list_commands, list_all_agents,
    collect_mcp_servers,
)


# ── Section 4.5: Update orchestration ───────────────────────────────────────

UPDATE_CONCURRENCY = 8  # threads for a check sweep / an apply batch

# installed_plugins.json is rewritten read-modify-write; two plugin applies
# from different marketplace lanes must not interleave and drop each other's
# entry.
_INSTALLED_PLUGINS_LOCK = threading.Lock()

# One lock per git working tree: several standalone items can live in one
# repo (a skills monorepo), and concurrent `git fetch`/`pull` on the same repo
# fail on its lock files.
_GIT_ROOT_LOCKS: dict[str, threading.Lock] = {}
_GIT_ROOT_LOCKS_GUARD = threading.Lock()


# A sweep checks every item of a skills monorepo: fetch that repo once, and
# let the rest (waiting on its lock) reuse the fresh remote refs. Only read
# and written under the repo's own lock.
_GIT_FETCH_REUSE_S = 30.0
_GIT_ROOT_FETCHED: dict[str, float] = {}


def _git_root_lock(root: Path) -> threading.Lock:
    with _GIT_ROOT_LOCKS_GUARD:
        return _GIT_ROOT_LOCKS.setdefault(str(root), threading.Lock())


def _record_installed_plugin(plugin_id: str, **fields) -> None:
    with _INSTALLED_PLUGINS_LOCK:
        update_installed_plugin(PATHS.installed_plugins, plugin_id, **fields)

@dataclass(frozen=True)
class UpdateStatus:
    item_type: str
    name: str
    tier: int
    current: str
    available: str
    updatable: bool
    note: str = ""
    error: Optional[str] = None


@dataclass(frozen=True)
class UpdateResult:
    item_type: str
    name: str
    before: str
    after: str
    updated: bool
    action: str
    error: Optional[str] = None


@dataclass(frozen=True)
class Updater:
    item_type: str
    tier: int
    check_all: Callable[[], list[UpdateStatus]]
    apply_one: Optional[Callable[..., UpdateResult]]


# ── marketplace updater (tier 1) — thin wrap of existing core funcs ─────────

def _marketplace_check_all() -> list[UpdateStatus]:
    mkts = list_marketplaces(PATHS.known_marketplaces)
    if not mkts:
        return []
    pooled = pooled_map(mkts, lambda m: get_marketplace_version(PATHS.known_marketplaces, m.name))
    out: list[UpdateStatus] = []
    for m in mkts:
        vi = pooled.results.get(m)
        if vi is None:
            out.append(UpdateStatus("marketplace", m.name, 1, "?", "?", False, error="check failed"))
            continue
        auto = ""  # known_marketplaces.json may carry an optional autoUpdate flag
        out.append(UpdateStatus(
            "marketplace", m.name, 1, vi.current, vi.remote, vi.updatable,
            note=("up to date" if not vi.updatable and not vi.error else auto),
            error=vi.error,
        ))
    return out


def _marketplace_apply(name: str, no_sync: bool = False) -> UpdateResult:
    r = sync_marketplace(PATHS.known_marketplaces, name)
    return UpdateResult("marketplace", name, r.before, r.after, r.updated,
                        "git pull" if r.updated else "up to date")


marketplace_updater = Updater("marketplace", 1, _marketplace_check_all, _marketplace_apply)


# ── plugin updater (tier 1) — re-materialize from marketplace source ───────

def _full_head_sha(install_loc: str) -> str:
    """Full 40-char commit sha for a marketplace install: git HEAD, else .gcs-sha."""
    if is_git_repo(install_loc):
        code, out, _ = _git(["git", "-C", install_loc, "rev-parse", "HEAD"])
        if code == 0 and out.strip():
            return out.strip()
    return read_sha_file(install_loc) or ""


def _materialize_dir(src: Path, dest: Path) -> None:
    """Copy `src` tree into `dest` crash-safely. Stage into a temp dir on the
    SAME filesystem as `dest` (so the final swap is an atomic rename, never a
    cross-device partial copy), then swap. When `dest` already exists it is
    renamed aside first and restored if the swap fails, so a failed
    materialize never leaves `dest` missing or half-populated."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".axt-plugin-", dir=dest.parent))
    backup = None
    try:
        staged = tmp / "staged"
        # Never ship the marketplace's own `.git` (a `"source": "./"` plugin
        # IS the marketplace root); Claude Code's cache omits it too.
        shutil.copytree(src, staged, ignore=shutil.ignore_patterns(".git"))
        if dest.exists():
            backup = dest.with_name(dest.name + ".axt-bak")
            if backup.exists():
                shutil.rmtree(backup)
            dest.rename(backup)               # atomic (same filesystem)
        try:
            staged.rename(dest)               # atomic swap (same filesystem)
        except Exception:
            if dest.exists():
                shutil.rmtree(dest, ignore_errors=True)
            if backup is not None:
                backup.rename(dest)           # restore prior content
                backup = None
            raise
        if backup is not None:
            shutil.rmtree(backup, ignore_errors=True)
            backup = None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _plugin_source_version(plugin_id: str, mk_install_loc: str) -> tuple[str, Optional[str]]:
    """Return (source_version, error). Reads the plugin.json in the marketplace."""
    name, _mk = _parse_plugin_id(plugin_id)
    src = find_plugin_source_dir(mk_install_loc, name)
    if src is None:
        return "?", "plugin source not found in marketplace"
    return _plugin_version_at(src, mk_install_loc, name), None


def _plugin_version_at(src: Path, mk_install_loc: str, pname: str) -> str:
    """Declared version of an in-tree plugin: its plugin.json, else the
    marketplace entry (plugins defined only in marketplace.json)."""
    ver = _read_plugin_manifest(src).get("version")
    if not ver:
        ver = get_marketplace_plugin_entry(mk_install_loc, pname).get("version")
    return ver if isinstance(ver, str) and ver.strip() else "unknown"


def _external_plugin_status(p, source: dict) -> UpdateStatus:
    """Update status for a plugin whose marketplace source is an external git
    repo (url / git-subdir / github). We do NOT clone during a check — that
    would hit the network for every plugin. Instead compare the marketplace's
    pinned commit against the plugin's recorded install sha: if they differ,
    the pinned upstream has moved and a re-clone would change the install."""
    pins = source_pinned_shas(source)
    installed_sha = (p.git_commit_sha or "").lower()
    available = (pins[0][:7] if pins else "?")
    if not source_git_url(source):
        return UpdateStatus("plugin", p.id, 1, p.version, "?", False,
                            error="external source has no url/repo")
    if not pins or not installed_sha:
        # Nothing to compare against — never guess "updatable" (avoids the
        # false-positive that plagued the old marketplace-git-movement heuristic).
        return UpdateStatus("plugin", p.id, 1, p.version, available, False,
                            note="external (unpinned)")
    updatable = installed_sha not in pins
    return UpdateStatus("plugin", p.id, 1, p.version, available, updatable,
                        note=("" if updatable else "up to date"))


def _plugin_check_all() -> list[UpdateStatus]:
    installed = list_installed_plugins(PATHS.installed_plugins, PATHS.known_marketplaces)
    if not installed:
        return []
    km = read_json(PATHS.known_marketplaces, fallback={})
    out: list[UpdateStatus] = []
    for p in installed:
        entry = km.get(p.marketplace) if isinstance(km, dict) else None
        loc = entry.get("installLocation", "") if isinstance(entry, dict) else ""
        if not loc:
            out.append(UpdateStatus("plugin", p.id, 1, p.version, "?", False,
                                    error="marketplace not registered"))
            continue
        pname, _mk = _parse_plugin_id(p.id)
        source = get_marketplace_plugin_source(loc, pname)
        if isinstance(source, dict):
            out.append(_external_plugin_status(p, source))
            continue
        # In-tree plugin (relative-path source, or a bare plugins/<name> dir):
        # updatability is a version comparison against the local marketplace
        # clone. No marketplace-git-movement heuristic — a plugin is only
        # flagged when ITS own declared version differs from what's installed.
        src_ver, src_err = _plugin_source_version(p.id, loc)
        ver_changed = src_ver not in ("?", "unknown", p.version)
        updatable = ver_changed and not src_err
        available = src_ver if src_ver not in ("?", "unknown") else "?"
        out.append(UpdateStatus(
            "plugin", p.id, 1, p.version, available, updatable,
            note=("up to date" if not updatable and not src_err else ""),
            error=src_err,
        ))
    return out


def _plugin_apply(name: str, no_sync: bool = False) -> UpdateResult:
    plugin_id = name
    pname, mk = _parse_plugin_id(plugin_id)
    km = read_json(PATHS.known_marketplaces, fallback={})
    entry = km.get(mk) if isinstance(km, dict) else None
    if not isinstance(entry, dict):
        return UpdateResult("plugin", plugin_id, "?", "?", False, "skipped", error=f"marketplace {mk} not found")
    loc = entry.get("installLocation", "")
    if not no_sync:
        try:
            sync_marketplace(PATHS.known_marketplaces, mk)
        except Exception as e:  # noqa: BLE001
            return UpdateResult("plugin", plugin_id, "?", "?", False, "error", error=f"sync failed: {e}")
    ip = read_json(PATHS.installed_plugins, fallback={"version": 2, "plugins": {}})
    cur_list = (ip.get("plugins", {}) if isinstance(ip, dict) else {}).get(plugin_id) or [{}]
    cur = cur_list[0] if cur_list else {}
    before = cur.get("version", "?")

    source = get_marketplace_plugin_source(loc, pname)
    if isinstance(source, dict):
        return _apply_external_plugin(plugin_id, pname, mk, source, before, cur)

    src = find_plugin_source_dir(loc, pname)
    if src is None:
        return UpdateResult("plugin", plugin_id, "?", "?", False, "error", error="plugin source not found")
    new_ver = _plugin_version_at(src, loc, pname)
    new_sha = _full_head_sha(loc)
    new_path = str(Path(PATHS.plugin_cache) / mk / pname / new_ver)
    _materialize_dir(Path(src), Path(new_path))
    _record_installed_plugin(plugin_id, version=new_ver, git_commit_sha=new_sha,
                             install_path=new_path)
    updated = (before != new_ver) or (cur.get("gitCommitSha") != new_sha)
    return UpdateResult("plugin", plugin_id, before, new_ver, updated, "reinstall")


def _apply_external_plugin(plugin_id: str, pname: str, mk: str, source: dict,
                           before: str, cur: dict) -> UpdateResult:
    """Materialize an external-git-sourced plugin: clone the upstream repo at
    the marketplace's pinned commit into the plugin cache, then record it. The
    marketplace has already been synced by the caller, so `source` reflects the
    latest pin."""
    cache_root = Path(PATHS.plugin_cache)
    cache_root.mkdir(parents=True, exist_ok=True)  # first-ever external apply
    work = Path(tempfile.mkdtemp(prefix=".axt-ext-", dir=cache_root))
    try:
        plugin_dir, new_sha, err = clone_plugin_source(source, work)
        if err or plugin_dir is None:
            return UpdateResult("plugin", plugin_id, before, before, False, "error", error=err or "clone failed")
        manifest = _read_plugin_manifest(plugin_dir)
        new_ver = manifest.get("version") or "unknown"
        new_path = str(Path(PATHS.plugin_cache) / mk / pname / new_ver)
        # For a whole-repo (url) source the clone's `.git` sits at plugin_dir;
        # drop it so the cached plugin matches Claude Code's own layout and
        # doesn't ship a redundant working repo. (git-subdir dirs have none.)
        shutil.rmtree(plugin_dir / ".git", ignore_errors=True)
        _materialize_dir(plugin_dir, Path(new_path))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    _record_installed_plugin(plugin_id, version=new_ver, git_commit_sha=new_sha,
                             install_path=new_path)
    updated = (before != new_ver) or ((cur.get("gitCommitSha") or "").lower() != new_sha.lower())
    return UpdateResult("plugin", plugin_id, before, new_ver, updated, "clone")


plugin_updater = Updater("plugin", 1, _plugin_check_all, _plugin_apply)


# ── standalone skill/command/agent updaters — git-backed dir, else manual ──

def _resolve_real_dir(path_str: str) -> Path:
    p = Path(path_str)
    try:
        rp = p.resolve()
    except OSError:
        rp = p
    return rp if rp.is_dir() else rp.parent


def _find_git_root(d: Path) -> Optional[Path]:
    """Nearest ancestor of `d` that is a git repo, but never the ambient
    `~/.claude` config dir or anything above it (`$HOME`, `/`). A plain item
    physically under `~/.claude` must not adopt a git-tracked config/home repo;
    only a dedicated repo (the item's own dir, or an external symlink target)
    counts as git-backed."""
    stop = {Path(PATHS.claude_dir).resolve()}
    stop |= set(Path(PATHS.claude_dir).resolve().parents)
    for cand in [d, *d.parents]:
        if cand in stop:
            return None
        if is_git_repo(cand):
            return cand
    return None


def _git_dir_status(item_type: str, name: str, real_dir: Path) -> UpdateStatus:
    root = _find_git_root(real_dir)
    if root is None:
        return UpdateStatus(item_type, name, 2, "local", "local", False, note="manual (non-git)")
    with _git_root_lock(root):
        return _git_root_status(item_type, name, root)


def _git_root_status(item_type: str, name: str, root: Path) -> UpdateStatus:
    code, out, err = _git(["git", "-C", str(root), "rev-parse", "--short", "HEAD"])
    if code != 0:
        return UpdateStatus(item_type, name, 1, "?", "?", False, error=err.strip())
    current = out.strip()
    if time.monotonic() - _GIT_ROOT_FETCHED.get(str(root), -1e9) > _GIT_FETCH_REUSE_S:
        code, _, err = _git(["git", "-C", str(root), "fetch", "--quiet"])
        if code != 0:
            return UpdateStatus(item_type, name, 1, current, "?", False,
                                error=err.strip() or "fetch failed")
        _GIT_ROOT_FETCHED[str(root)] = time.monotonic()
    code, out, err = _git(["git", "-C", str(root), "rev-parse", "--short", "@{u}"])
    if code != 0:
        return UpdateStatus(item_type, name, 1, current, "?", False, note="no upstream")
    remote = out.strip()
    return UpdateStatus(item_type, name, 1, current, remote, current != remote,
                        note=("up to date" if current == remote else ""))


def _git_dir_apply(item_type: str, name: str, real_dir: Path) -> UpdateResult:
    root = _find_git_root(real_dir)
    if root is None:
        return UpdateResult(item_type, name, "local", "local", False, "skipped", error="non-git")
    with _git_root_lock(root):
        return _git_root_pull(item_type, name, root)


def _git_root_pull(item_type: str, name: str, root: Path) -> UpdateResult:
    code, out, _ = _git(["git", "-C", str(root), "rev-parse", "--short", "HEAD"])
    before = out.strip() if code == 0 else "?"
    code, _, err = _git(["git", "-C", str(root), "pull", "--ff-only"])
    if code != 0:
        return UpdateResult(item_type, name, before, before, False, "error", error=err.strip())
    code, out, _ = _git(["git", "-C", str(root), "rev-parse", "--short", "HEAD"])
    after = out.strip() if code == 0 else "?"
    return UpdateResult(item_type, name, before, after, before != after, "git pull")


def _standalone(items, get_path):
    return [(it.name, get_path(it)) for it in items if not it.plugin and it.source == "user"]


def _git_items_check(item_type: str, pairs: list[tuple[str, str]]) -> list[UpdateStatus]:
    """`_git_dir_status` for every (name, path) concurrently, in input order.
    Items of one repo serialize on that repo's lock; the first one fetches and
    the rest reuse that fetch (`_GIT_FETCH_REUSE_S`)."""
    if not pairs:
        return []
    workers = min(UPDATE_CONCURRENCY, len(pairs))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        return list(ex.map(lambda np: _git_dir_status(item_type, np[0], _resolve_real_dir(np[1])),
                           pairs))


def _skill_check_all() -> list[UpdateStatus]:
    return _git_items_check("skill", _standalone(list_all_skills(), lambda s: s.path))


def _skill_apply(name: str, no_sync: bool = False) -> UpdateResult:
    for n, p in _standalone(list_all_skills(), lambda s: s.path):
        if n == name:
            return _git_dir_apply("skill", name, _resolve_real_dir(p))
    return UpdateResult("skill", name, "?", "?", False, "skipped", error="not found")


def _command_check_all() -> list[UpdateStatus]:
    return _git_items_check("command", _standalone(list_commands(), lambda c: c.source_path))


def _command_apply(name: str, no_sync: bool = False) -> UpdateResult:
    for n, p in _standalone(list_commands(), lambda c: c.source_path):
        if n == name:
            return _git_dir_apply("command", name, _resolve_real_dir(p))
    return UpdateResult("command", name, "?", "?", False, "skipped", error="not found")


def _agent_check_all() -> list[UpdateStatus]:
    return _git_items_check("agent", _standalone(list_all_agents(), lambda a: a.source_path))


def _agent_apply(name: str, no_sync: bool = False) -> UpdateResult:
    for n, p in _standalone(list_all_agents(), lambda a: a.source_path):
        if n == name:
            return _git_dir_apply("agent", name, _resolve_real_dir(p))
    return UpdateResult("agent", name, "?", "?", False, "skipped", error="not found")


skill_updater = Updater("skill", 1, _skill_check_all, _skill_apply)
command_updater = Updater("command", 1, _command_check_all, _command_apply)
agent_updater = Updater("agent", 1, _agent_check_all, _agent_apply)


def check_path_update(item_type: str, name: str, path: str) -> UpdateStatus:
    """Update status for an item addressed by its storage path instead of the
    linked-item registry (Vault tab: works whether or not the item is linked)."""
    return _git_dir_status(item_type, name, _resolve_real_dir(path))


def apply_path_update(item_type: str, name: str, path: str) -> UpdateResult:
    """git-pull an item addressed by its storage path (see check_path_update)."""
    return _git_dir_apply(item_type, name, _resolve_real_dir(path))


# ── MCP updater (tier 2) — pin-detection report-only ────────────────────────

def _mcp_pin_note(args: tuple[str, ...]) -> str:
    concrete = None
    floating = False
    for a in args:
        if re.search(r"@(?:latest|next)$", a):
            floating = True
            continue
        m = re.search(r"@(\d[\w.\-]*)$", a)
        if m:
            concrete = f"pinned @{m.group(1)}"
            continue
        m = re.search(r"==(\d[\w.\-]*)", a)
        if m:
            concrete = f"pinned =={m.group(1)}"
    if concrete:
        return concrete
    if floating:
        return "floating (@latest)"
    return "unpinned"


def _mcp_check_all() -> list[UpdateStatus]:
    servers = collect_mcp_servers(list_installed_plugins(PATHS.installed_plugins))
    out: list[UpdateStatus] = []
    for s in servers:
        if s.parked:  # globally off: no process to update
            continue
        note = _mcp_pin_note(s.args)
        out.append(UpdateStatus("mcp", s.name, 2, s.version or "n/a", "n/a", False, note=note))
    return out


mcp_updater = Updater("mcp", 2, _mcp_check_all, None)


# ── Claude Code binary updater (tier 3) — delegate to claude update ─────────

def _claude_version() -> Optional[str]:
    """Query `claude --version` for the installed Claude Code version.
    Returns None if claude is not found on PATH or if the command fails."""
    try:
        proc = subprocess.run(["claude", "--version"], capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return None
    if proc.returncode != 0:
        return None
    # output like "2.1.100 (Claude Code)" → take the first token
    return proc.stdout.strip().split()[0] if proc.stdout.strip() else None


def _run_claude_update() -> tuple[int, str, str]:
    """Run `claude update` and return (exit_code, stdout, stderr).
    If claude is not found on PATH, return (127, "", error_message)."""
    try:
        proc = subprocess.run(["claude", "update"], capture_output=True, text=True, check=False)
    except FileNotFoundError as e:
        return 127, "", str(e)
    return proc.returncode, proc.stdout, proc.stderr


def _claude_check_all() -> list[UpdateStatus]:
    """Check the current Claude Code binary version."""
    v = _claude_version()
    if v is None:
        return [UpdateStatus("claude-code", "claude-code", 3, "?", "?", False,
                             error="claude not found on PATH")]
    return [UpdateStatus("claude-code", "claude-code", 3, v, "?", False,
                         note="updates via `claude update`")]


def _claude_apply(name: str, no_sync: bool = False) -> UpdateResult:
    """Apply a Claude Code binary update via `claude update`."""
    before = _claude_version() or "?"
    code, _out, err = _run_claude_update()
    if code != 0:
        return UpdateResult("claude-code", "claude-code", before, before, False, "error",
                            error=err.strip() or f"claude update exit {code}")
    after = _claude_version() or "?"
    return UpdateResult("claude-code", "claude-code", before, after, before != after, "claude update")


claude_code_updater = Updater("claude-code", 3, _claude_check_all, _claude_apply)


# ── registry + orchestration ────────────────────────────────────────────────

UPDATERS: list[Updater] = [
    marketplace_updater, plugin_updater,
    skill_updater, command_updater, agent_updater, mcp_updater,
    claude_code_updater,
]


def _updater_by_type() -> dict[str, Updater]:
    return {u.item_type: u for u in UPDATERS}


def _run_check(u: Updater) -> list[UpdateStatus]:
    try:
        return list(u.check_all())
    except Exception as e:  # noqa: BLE001 — isolate a broken updater
        return [UpdateStatus(u.item_type, "*", u.tier, "?", "?", False, error=str(e))]


def check_all_updates(types: Optional[list[str]] = None) -> list[UpdateStatus]:
    """Run every selected updater's check at once; output keeps UPDATERS order."""
    selected = [u for u in UPDATERS if not types or u.item_type in types]
    if not selected:
        return []
    with ThreadPoolExecutor(max_workers=len(selected)) as ex:
        per_updater = list(ex.map(_run_check, selected))
    return [s for statuses in per_updater for s in statuses]


# ── update-status disk cache ────────────────────────────────────────────────
#
# Backs the TUI's async `Upd` column: a full check_all_updates sweep hits the
# network (git fetch per marketplace / standalone repo), so results are
# persisted and reused across sessions until UPDATE_STATUS_TTL_S elapses.
# Same location & atomic-write policy as the vault scan cache.

UPDATE_STATUS_TTL_S = 3600  # re-check after an hour; `r` forces earlier

def _update_status_cache_path() -> Path:
    return AXT_CONFIG_DIR / "cache" / "update-status.json"


def save_cached_update_statuses(statuses: list[UpdateStatus], checked_at: str) -> None:
    payload = {"checkedAt": checked_at, "axtVersion": __version__,
               "statuses": [asdict(s) for s in statuses]}
    write_json_atomic(_update_status_cache_path(), payload)


def load_cached_update_statuses() -> tuple[list[UpdateStatus], Optional[str]]:
    """(statuses, checkedAt ISO) from disk; ([], None) when missing/corrupt."""
    try:
        data = read_json(_update_status_cache_path(), fallback=None)
    except (OSError, ValueError):  # unreadable / invalid JSON — stale, not fatal
        return [], None
    if not isinstance(data, dict):
        return [], None
    # Results computed by another axt version are stale by definition: a fix
    # to a checker must not keep showing its old error until the TTL expires.
    if data.get("axtVersion") != __version__:
        return [], None
    out: list[UpdateStatus] = []
    for entry in data.get("statuses") or []:
        if not isinstance(entry, dict):
            continue
        try:
            out.append(UpdateStatus(**entry))
        except TypeError:  # schema drift — treat the whole cache as stale
            return [], None
    checked_at = data.get("checkedAt")
    return out, checked_at if isinstance(checked_at, str) else None


def _apply_one(by_type: dict[str, Updater], item_type: str, name: str,
               no_sync: bool) -> UpdateResult:
    u = by_type.get(item_type)
    if u is None or u.apply_one is None:
        return UpdateResult(item_type, name, "?", "?", False, "skipped", error="not applicable")
    try:
        return u.apply_one(name, no_sync=no_sync)
    except Exception as e:  # noqa: BLE001
        return UpdateResult(item_type, name, "?", "?", False, "error", error=str(e))


def _lane_key(item_type: str, name: str) -> tuple[str, ...]:
    """Targets sharing a key run serially, in one thread. A marketplace and
    the plugins it ships share one lane: each plugin apply syncs (git pulls)
    that marketplace clone, so they must not run side by side. Everything else
    gets its own lane; git-backed items still serialize per repo on its lock."""
    if item_type == "marketplace":
        return ("marketplace", name)
    if item_type == "plugin":
        return ("marketplace", _parse_plugin_id(name)[1])
    return (item_type, name)


def _run_lane(by_type: dict[str, Updater], lane: list[tuple[int, str, str]],
              no_sync: bool, emit: Callable[[int, UpdateResult], None]) -> None:
    """Apply one lane in order: the marketplace's own sync first, then its
    plugins. Once the marketplace synced, later plugins skip their redundant
    sync (`no_sync`), so N plugins of one marketplace cost one git pull."""
    lane = sorted(lane, key=lambda t: (t[1] != "marketplace", t[0]))
    synced = no_sync
    for idx, item_type, name in lane:
        res = _apply_one(by_type, item_type, name, synced if item_type == "plugin" else no_sync)
        if item_type == "marketplace" and not res.error:
            synced = True
        elif item_type == "plugin" and not (res.error or "").startswith("sync failed"):
            synced = True
        emit(idx, res)



def _run_lane_safe(by_type: dict[str, Updater], lane: list[tuple[int, str, str]],
                   no_sync: bool, emit: Callable[[int, UpdateResult], None]) -> None:
    """`_run_lane`, but every item of the lane is always emitted exactly once,
    even if the lane itself blows up: the collector counts emits, so a lost
    one would hang `apply_updates`."""
    emitted: set[int] = set()

    def _emit(i: int, r: UpdateResult) -> None:
        emitted.add(i)
        emit(i, r)
    try:
        _run_lane(by_type, lane, no_sync, _emit)
    except BaseException as e:  # noqa: BLE001
        for idx, item_type, name in lane:
            if idx not in emitted:
                emit(idx, UpdateResult(item_type, name, "?", "?", False, "error", error=str(e)))
        if not isinstance(e, Exception):
            raise


def apply_updates(targets: list[tuple[str, str]], *, no_sync: bool = False,
                  on_result: Optional[Callable[[UpdateResult], None]] = None,
                  ) -> list[UpdateResult]:
    """Apply `targets` in parallel; results come back in `targets` order.

    `on_result` fires once per finished item, on the CALLING thread (never a
    worker), so a TUI can repaint progress from it safely."""
    by_type = _updater_by_type()
    lanes: dict[tuple[str, ...], list[tuple[int, str, str]]] = {}
    for idx, (item_type, name) in enumerate(targets):
        lanes.setdefault(_lane_key(item_type, name), []).append((idx, item_type, name))
    if not lanes:
        return []
    results: list[Optional[UpdateResult]] = [None] * len(targets)
    done: queue.Queue = queue.Queue()
    workers = min(UPDATE_CONCURRENCY, len(lanes))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for lane in lanes.values():
            ex.submit(_run_lane_safe, by_type, lane, no_sync,
                      lambda i, r: done.put((i, r)))
        for _ in range(len(targets)):
            idx, res = done.get()
            results[idx] = res
            if on_result is not None:
                on_result(res)
    return [r for r in results if r is not None]
