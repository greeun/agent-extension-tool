"""Tests for Section 8 — context source collection and analysis."""
from __future__ import annotations

import json
import os
import sys
from types import SimpleNamespace
from pathlib import Path

import pytest

import axt


def _mk_entry(model: str, timestamp: str) -> axt.UnifiedUsageEntry:
    return axt.UnifiedUsageEntry(
        platform="claude", model=model, timestamp=timestamp,
        session_id="s", project_path="p",
        input_tokens=1, output_tokens=1, cache_write_tokens=0, cache_read_tokens=0,
    )


def _write_transcript(path: Path, model: str, timestamp: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "type": "assistant", "timestamp": timestamp,
        "message": {"model": model, "usage": {"input_tokens": 1, "output_tokens": 1}},
    }) + "\n")


def test_estimate_tokens_empty():
    assert axt.estimate_tokens("") == 0


def test_estimate_tokens_ascii_only():
    # 35 chars → ceil(35/3.5) = 10
    assert axt.estimate_tokens("a" * 35) == 10


def test_estimate_tokens_korean():
    # Each Korean char is 1/1.5 ≈ 0.67 tokens.
    # 3 Korean chars → ceil(3/1.5) = 2
    assert axt.estimate_tokens("한글로") == 2


def test_estimate_tokens_mixed():
    # 3 Korean (~2) + 7 ASCII (~2) = ceil(2/1.5 + 7/3.5) = ceil(2 + 2) = 4
    assert axt.estimate_tokens("한글로 hello!") == 4


def test_collect_context_minimum(tmp_path: Path, monkeypatch):
    """Collecting in an empty project produces at least the 4 fixed sources."""
    home = tmp_path / "home"
    home.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()
    ip = tmp_path / "installed_plugins.json"

    # Avoid spawning real git/claude.
    monkeypatch.setattr("axt.get_claude_version", lambda: "0.0.0-test")
    monkeypatch.setattr("axt.get_git_status", lambda _: "")

    sources = axt.collect_context_sources(
        home_dir=home, project_dir=proj, installed_plugins_path=ip,
    )
    categories = {s.category for s in sources}
    # Always present (fixed sources).
    assert "system-prompt" in categories
    assert "git-status" in categories
    assert "user-context" in categories
    # Percentages sum to ~100%.
    pct_sum = sum(s.percentage for s in sources)
    assert abs(pct_sum - 100.0) < 0.5


def test_collect_context_with_claude_md(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "CLAUDE.md").write_text("Project guidance here.")
    monkeypatch.setattr("axt.get_claude_version", lambda: "0.0.0")
    monkeypatch.setattr("axt.get_git_status", lambda _: "")

    sources = axt.collect_context_sources(
        home_dir=home, project_dir=proj, installed_plugins_path=tmp_path / "ip.json",
    )
    claude_mds = [s for s in sources if s.category == "claude-md"]
    assert len(claude_mds) == 1
    assert "CLAUDE.md (project)" in claude_mds[0].name


def test_context_source_scope_classification(tmp_path: Path, monkeypatch):
    """Project files are scope='project'; global/user/fixed sources stay 'global'."""
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    proj = tmp_path / "proj"
    proj.mkdir()
    (home / "CLAUDE.md").write_text("Global guidance.")
    (proj / "CLAUDE.md").write_text("Project guidance.")
    monkeypatch.setattr("axt.get_claude_version", lambda: "0.0.0")
    monkeypatch.setattr("axt.get_git_status", lambda _: "")

    sources = axt.collect_context_sources(
        home_dir=home, project_dir=proj, installed_plugins_path=tmp_path / "ip.json",
    )
    by_name = {s.name: s for s in sources}
    assert by_name["CLAUDE.md (project)"].scope == "project"
    assert by_name["CLAUDE.md (global)"].scope == "global"
    # Fixed baseline sources are always global; git-status follows the project.
    assert by_name["System Prompt"].scope == "global"
    assert by_name["User Context"].scope == "global"
    assert by_name["Git Status"].scope == "project"


def test_context_rows_group_by_scope_project_first(tmp_path: Path, monkeypatch):
    """_context_rows splits a category into (category, scope) rows and orders
    every project row ahead of every global row."""
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    proj = tmp_path / "proj"
    proj.mkdir()
    (home / "CLAUDE.md").write_text("Global guidance, fairly long " * 5)
    (proj / "CLAUDE.md").write_text("Project guidance.")
    monkeypatch.setattr("axt.get_claude_version", lambda: "0.0.0")
    monkeypatch.setattr("axt.get_git_status", lambda _: "")

    analysis = axt.analyze_context(
        home_dir=home, project_dir=proj,
        installed_plugins_path=tmp_path / "ip.json", model="claude-opus-4-8",
    )
    rows = axt._context_rows(analysis)
    # claude-md appears twice — once per scope — not collapsed into one row.
    claude_rows = [r for r in rows if r.category == "claude-md"]
    assert {r.scope for r in claude_rows} == {"project", "global"}
    # No global row precedes any project row.
    scopes = [r.scope for r in rows]
    last_project = max((i for i, s in enumerate(scopes) if s == "project"), default=-1)
    first_global = min((i for i, s in enumerate(scopes) if s == "global"), default=len(scopes))
    assert last_project < first_global


def test_analyze_context_includes_cost_impact(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.setattr("axt.get_claude_version", lambda: "0.0.0")
    monkeypatch.setattr("axt.get_git_status", lambda _: "")

    analysis = axt.analyze_context(
        home_dir=home, project_dir=proj,
        installed_plugins_path=tmp_path / "ip.json",
        model="claude-opus-4-7",
        avg_turns_per_session=10,
        avg_sessions_per_day=2,
    )
    assert analysis.total_tokens > 0
    assert analysis.context_window_size == 1_000_000
    assert 0 < analysis.used_percent < 100
    assert analysis.cost_impact.model == "claude-opus-4-7"
    # 9 turn-reads + 1 write, with positive token total.
    assert analysis.cost_impact.per_session_cost > 0


def test_detect_current_model_prefers_most_recent_entry(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
    entries = [
        _mk_entry("claude-opus-4-6", "2026-05-01T00:00:00Z"),
        _mk_entry("claude-opus-4-8", "2026-05-30T00:00:00Z"),
    ]
    assert axt.detect_current_model(entries) == "claude-opus-4-8"


def test_detect_current_model_skips_unknown_and_synthetic(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
    entries = [
        _mk_entry("claude-opus-4-8", "2026-05-01T00:00:00Z"),
        _mk_entry("unknown", "2026-05-30T00:00:01Z"),
        _mk_entry("<synthetic>", "2026-05-30T00:00:02Z"),
    ]
    # Falls back past the trailing non-real models to the real one.
    assert axt.detect_current_model(entries) == "claude-opus-4-8"


def test_detect_current_model_env_override(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-sonnet-4-6")
    entries = [_mk_entry("claude-opus-4-8", "2026-05-30T00:00:00Z")]
    assert axt.detect_current_model(entries) == "claude-sonnet-4-6"


def test_detect_current_model_scans_transcripts(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
    projects = tmp_path / "projects"
    f = projects / "proj" / "sess.jsonl"
    f.parent.mkdir(parents=True)
    f.write_text("\n".join(json.dumps(r) for r in [
        {"type": "assistant", "timestamp": "2026-05-30T00:00:00Z",
         "message": {"model": "claude-opus-4-8", "usage": {"input_tokens": 1, "output_tokens": 1}}},
    ]) + "\n")
    monkeypatch.setattr("axt.core.PATHS", SimpleNamespace(projects=projects))
    # No entries passed → must discover the model from the newest transcript.
    assert axt.detect_current_model() == "claude-opus-4-8"


def test_detect_current_model_fallback_default(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
    monkeypatch.setattr("axt.core.PATHS", SimpleNamespace(projects=tmp_path / "empty"))
    assert axt.detect_current_model() == axt.DEFAULT_MODEL
    assert axt.DEFAULT_MODEL == "claude-opus-4-8"


def test_detect_current_model_scopes_to_project_dir(tmp_path: Path, monkeypatch):
    """The session in *this* project dir wins over a globally more-recent
    transcript from a different project (concurrent session contamination)."""
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
    import os as _os
    projects = tmp_path / "projects"
    cwd = tmp_path / "myproj"
    enc = str(cwd).replace("/", "-").replace(".", "-")
    _write_transcript(projects / enc / "s.jsonl", "claude-opus-4-8", "2026-05-30T00:00:00Z")
    other = projects / "-some-other-proj" / "s.jsonl"
    _write_transcript(other, "claude-opus-4-7", "2026-05-30T00:00:00Z")
    _os.utime(other, (3_000_000_000, 3_000_000_000))  # globally newest
    monkeypatch.setattr("axt.core.PATHS", SimpleNamespace(projects=projects))

    assert axt.detect_current_model(project_dir=cwd) == "claude-opus-4-8"
    # Proof the scoping matters: unscoped picks the contaminating session.
    assert axt.detect_current_model() == "claude-opus-4-7"


def test_detect_current_model_project_dir_without_transcripts_falls_back(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
    projects = tmp_path / "projects"
    _write_transcript(projects / "-some-proj" / "s.jsonl", "claude-opus-4-7", "2026-05-30T00:00:00Z")
    monkeypatch.setattr("axt.core.PATHS", SimpleNamespace(projects=projects))
    # cwd has no transcript dir → fall back to the global most-recent.
    assert axt.detect_current_model(project_dir=tmp_path / "no-session") == "claude-opus-4-7"


def test_detect_current_model_synthetic_only_transcript_falls_back(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
    projects = tmp_path / "projects"
    f = projects / "proj" / "sess.jsonl"
    f.parent.mkdir(parents=True)
    f.write_text("\n".join(json.dumps(r) for r in [
        {"type": "assistant", "timestamp": "2026-05-30T00:00:00Z",
         "message": {"model": "<synthetic>", "usage": {"input_tokens": 1, "output_tokens": 1}}},
    ]) + "\n")
    monkeypatch.setattr("axt.core.PATHS", SimpleNamespace(projects=projects))
    # Newest transcript carries no real model → fall through to the default.
    assert axt.detect_current_model() == axt.DEFAULT_MODEL


def test_analyze_context_default_model_is_current(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"; home.mkdir()
    proj = tmp_path / "proj"; proj.mkdir()
    monkeypatch.setattr("axt.get_claude_version", lambda: "0.0.0")
    monkeypatch.setattr("axt.get_git_status", lambda _: "")
    analysis = axt.analyze_context(
        home_dir=home, project_dir=proj, installed_plugins_path=tmp_path / "ip.json",
    )
    assert analysis.model == axt.DEFAULT_MODEL


def test_add_context_hints_classifies_categories():
    sources = [
        axt.ContextSource(name="System Prompt", category="system-prompt", path="", chars=0,
                          estimated_tokens=4200, percentage=0, actionable=False, hint=None, content=None),
        axt.ContextSource(name="Big CLAUDE.md", category="claude-md", path="", chars=0,
                          estimated_tokens=900, percentage=0, actionable=True, hint=None, content=None),
        axt.ContextSource(name="Small Skill", category="skills", path="", chars=0,
                          estimated_tokens=20, percentage=0, actionable=True, hint=None, content=None),
        axt.ContextSource(name="MCP X", category="mcp-tools", path="", chars=0,
                          estimated_tokens=5, percentage=0, actionable=False, hint=None, content=None),
    ]
    axt.add_context_hints(sources)
    assert "fixed" in sources[0].hint
    assert "review for unnecessary sections" in sources[1].hint
    assert sources[3].hint == "deferred — minimal context impact"


def test_build_system_prompt_preview_contains_version():
    out = axt.build_system_prompt_preview("0.5.1")
    assert "v0.5.1" in out
    assert "Tool definitions" in out


def test_build_user_context_preview_lists_environment(tmp_path: Path):
    out = axt.build_user_context_preview(tmp_path / "home", tmp_path / "proj")
    assert "homeDir" in out
    assert "projectDir" in out
    assert "currentDate" in out


def test_build_hook_preview():
    h = axt.HookInfo(event="SessionStart", matcher="*", source="user", source_path="/x",
                     type="command", command="echo hi", timeout=5000)
    out = axt.build_hook_preview(h)
    assert "Hook: SessionStart" in out
    assert "Command: echo hi" in out
    assert "Timeout: 5000ms" in out


def test_category_labels_complete():
    """Every category in source code should have a human-readable label."""
    expected = {"system-prompt", "claude-md", "settings", "memory", "skills",
                "mcp-tools", "plugins", "hooks", "commands", "agents",
                "git-status", "user-context"}
    assert set(axt.CATEGORY_LABELS.keys()) == expected


# ── token estimation: CJK / Japanese coverage ───────────────────────────────


def test_estimate_tokens_japanese_hiragana():
    # Hiragana counts as CJK (1/1.5). 3 chars → ceil(3/1.5) = 2.
    assert axt.estimate_tokens("ひらが") == 2


def test_estimate_tokens_cjk_han():
    # Han ideographs are CJK. 6 chars → ceil(6/1.5) = 4.
    assert axt.estimate_tokens("漢字漢字漢字") == 4


# ── _safe_read_text / _safe_listdir ──────────────────────────────────────────


def test_safe_read_text_missing_returns_none(tmp_path: Path):
    assert axt._safe_read_text(tmp_path / "nope.txt") is None


def test_safe_read_text_directory_returns_none(tmp_path: Path):
    d = tmp_path / "adir"
    d.mkdir()
    # is_file() is False for a directory.
    assert axt._safe_read_text(d) is None


def test_safe_read_text_reads_file(tmp_path: Path):
    p = tmp_path / "a.txt"
    p.write_text("hello")
    assert axt._safe_read_text(p) == "hello"


def test_safe_listdir_missing_returns_empty(tmp_path: Path):
    assert axt._safe_listdir(tmp_path / "nope") == []


def test_safe_read_text_undecodable_returns_none(tmp_path: Path):
    p = tmp_path / "binary.bin"
    # Invalid UTF-8 byte sequence triggers UnicodeDecodeError → None.
    p.write_bytes(b"\xff\xfe\x00\x80garbage")
    assert axt._safe_read_text(p) is None


# ── _truncate_memory ─────────────────────────────────────────────────────────


def test_truncate_memory_line_limit():
    content = "\n".join(f"line{i}" for i in range(500))
    out = axt._truncate_memory(content)
    assert out.count("\n") == axt.MEMORY_LINE_LIMIT - 1  # 200 lines → 199 newlines
    assert "line0" in out
    assert "line200" not in out


def test_truncate_memory_byte_limit():
    # One huge single line exceeding the byte budget — the while-loop trims it.
    content = "X" * (axt.MEMORY_BYTE_LIMIT + 5000)
    out = axt._truncate_memory(content)
    assert len(out.encode("utf-8")) <= axt.MEMORY_BYTE_LIMIT


# ── delete_memory_file ────────────────────────────────────────────────────────


def test_delete_memory_file_removes_file_and_index_line(tmp_path: Path):
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir()
    (mem_dir / "MEMORY.md").write_text(
        "# Memory index\n"
        "- [Branching policy](branching-policy.md) — hook\n"
        "- [Other](other.md) — hook\n"
    )
    (mem_dir / "branching-policy.md").write_text("content")

    axt.delete_memory_file(mem_dir / "branching-policy.md")

    assert not (mem_dir / "branching-policy.md").exists()
    index = (mem_dir / "MEMORY.md").read_text()
    assert "branching-policy.md" not in index
    assert "other.md" in index


def test_delete_memory_file_missing_index_is_noop(tmp_path: Path):
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir()
    (mem_dir / "topic.md").write_text("content")

    axt.delete_memory_file(mem_dir / "topic.md")  # no MEMORY.md → no error

    assert not (mem_dir / "topic.md").exists()


def test_delete_memory_file_deleting_index_itself_skips_strip(tmp_path: Path):
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir()
    (mem_dir / "MEMORY.md").write_text("# Memory index\n")

    axt.delete_memory_file(mem_dir / "MEMORY.md")

    assert not (mem_dir / "MEMORY.md").exists()


def test_delete_memory_file_rejects_path_outside_memory_dir(tmp_path: Path):
    (tmp_path / "notes.md").write_text("content")
    with pytest.raises(ValueError):
        axt.delete_memory_file(tmp_path / "notes.md")
    assert (tmp_path / "notes.md").exists()


# ── get_claude_version / get_git_status error handling ───────────────────────


def test_get_claude_version_handles_oserror(monkeypatch):
    import subprocess

    def _raise(*a, **k):
        raise OSError("no claude binary")

    monkeypatch.setattr(subprocess, "run", _raise)
    assert axt.get_claude_version() == "unknown"


def test_get_claude_version_handles_timeout(monkeypatch):
    import subprocess

    def _raise(*a, **k):
        raise subprocess.TimeoutExpired(cmd=a[0], timeout=3)

    monkeypatch.setattr(subprocess, "run", _raise)
    assert axt.get_claude_version() == "unknown"


def test_get_git_status_handles_oserror(monkeypatch, tmp_path: Path):
    import subprocess

    def _raise(*a, **k):
        raise OSError("git missing")

    monkeypatch.setattr(subprocess, "run", _raise)
    assert axt.get_git_status(tmp_path) == ""


def _fake_proc(stdout: str):
    import subprocess

    return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr="")


def test_get_claude_version_returns_stdout(monkeypatch):
    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _fake_proc("1.2.3 (Claude Code)\n"))
    assert axt.get_claude_version() == "1.2.3 (Claude Code)"


def test_get_claude_version_blank_stdout_falls_back(monkeypatch):
    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _fake_proc("   \n"))
    assert axt.get_claude_version() == "unknown"


def test_get_git_status_returns_stdout(monkeypatch, tmp_path: Path):
    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _fake_proc("On branch main\n"))
    assert axt.get_git_status(tmp_path) == "On branch main"


# ── rich collection: every dynamic category populated ────────────────────────


def _isolate_paths(tmp_path: Path, monkeypatch) -> None:
    """Point PATHS/HOME at empty tmp so list_* helpers don't read real home."""
    nohome = tmp_path / "nohome"
    monkeypatch.setattr("axt.HOME", nohome)
    monkeypatch.setattr("axt.PATHS", axt.Paths(
        claude_dir=nohome / ".claude",
        settings=nohome / ".claude" / "settings.json",
        installed_plugins=nohome / ".claude" / "plugins" / "installed_plugins.json",
        skills=nohome / ".claude" / "skills",
    ))


def test_collect_context_memory_and_settings(tmp_path: Path, monkeypatch):
    _isolate_paths(tmp_path, monkeypatch)
    monkeypatch.setattr("axt.get_claude_version", lambda: "0.0.0")
    monkeypatch.setattr("axt.get_git_status", lambda _: "M file.py")

    home = tmp_path / "home"
    proj = tmp_path / "proj"
    proj.mkdir(parents=True)

    # Global settings file.
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text('{"enabledPlugins": {}}')

    # Memory dir (encoded project path under home/.claude/projects, named the
    # way Claude Code does: `/` and `.` → `-`, leading dash preserved).
    project_key = axt._encode_project_dir_name(proj)
    mem_dir = home / ".claude" / "projects" / project_key / "memory"
    mem_dir.mkdir(parents=True)
    (mem_dir / "MEMORY.md").write_text("# Memory index\n- topic one\n")
    (mem_dir / "branching.md").write_text("Work on develop branch.")

    sources = axt.collect_context_sources(
        home_dir=home, project_dir=proj,
        installed_plugins_path=tmp_path / "ip.json",
    )
    by_cat: dict[str, list] = {}
    for s in sources:
        by_cat.setdefault(s.category, []).append(s)

    settings_srcs = by_cat["settings"]
    assert any("settings.json (global)" in s.name for s in settings_srcs)

    memory_srcs = by_cat["memory"]
    names = {s.name for s in memory_srcs}
    assert "MEMORY.md" in names
    assert "Memory: branching" in names
    # Seeded memory has non-trivial content → positive token estimate.
    assert all(s.estimated_tokens > 0 for s in memory_srcs)

    # git-status source carries the stubbed status text, and its token count
    # is estimated from that text (not a fixed constant).
    git_srcs = by_cat["git-status"]
    assert "M file.py" in (git_srcs[0].content or "")
    assert git_srcs[0].estimated_tokens == axt.estimate_tokens(git_srcs[0].content)


def test_collect_context_skips_non_md_memory_file(tmp_path: Path, monkeypatch):
    """A non-.md file in the project memory dir is not turned into a source;
    a readable .md memory file is."""
    _isolate_paths(tmp_path, monkeypatch)
    monkeypatch.setattr("axt.get_claude_version", lambda: "0.0.0")
    monkeypatch.setattr("axt.get_git_status", lambda _: "")
    home = tmp_path / "home"
    proj = tmp_path / "proj"
    proj.mkdir(parents=True)
    (home / ".claude").mkdir(parents=True)
    mem_dir = home / ".claude" / "projects" / axt._encode_project_dir_name(proj) / "memory"
    mem_dir.mkdir(parents=True)
    (mem_dir / "notes.md").write_text("# memory note\nbody\n")
    (mem_dir / "skipme.txt").write_text("ignored")

    sources = axt.collect_context_sources(
        home_dir=home, project_dir=proj, installed_plugins_path=tmp_path / "ip.json")
    names = [s.name for s in sources if s.category == "memory"]
    assert any("notes" in n for n in names)
    assert not any("skipme" in n for n in names)


def test_collect_context_skips_unreadable_md_memory_file(tmp_path: Path, monkeypatch):
    """A .md memory file that fails to read (content is None) produces no
    Memory source for it."""
    _isolate_paths(tmp_path, monkeypatch)
    monkeypatch.setattr("axt.get_claude_version", lambda: "0.0.0")
    monkeypatch.setattr("axt.get_git_status", lambda _: "")
    home = tmp_path / "home"
    proj = tmp_path / "proj"
    proj.mkdir(parents=True)
    (home / ".claude").mkdir(parents=True)
    mem_dir = home / ".claude" / "projects" / axt._encode_project_dir_name(proj) / "memory"
    mem_dir.mkdir(parents=True)
    (mem_dir / "broken.md").write_text("x")
    real_read = axt._safe_read_text
    monkeypatch.setattr("axt._safe_read_text",
                        lambda p: None if str(p).endswith("broken.md") else real_read(p))

    sources = axt.collect_context_sources(
        home_dir=home, project_dir=proj, installed_plugins_path=tmp_path / "ip.json")
    assert not any("broken" in s.name for s in sources if s.category == "memory")


def test_collect_context_project_settings_from_project_tree(tmp_path: Path, monkeypatch):
    """Project settings are read from <proj>/.claude/settings*.json — the paths
    Claude Code actually loads — not from ~/.claude/projects/<key>/."""
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    proj = tmp_path / "proj"
    (proj / ".claude").mkdir(parents=True)
    (proj / ".claude" / "settings.json").write_text('{"permissions": {}}')
    (proj / ".claude" / "settings.local.json").write_text('{"env": {}}')
    monkeypatch.setattr("axt.get_claude_version", lambda: "0.0.0")
    monkeypatch.setattr("axt.get_git_status", lambda _: "")

    sources = axt.collect_context_sources(
        home_dir=home, project_dir=proj, installed_plugins_path=tmp_path / "ip.json",
    )
    settings = {s.name: s for s in sources if s.category == "settings"}
    assert "settings.json (project)" in settings
    assert "settings.local.json (project)" in settings
    assert settings["settings.json (project)"].scope == "project"
    assert settings["settings.json (project)"].path == str(proj / ".claude" / "settings.json")


def test_encode_project_dir_name_matches_claude_code_rule():
    # `/` and `.` both collapse to `-`, and the leading dash is preserved —
    # exactly how Claude Code names dirs under ~/.claude/projects.
    assert axt._encode_project_dir_name("/Users/x/my.proj") == "-Users-x-my-proj"
    assert axt._encode_project_dir_name("/a/b") == "-a-b"


def test_collect_context_with_plugin_skills_mcp_commands_agents(tmp_path: Path, monkeypatch):
    """Exercise plugins/skills/mcp/commands/agents collection branches at once."""
    import json

    home = tmp_path / "home"
    proj = tmp_path / "proj"
    (proj / ".claude" / "commands").mkdir(parents=True)
    (proj / ".claude" / "agents").mkdir(parents=True)
    (proj / ".claude" / "skills" / "proj-skill").mkdir(parents=True)

    # Project command + agent + skill.
    (proj / ".claude" / "commands" / "deploy.md").write_text('---\ndescription: "Deploy"\n---\n')
    (proj / ".claude" / "agents" / "helper.md").write_text('---\ndescription: "Helper agent"\n---\n')
    (proj / ".claude" / "skills" / "proj-skill" / "SKILL.md").write_text(
        '---\nname: ProjSkill\ndescription: A handy skill.\n---\nbody\n'
    )

    # Installed plugin (enabled) with an MCP server in its manifest.
    install = tmp_path / "plug"
    (install / ".claude-plugin").mkdir(parents=True)
    (install / ".claude-plugin" / "plugin.json").write_text(json.dumps({
        "name": "myplug", "description": "A plugin", "version": "1.0.0",
        "mcpServers": {"srv1": {"command": "run-srv"}},
    }))
    ip = tmp_path / "ip.json"
    ip.write_text(json.dumps({
        "version": 2,
        "plugins": {"myplug@mkt": [{"scope": "user", "installPath": str(install),
                                    "version": "1.0.0", "installedAt": "", "lastUpdated": ""}]},
    }))

    # Global settings enabling the plugin (read at home/.claude/settings.json).
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text(json.dumps({"enabledPlugins": {"myplug@mkt": True}}))

    # Isolate PATHS so list_all_skills/list_commands user dirs are empty,
    # but installed_plugins/settings point at our seeds.
    monkeypatch.setattr("axt.HOME", home)
    monkeypatch.setattr("axt.PATHS", axt.Paths(
        claude_dir=home / ".claude",
        settings=home / ".claude" / "settings.json",
        installed_plugins=ip,
        skills=home / ".claude" / "skills",
    ))
    monkeypatch.setattr("axt.get_claude_version", lambda: "0.0.0")
    monkeypatch.setattr("axt.get_git_status", lambda _: "")

    sources = axt.collect_context_sources(
        home_dir=home, project_dir=proj, installed_plugins_path=ip,
    )
    cats = {}
    for s in sources:
        cats.setdefault(s.category, []).append(s)

    # Skills: project skill present, name read from SKILL.md frontmatter.
    skill_srcs = cats.get("skills", [])
    assert any("proj-skill" in s.name for s in skill_srcs)
    assert any("ProjSkill" in (s.content or "") for s in skill_srcs)

    # MCP server from the plugin manifest.
    assert any("srv1" in s.name for s in cats.get("mcp-tools", []))

    # Plugins category lists the enabled plugin.
    assert any(s.name == "myplug" for s in cats.get("plugins", []))

    # Commands + agents from the project.
    assert any(s.name == "deploy" for s in cats.get("commands", []))
    assert any(s.name == "helper" for s in cats.get("agents", []))


def test_collect_context_mcp_covers_all_registration_sources(tmp_path: Path, monkeypatch):
    """mcp-tools collects user (~/.claude.json) and project (.mcp.json) servers
    — not just plugin manifests — with registration scope mapped to context
    scope; disabled servers never load into a session and are skipped."""
    import json

    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    proj = tmp_path / "proj"
    proj.mkdir()

    (home / ".claude.json").write_text(json.dumps({
        "mcpServers": {"user-srv": {"command": "run-user"}},
        "projects": {str(proj): {
            "mcpServers": {"proj-srv": {"command": "run-proj"}},
            "disabledMcpServers": ["dead-srv"],
        }},
    }))
    (proj / ".mcp.json").write_text(json.dumps({
        "mcpServers": {
            "file-srv": {"command": "run-file"},
            "dead-srv": {"command": "run-dead"},
        },
    }))
    monkeypatch.setattr("axt.get_claude_version", lambda: "0.0.0")
    monkeypatch.setattr("axt.get_git_status", lambda _: "")

    sources = axt.collect_context_sources(
        home_dir=home, project_dir=proj, installed_plugins_path=tmp_path / "ip.json",
    )
    mcp = {s.name: s for s in sources if s.category == "mcp-tools"}
    assert "user-srv" in mcp and mcp["user-srv"].scope == "global"
    assert "proj-srv" in mcp and mcp["proj-srv"].scope == "project"
    assert "file-srv" in mcp and mcp["file-srv"].scope == "project"
    # Disabled for this project → not part of the session context.
    assert "dead-srv" not in mcp
    # Built-ins are opt-in and not enabled here → also absent.
    assert "computer-use" not in mcp


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need elevation")
def test_collect_context_dedups_symlinked_skill(tmp_path: Path, monkeypatch):
    """A skill reachable twice — the real dir in ~/.agents/skills plus a
    symlink in ~/.claude/skills — is counted once in the skills category."""
    home = tmp_path / "home"
    proj = tmp_path / "proj"
    proj.mkdir()
    real = home / ".agents" / "skills" / "dup-skill"
    real.mkdir(parents=True)
    (real / "SKILL.md").write_text("---\nname: DupSkill\ndescription: d\n---\nbody")
    (home / ".claude" / "skills").mkdir(parents=True)
    os.symlink(real, home / ".claude" / "skills" / "dup-skill")

    monkeypatch.setattr("axt.HOME", home)
    monkeypatch.setattr("axt.PATHS", axt.Paths(
        claude_dir=home / ".claude",
        settings=home / ".claude" / "settings.json",
        installed_plugins=tmp_path / "ip.json",
        skills=home / ".claude" / "skills",
    ))
    monkeypatch.setattr("axt.get_claude_version", lambda: "0.0.0")
    monkeypatch.setattr("axt.get_git_status", lambda _: "")

    sources = axt.collect_context_sources(
        home_dir=home, project_dir=proj,
        installed_plugins_path=tmp_path / "ip.json",
    )
    dup_srcs = [s for s in sources if s.category == "skills" and "dup-skill" in s.name]
    assert len(dup_srcs) == 1


def test_collect_context_includes_sessionstart_hook(tmp_path: Path, monkeypatch):
    """Only SessionStart / UserPromptSubmit hooks contribute to the hooks category."""
    import json

    home = tmp_path / "home"
    proj = tmp_path / "proj"
    proj.mkdir(parents=True)
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text(json.dumps({
        "hooks": {
            "SessionStart": [{"hooks": [{"type": "command", "command": "echo start"}]}],
            "Stop": [{"hooks": [{"type": "command", "command": "echo stop"}]}],
        }
    }))

    _isolate_paths(tmp_path, monkeypatch)
    monkeypatch.setattr("axt.HOME", home)
    monkeypatch.setattr("axt.get_claude_version", lambda: "0.0.0")
    monkeypatch.setattr("axt.get_git_status", lambda _: "")

    sources = axt.collect_context_sources(
        home_dir=home, project_dir=proj, installed_plugins_path=tmp_path / "ip.json",
    )
    hook_srcs = [s for s in sources if s.category == "hooks"]
    # SessionStart is included; the Stop hook is filtered out.
    assert len(hook_srcs) == 1
    assert "SessionStart" in hook_srcs[0].name
    assert hook_srcs[0].estimated_tokens == axt.FIXED_HOOK_OUTPUT_TOKENS


# ── add_context_hints: remaining branches ───────────────────────────────────


def test_add_context_hints_memory_old_and_recent(tmp_path: Path):
    import os
    import time

    old = tmp_path / "old.md"
    old.write_text("stale memory content " * 20)
    # Set mtime to ~100 days ago.
    hundred_days = time.time() - 100 * 86400
    os.utime(old, (hundred_days, hundred_days))

    recent = tmp_path / "recent.md"
    recent.write_text("fresh memory content " * 20)

    sources = [
        axt.ContextSource(name="Old", category="memory", path=str(old), chars=0,
                          estimated_tokens=300, percentage=0, actionable=True),
        axt.ContextSource(name="Recent", category="memory", path=str(recent), chars=0,
                          estimated_tokens=300, percentage=0, actionable=True),
    ]
    axt.add_context_hints(sources)
    assert "not modified in" in sources[0].hint
    assert ">90 days" in sources[0].hint
    # Recent file: no staleness hint, but >100 tok generic hint applies.
    assert "not modified" not in (sources[1].hint or "")
    assert sources[1].hint == "300 tok"


def test_add_context_hints_hooks_and_git_and_top_skill():
    sources = [
        axt.ContextSource(name="Hook A", category="hooks", path="", chars=0,
                          estimated_tokens=200, percentage=0, actionable=False),
        axt.ContextSource(name="Git", category="git-status", path="", chars=0,
                          estimated_tokens=150, percentage=0, actionable=False),
        axt.ContextSource(name="BigSkill", category="skills", path="", chars=0,
                          estimated_tokens=5000, percentage=0, actionable=True),
        axt.ContextSource(name="Cmd", category="commands", path="", chars=0,
                          estimated_tokens=250, percentage=0, actionable=True),
        axt.ContextSource(name="TinyCmd", category="commands", path="", chars=0,
                          estimated_tokens=5, percentage=0, actionable=True),
    ]
    axt.add_context_hints(sources)
    assert sources[0].hint == "~200 tok estimated output"
    assert sources[1].hint == "150 tok (live estimate)"
    # BigSkill is among the top-3 token consumers.
    assert "top context consumer" in sources[2].hint
    # Generic command hint fires above 100 tok, stays None below.
    assert sources[3].hint == "250 tok"
    assert sources[4].hint is None


def test_add_context_hints_memory_unreadable_mtime_only_token_hint(tmp_path: Path, monkeypatch):
    """When stat() raises, the staleness branch is skipped but the >100 tok hint still applies."""
    src = axt.ContextSource(name="Mem", category="memory", path=str(tmp_path / "gone.md"),
                            chars=0, estimated_tokens=300, percentage=0, actionable=True)

    real_stat = Path.stat

    def _boom(self, *a, **k):
        if str(self).endswith("gone.md"):
            raise OSError("stat failed")
        return real_stat(self, *a, **k)

    monkeypatch.setattr(Path, "stat", _boom)
    axt.add_context_hints([src])
    assert src.hint == "300 tok"


def test_collect_context_swallows_helper_oserrors(tmp_path: Path, monkeypatch):
    """Each list_* helper raising OSError is caught; collection still yields fixed sources."""
    home = tmp_path / "home"
    home.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()

    def _raise(*a, **k):
        raise OSError("disk gone")

    monkeypatch.setattr("axt.list_all_skills", _raise)
    monkeypatch.setattr("axt.list_installed_plugins", _raise)
    monkeypatch.setattr("axt.list_hooks", _raise)
    monkeypatch.setattr("axt.list_commands", _raise)
    monkeypatch.setattr("axt.list_all_agents", _raise)
    monkeypatch.setattr("axt.get_claude_version", lambda: "0.0.0")
    monkeypatch.setattr("axt.get_git_status", lambda _: "")

    sources = axt.collect_context_sources(
        home_dir=home, project_dir=proj, installed_plugins_path=tmp_path / "ip.json",
    )
    cats = {s.category for s in sources}
    # Dynamic categories were skipped due to OSError; fixed ones survive.
    assert "skills" not in cats
    assert "commands" not in cats
    assert {"system-prompt", "git-status", "user-context"} <= cats


def test_add_context_hints_small_claude_md_no_hint():
    sources = [
        axt.ContextSource(name="Small CLAUDE.md", category="claude-md", path="", chars=0,
                          estimated_tokens=100, percentage=0, actionable=True),
    ]
    axt.add_context_hints(sources)
    # <=500 tok claude-md gets no hint.
    assert sources[0].hint is None


# ── build_hook_preview: minimal hook ─────────────────────────────────────────


def test_build_hook_preview_mcp_fields():
    h = axt.HookInfo(event="Stop", matcher="", source="user", source_path="/x",
                     type="mcp_tool", server="srv", tool="run")
    out = axt.build_hook_preview(h)
    assert "Type: mcp_tool" in out
    assert "MCP Server: srv" in out
    assert "Tool: run" in out
    # Empty matcher → no "Matcher:" line.
    assert "Matcher:" not in out


def test_build_hook_preview_http_url_line():
    h = axt.HookInfo(event="UserPromptSubmit", matcher="*", source="user", source_path="/x",
                     type="http", url="https://hooks.example/run")
    out = axt.build_hook_preview(h)
    assert "URL: https://hooks.example/run" in out


def test_collect_context_skips_disabled_plugin(tmp_path: Path, monkeypatch):
    """A disabled plugin must not appear in the plugins category (continue branch)."""
    import json

    home = tmp_path / "home"
    proj = tmp_path / "proj"
    proj.mkdir(parents=True)

    install = tmp_path / "plug"
    (install / ".claude-plugin").mkdir(parents=True)
    (install / ".claude-plugin" / "plugin.json").write_text(json.dumps({
        "name": "offplug", "description": "Disabled", "version": "1.0.0",
    }))
    ip = tmp_path / "ip.json"
    ip.write_text(json.dumps({
        "version": 2,
        "plugins": {"offplug@mkt": [{"scope": "user", "installPath": str(install),
                                     "version": "1.0.0", "installedAt": "", "lastUpdated": ""}]},
    }))
    (home / ".claude").mkdir(parents=True)
    # Plugin present but disabled.
    (home / ".claude" / "settings.json").write_text(json.dumps({"enabledPlugins": {"offplug@mkt": False}}))

    monkeypatch.setattr("axt.HOME", home)
    monkeypatch.setattr("axt.PATHS", axt.Paths(
        claude_dir=home / ".claude",
        settings=home / ".claude" / "settings.json",
        installed_plugins=ip,
        skills=home / ".claude" / "skills",
    ))
    monkeypatch.setattr("axt.get_claude_version", lambda: "0.0.0")
    monkeypatch.setattr("axt.get_git_status", lambda _: "")

    sources = axt.collect_context_sources(
        home_dir=home, project_dir=proj, installed_plugins_path=ip,
    )
    assert [s for s in sources if s.category == "plugins"] == []


# ─── Gap-code additions (Phase C, Agent C) ───────────────────────────────────


def _ctx_fixture_paths(tmp_path: Path, monkeypatch, home: Path, *, ip: Path | None = None) -> None:
    """Point PATHS/HOME at the given fake home so the list_* helpers used by
    collect_context_sources never read the developer's real ~/.claude."""
    monkeypatch.setattr("axt.HOME", home)
    monkeypatch.setattr("axt.PATHS", axt.Paths(
        claude_dir=home / ".claude",
        settings=home / ".claude" / "settings.json",
        installed_plugins=ip or (tmp_path / "ip.json"),
        skills=home / ".claude" / "skills",
    ))
    monkeypatch.setattr("axt.get_claude_version", lambda: "0.0.0")
    monkeypatch.setattr("axt.get_git_status", lambda _: "")


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks/.agents layout is POSIX-only here")
def test_collect_context_excludes_agents_dir_only_skill(tmp_path: Path, monkeypatch):
    """A skill that exists ONLY under `.agents/skills` is not counted.

    US-CTX03 AC1: `.agents` is the cross-agent mirror tree that Claude Code
    never reads. Prevents: the Context tab inflating the session-start token
    figure with skills Gemini CLI/Codex load but Claude does not, sending the
    user off optimizing something that costs them nothing.
    """
    # TC-UNIT-204 (US-CTX03 AC1)
    home = tmp_path / "home"
    proj = tmp_path / "proj"
    (home / ".claude" / "skills").mkdir(parents=True)
    (proj / ".claude" / "skills" / "keep").mkdir(parents=True)
    (proj / ".claude" / "skills" / "keep" / "SKILL.md").write_text(
        "---\nname: keep\ndescription: counted\n---\nbody")
    trap = home / ".agents" / "skills" / "only-here"
    trap.mkdir(parents=True)
    (trap / "SKILL.md").write_text("---\nname: only-here\ndescription: not counted\n---\nbody")

    _ctx_fixture_paths(tmp_path, monkeypatch, home)
    sources = axt.collect_context_sources(
        home_dir=home, project_dir=proj, installed_plugins_path=tmp_path / "ip.json")

    skill_names = {s.name for s in sources if s.category == "skills"}
    assert "keep" in skill_names
    assert "only-here" not in skill_names
    # And it is not smuggled in under some other category either.
    assert all("only-here" not in s.name for s in sources)


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks/.agents layout is POSIX-only here")
def test_collect_context_excludes_agents_dir_only_agent(tmp_path: Path, monkeypatch):
    """An agent that exists ONLY under `.agents` is not counted.

    US-CTX03 AC2 — same reasoning as the skills rule. Prevents: agents shared
    with other tools being billed to Claude's context budget.
    """
    # TC-UNIT-206 (US-CTX03 AC2)
    home = tmp_path / "home"
    proj = tmp_path / "proj"
    (home / ".claude" / "agents").mkdir(parents=True)
    (proj / ".claude" / "agents").mkdir(parents=True)
    (proj / ".claude" / "agents" / "keep.md").write_text(
        "---\ndescription: counted\n---\nbody")
    # Both `.agents` layouts the scanner knows: nested and flat.
    (home / ".agents" / "agents").mkdir(parents=True)
    (home / ".agents" / "agents" / "only-here.md").write_text(
        "---\ndescription: not counted\n---\nbody")
    (home / ".agents" / "only-here-flat.md").write_text(
        "---\ndescription: not counted\n---\nbody")

    _ctx_fixture_paths(tmp_path, monkeypatch, home)
    sources = axt.collect_context_sources(
        home_dir=home, project_dir=proj, installed_plugins_path=tmp_path / "ip.json")

    agent_names = {s.name for s in sources if s.category == "agents"}
    assert "keep" in agent_names
    assert "only-here" not in agent_names
    assert all("only-here" not in s.name for s in sources)


def _rich_context_fixture(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    """Disk state producing one source in each of the categories the
    `actionable` rules distinguish."""
    home = tmp_path / "home"
    proj = tmp_path / "proj"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text('{"enabledPlugins": {}}')
    (proj / ".claude" / "skills" / "sk").mkdir(parents=True)
    (proj / ".claude" / "skills" / "sk" / "SKILL.md").write_text(
        "---\nname: sk\ndescription: a skill\n---\nbody")
    (proj / ".claude" / "commands").mkdir(parents=True)
    (proj / ".claude" / "commands" / "cmd.md").write_text("---\ndescription: a command\n---\n")
    (proj / ".claude" / "agents").mkdir(parents=True)
    (proj / ".claude" / "agents" / "ag.md").write_text("---\ndescription: an agent\n---\n")
    (proj / "CLAUDE.md").write_text("Project guidance.")
    mem_dir = home / ".claude" / "projects" / axt._encode_project_dir_name(proj) / "memory"
    mem_dir.mkdir(parents=True)
    (mem_dir / "MEMORY.md").write_text("# Memory index\n- note\n")
    (home / ".claude.json").write_text(json.dumps({
        "mcpServers": {"srv": {"command": "run-srv"}},
    }))
    _ctx_fixture_paths(tmp_path, monkeypatch, home)
    return home, proj


def test_collect_context_fixed_sources_are_not_actionable(tmp_path: Path, monkeypatch):
    """The system prompt and user-context baselines are marked
    `actionable=False` by the collector itself.

    US-CTX02 AC1. Prevents: the Context tab presenting the 4,200-token system
    prompt as something the user can trim, wasting their time on a cost that
    is fixed by Claude Code.
    """
    # TC-UNIT-211 (US-CTX02 AC1)
    home, proj = _rich_context_fixture(tmp_path, monkeypatch)
    sources = axt.collect_context_sources(
        home_dir=home, project_dir=proj, installed_plugins_path=tmp_path / "ip.json")
    by_name = {s.name: s for s in sources}

    assert by_name["System Prompt"].estimated_tokens == 4200
    assert by_name["System Prompt"].actionable is False
    assert by_name["User Context"].estimated_tokens == 280
    assert by_name["User Context"].actionable is False


def test_collect_context_adjustable_sources_are_actionable(tmp_path: Path, monkeypatch):
    """Everything the user can actually change — CLAUDE.md, memory, skills,
    commands, agents and MCP tool definitions — is marked `actionable=True`.

    US-CTX02 AC2. Prevents: the tab hiding a genuinely reducible cost behind
    the "fixed" styling, so the user never learns that disabling an MCP server
    for this project would shrink their session-start context.
    """
    # TC-UNIT-212 (US-CTX02 AC2) — spec gap G-4: mcp-tools/plugins are
    # currently emitted with actionable=False; the assertion below follows the
    # user story, not the implementation.
    home, proj = _rich_context_fixture(tmp_path, monkeypatch)
    sources = axt.collect_context_sources(
        home_dir=home, project_dir=proj, installed_plugins_path=tmp_path / "ip.json")

    by_category: dict[str, list] = {}
    for s in sources:
        by_category.setdefault(s.category, []).append(s)

    for category in ("claude-md", "memory", "skills", "commands", "agents", "mcp-tools"):
        found = by_category.get(category, [])
        assert found, f"fixture produced no {category} source"
        assert all(s.actionable is True for s in found), (
            f"{category}: {[(s.name, s.actionable) for s in found]}")


def test_analyze_context_window_follows_the_model(tmp_path: Path, monkeypatch):
    """The context window and cost impact come from the requested model's
    pricing row, with a 1,000,000-token fallback for unknown models.

    US-USG06 AC2 / US-CTX01. Prevents: a Haiku user seeing "3% of window used"
    when they are actually at 15%, and an unpriced model raising instead of
    degrading to a zero-cost estimate.
    """
    # TC-UNIT-222 (US-USG06 AC2)
    home, proj = _rich_context_fixture(tmp_path, monkeypatch)
    kwargs = dict(home_dir=home, project_dir=proj,
                  installed_plugins_path=tmp_path / "ip.json")

    haiku = axt.analyze_context(model="claude-haiku-4-5", **kwargs)
    assert haiku.context_window_size == 200_000
    assert haiku.used_percent == pytest.approx(haiku.total_tokens / 200_000 * 100)
    assert haiku.cost_impact.monthly_cost > 0

    unknown = axt.analyze_context(model="gpt-9", **kwargs)
    assert unknown.context_window_size == 1_000_000
    assert unknown.used_percent == pytest.approx(unknown.total_tokens / 1_000_000 * 100)
    assert unknown.cost_impact.cache_write_cost == 0.0
    assert unknown.cost_impact.cache_read_cost_per_turn == 0.0
    assert unknown.cost_impact.monthly_cost == 0.0
    # Same disk state → same token total regardless of the pricing model.
    assert unknown.total_tokens == haiku.total_tokens


def test_collect_context_counts_home_files_once_when_project_is_home(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "CLAUDE.md").write_text("User guidance.")
    (home / ".claude" / "settings.json").write_text("{}")
    monkeypatch.setattr("axt.get_claude_version", lambda: "0.0.0")
    monkeypatch.setattr("axt.get_git_status", lambda _: "")
    sources = axt.collect_context_sources(
        home_dir=home, project_dir=home, installed_plugins_path=tmp_path / "ip.json",
    )
    paths = [s.path for s in sources if s.category in ("claude-md", "settings")]
    assert len(paths) == len(set(paths)) == 2
