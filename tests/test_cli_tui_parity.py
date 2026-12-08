"""CLI parity with the remaining TUI-only actions: Vault `f`/`F` (`vault scan`),
Vault `U` (`vault unlink-all`), Context Project `d` (`memory list/delete`) and
the Project sub-tab itself (`context --scope project`), and Space-mark bulk
p/g (`skill|command|agent link/unlink` with several names)."""
from __future__ import annotations

import io
import json
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

import axt

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="symlinks need admin on Windows")


def _run(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = axt.main(argv)
    return code, out.getvalue(), err.getvalue()


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    """Isolated home (~/.claude, projects, vault, axt config) + a project as
    cwd that Claude Code has opened (so the cross-project scan finds it)."""
    home = tmp_path / "home"
    claude = home / ".claude"
    proj = (tmp_path / "proj").resolve()
    for d in (claude / "skills", claude / "commands", claude / "agents", proj):
        d.mkdir(parents=True)
    projects = claude / "projects"
    (projects / axt._encode_project_dir_name(proj)).mkdir(parents=True)
    monkeypatch.setattr("axt.HOME", home)
    monkeypatch.setattr("axt.AXT_CONFIG_DIR", tmp_path / "config")
    monkeypatch.setattr("axt.PATHS", axt.Paths(
        claude_dir=claude, skills=claude / "skills", projects=projects,
        vault=tmp_path / "vault", installed_plugins=tmp_path / "ip.json",
        settings=claude / "settings.json",
    ))
    monkeypatch.chdir(proj)
    return {"home": home, "claude": claude, "proj": proj, "vault": tmp_path / "vault"}


def _vault_skill(env, name: str) -> Path:
    s = env["vault"] / "skills" / name
    s.mkdir(parents=True)
    (s / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n---\nbody\n")
    return s


# ─── vault scan (TUI f/F) ───────────────────────────────────────────────────


def test_vault_scan_counts_project_use_and_writes_the_tui_cache(env):
    _vault_skill(env, "alpha")
    _vault_skill(env, "beta")
    assert _run(["skill", "link", "alpha", "--scope", "project"])[0] == 0
    code, out, _ = _run(["vault", "scan", "--json"])
    assert code == 0, out
    rows = {r["name"]: r for r in json.loads(out)}
    assert rows["alpha"]["used"] == 1 and rows["alpha"]["projects"] == [str(env["proj"])]
    assert rows["beta"]["used"] == 0
    index, mode, scanned_at = axt._load_scan_cache()
    assert mode == "default" and scanned_at
    assert [p.path for p in index["skill:alpha"].projects] == [str(env["proj"])]
    code, out, _ = _run(["vault", "scan", "-v"])
    assert code == 0 and "alpha" in out and str(env["proj"]) in out


# ─── vault unlink-all (TUI U) ───────────────────────────────────────────────


def test_vault_unlink_all_removes_link_and_profile_entry(env):
    _vault_skill(env, "alpha")
    assert _run(["skill", "link", "alpha", "--scope", "project"])[0] == 0
    link = env["proj"] / ".claude" / "skills" / "alpha"
    assert link.is_symlink()
    code, out, _ = _run(["vault", "unlink-all", "skill", "alpha", "-y"])
    assert code == 0, out
    assert not link.is_symlink()
    assert "alpha" not in (axt.read_profile(env["proj"]) or axt.empty_profile()).skills
    index, _, _ = axt._load_scan_cache()
    assert "skill:alpha" not in index
    code, out, _ = _run(["vault", "unlink-all", "skill", "alpha", "-y"])
    assert code == 0 and "not used by any project" in out


def test_vault_unlink_all_asks_and_aborts_on_no(env, monkeypatch):
    _vault_skill(env, "alpha")
    assert _run(["skill", "link", "alpha", "--scope", "project"])[0] == 0
    monkeypatch.setattr("builtins.input", lambda _prompt="": "n")
    code, out, _ = _run(["vault", "unlink-all", "skill", "alpha"])
    assert code == 1 and "Aborted" in out
    assert (env["proj"] / ".claude" / "skills" / "alpha").is_symlink()


def test_vault_unlink_all_unknown_name_fails(env):
    code, _, err = _run(["vault", "unlink-all", "skill", "nope", "-y"])
    assert code == 1 and "not found in the vault" in err


# ─── memory list / delete (TUI Context Project d) ───────────────────────────


def _memory(env) -> Path:
    mem = axt.project_memory_dir(env["home"], env["proj"])
    mem.mkdir(parents=True)
    (mem / "MEMORY.md").write_text("# index\n- [Foo](foo.md) — hook\n- [Bar](bar.md) — hook\n")
    (mem / "foo.md").write_text("foo body\n")
    (mem / "bar.md").write_text("bar body\n")
    return mem


def test_memory_dir_matches_the_context_memory_rows(env, monkeypatch):
    monkeypatch.setattr("axt.get_claude_version", lambda: "test")
    monkeypatch.setattr("axt.get_git_status", lambda _: "")
    mem = _memory(env)
    sources = axt.collect_context_sources(
        home_dir=env["home"], project_dir=env["proj"],
        installed_plugins_path=env["vault"] / "ip.json",
    )
    paths = {s.path for s in sources if s.category == "memory"}
    assert paths == {str(mem / "MEMORY.md"), str(mem / "foo.md"), str(mem / "bar.md")}


def test_memory_list_and_delete_drop_the_index_line(env):
    mem = _memory(env)
    code, out, _ = _run(["memory", "list"])
    assert code == 0 and "foo" in out and "MEMORY" in out
    assert out.index("MEMORY") < out.index("bar")
    code, out, _ = _run(["memory", "delete", "foo.md", "-y"])
    assert code == 0, out
    assert not (mem / "foo.md").exists() and (mem / "bar.md").exists()
    assert "foo.md" not in (mem / "MEMORY.md").read_text()
    assert "bar.md" in (mem / "MEMORY.md").read_text()


def test_memory_delete_unknown_name_fails_and_keeps_files(env):
    mem = _memory(env)
    code, _, err = _run(["memory", "delete", "nope", "-y"])
    assert code == 1 and "No memory file" in err
    assert (mem / "foo.md").exists()


def test_memory_delete_aborts_without_confirmation(env, monkeypatch):
    mem = _memory(env)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "")
    code, out, _ = _run(["memory", "delete", "foo"])
    assert code == 1 and (mem / "foo.md").exists()


# ─── context --scope (TUI Context Project sub-tab) ──────────────────────────


def test_context_scope_project_keeps_only_project_sources(env, monkeypatch):
    monkeypatch.setattr("axt.get_claude_version", lambda: "test")
    monkeypatch.setattr("axt.get_git_status", lambda _: "")
    _memory(env)
    code, out, _ = _run(["context", "--scope", "project", "--json"])
    assert code == 0, out
    sources = json.loads(out)["sources"]
    assert sources and {s["scope"] for s in sources} == {"project"}
    assert any(s["category"] == "memory" for s in sources)
    code, out, _ = _run(["context", "--scope", "global", "--json"])
    assert {s["scope"] for s in json.loads(out)["sources"]} == {"global"}


# ─── link / unlink with several names (TUI Space marks + p/g) ───────────────


def test_command_link_and_unlink_several_names(env):
    for n in ("a", "b"):
        (env["claude"] / "commands" / f"{n}.md").write_text("---\ndescription: d\n---\nx\n")
    code, out, _ = _run(["command", "link", "a", "b", "--scope", "project"])
    assert code == 0, out
    pdir = env["proj"] / ".claude" / "commands"
    assert (pdir / "a.md").is_symlink() and (pdir / "b.md").is_symlink()
    code, out, err = _run(["command", "unlink", "a", "nope", "b", "--scope", "project"])
    assert code == 1 and "nope" in err
    assert not (pdir / "a.md").exists() and not (pdir / "b.md").exists()


def test_link_alias_refused_with_several_names(env):
    code, _, err = _run(["command", "link", "a", "b", "-n", "x"])
    assert code == 1 and "one name" in err
