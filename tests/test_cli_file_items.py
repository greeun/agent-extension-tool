"""CLI parity with the TUI Skills / Commands / Agents sub-tabs:
`skill|command|agent link/unlink/list` (TUI p/g) and `vault import` (TUI i)."""
from __future__ import annotations

import io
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
    """Isolated home (~/.claude, vault) + an empty project as cwd."""
    home = tmp_path / "home"
    claude = home / ".claude"
    proj = tmp_path / "proj"
    for d in (claude / "skills", claude / "commands", claude / "agents", proj):
        d.mkdir(parents=True)
    monkeypatch.setattr("axt.HOME", home)
    monkeypatch.setattr("axt.PATHS", axt.Paths(
        claude_dir=claude, skills=claude / "skills",
        vault=tmp_path / "vault", installed_plugins=tmp_path / "ip.json",
        settings=claude / "settings.json",
    ))
    monkeypatch.chdir(proj)
    return {"claude": claude, "proj": proj, "vault": tmp_path / "vault", "tmp": tmp_path}


def _skill(d: Path, name: str) -> Path:
    s = d / name
    s.mkdir(parents=True)
    (s / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n---\nbody\n")
    return s


def test_command_link_by_name_into_project_then_unlink(env):
    src = env["claude"] / "commands" / "deploy.md"
    src.write_text("---\ndescription: d\n---\nrun\n")
    code, out, _ = _run(["command", "link", "deploy", "--scope", "project"])
    assert code == 0, out
    link = env["proj"] / ".claude" / "commands" / "deploy.md"
    assert link.is_symlink() and link.resolve() == src.resolve()
    code, out, _ = _run(["command", "list"])
    assert code == 0 and "deploy" in out
    code, out, _ = _run(["command", "unlink", "deploy.md", "--scope", "project"])
    assert code == 0, out
    assert not link.exists() and not link.is_symlink()
    assert src.is_file()


def test_agent_link_when_already_linked_and_unlink_of_real_file(env):
    src = env["claude"] / "agents" / "bot.md"
    src.write_text("---\ndescription: d\n---\n")
    code, out, _ = _run(["agent", "link", "bot"])  # default scope global: already there
    assert code == 1 and "already linked" in out
    code, _, err = _run(["agent", "unlink", "bot"])
    assert code == 1 and "not a symlink" in err
    assert src.is_file()


def test_skill_link_by_path_still_works_then_by_name_into_project(env):
    ext = _skill(env["tmp"] / "elsewhere", "ext")
    code, out, _ = _run(["skill", "link", str(ext)])
    assert code == 0, out
    assert (env["claude"] / "skills" / "ext").is_symlink()
    code, out, _ = _run(["skill", "link", "ext", "--scope", "project"])
    assert code == 0, out
    assert (env["proj"] / ".claude" / "skills" / "ext").resolve() == ext.resolve()
    code, out, _ = _run(["skill", "unlink", "ext"])
    assert code == 0, out
    assert not (env["claude"] / "skills" / "ext").exists()


def test_skill_link_ambiguous_name_asks_for_a_path(env):
    _skill(env["claude"] / "skills", "dup")
    _skill(env["vault"] / "skills", "dup")  # distinct content, same name
    code, _, err = _run(["skill", "link", "dup", "--scope", "project"])
    assert code == 1 and "pass a path" in err
    assert not (env["proj"] / ".claude" / "skills" / "dup").exists()


def test_skill_unlink_dangling_link_by_entry_name(env):
    gone = env["tmp"] / "gone"
    (env["claude"] / "skills" / "ghost").symlink_to(gone)
    code, out, _ = _run(["skill", "unlink", "ghost"])
    assert code == 0, out
    assert not (env["claude"] / "skills" / "ghost").is_symlink()


def test_vault_import_moves_and_leaves_symlink(env):
    src = _skill(env["claude"] / "skills", "alpha")
    code, out, _ = _run(["vault", "import", "skill", "alpha"])
    assert code == 0, out
    stored = env["vault"] / "skills" / "alpha"
    assert stored.is_dir() and not stored.is_symlink()
    assert src.is_symlink() and src.resolve() == stored.resolve()
    code, out, _ = _run(["vault", "import", "skill", "alpha"])
    assert code == 0 and "Already in vault" in out


def test_vault_import_of_a_linked_source_registers_a_link(env):
    """`skill link <path>` then `vault import`: the content is not moved —
    the vault entry links to it — and a second import reads as already done."""
    repo = _skill(env["tmp"] / "repo", "linked")
    code, out, _ = _run(["skill", "link", str(repo)])
    assert code == 0, out
    code, out, _ = _run(["vault", "import", "skill", "linked"])
    assert code == 0, out
    assert "Registered skill linked in vault as a link" in out
    stored = env["vault"] / "skills" / "linked"
    assert stored.is_symlink() and stored.resolve() == repo.resolve()
    assert repo.is_dir() and not repo.is_symlink()
    code, out, err = _run(["vault", "import", "skill", "linked"])
    assert code == 0 and "Already in vault" in out, out + err


def test_project_link_of_vault_item_refuses_alias(env):
    _skill(env["vault"] / "skills", "gamma")
    code, out, _ = _run(["skill", "link", "gamma", "-n", "g2", "--scope", "project"])
    assert code == 1
    assert not (env["proj"] / ".claude" / "skills" / "g2").exists()


def test_vault_import_project_command_records_profile_and_survives_sync(env):
    src = env["proj"] / ".claude" / "commands" / "fmt.md"
    src.parent.mkdir(parents=True)
    src.write_text("---\ndescription: d\n---\n")
    code, out, _ = _run(["vault", "import", "command", "fmt", "--from", "project"])
    assert code == 0, out
    assert (env["vault"] / "commands" / "fmt.md").is_file()
    assert src.is_symlink()
    profile = axt.read_profile(env["proj"])
    assert profile is not None and "fmt.md" in profile.commands
    code, _, _ = _run(["project", "sync"])
    assert code == 0 and src.is_symlink()


def test_vault_import_several_names_reports_each(env):
    _skill(env["claude"] / "skills", "one")
    code, out, err = _run(["vault", "import", "skill", "one", "nope"])
    assert code == 1
    assert "Imported skill one" in out and 'No skill named "nope"' in err
    assert (env["vault"] / "skills" / "one").is_dir()


def test_project_link_of_vault_item_survives_sync_and_unlink_drops_profile(env):
    _skill(env["vault"] / "skills", "beta")
    code, out, _ = _run(["skill", "link", "beta", "--scope", "project"])
    assert code == 0, out
    link = env["proj"] / ".claude" / "skills" / "beta"
    profile = axt.read_profile(env["proj"])
    assert profile is not None and "beta" in profile.skills
    code, _, _ = _run(["project", "sync"])
    assert code == 0 and link.is_symlink()
    code, out, _ = _run(["skill", "unlink", "beta", "--scope", "project"])
    assert code == 0, out
    assert not link.is_symlink()
    profile = axt.read_profile(env["proj"])
    assert profile is not None and "beta" not in profile.skills


def test_handlers_refuse_without_symlink_support(env, monkeypatch):
    import argparse
    monkeypatch.setattr("axt.is_symlink_supported", lambda: False)
    assert axt.cli_command_link(argparse.Namespace(path="x", name=None, scope="global")) == 1
    assert axt.cli_agent_unlink(argparse.Namespace(name="x", scope="global")) == 1
    assert axt.cli_vault_import(argparse.Namespace(type="skill", names=["x"], from_=None)) == 1
