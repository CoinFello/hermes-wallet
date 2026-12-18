"""The skill the plugin ships (``coinfello:playbook``).

The contract under test:
  - ``register`` hands Hermes every shipped skill, and each file exists;
  - the skill is in the shape Hermes lists (its name is its directory, and
    the description fits the 60 characters the skill index shows);
  - the skill names only tools the plugin registers, so renaming or removing
    a tool fails here until the playbook is updated with it;
  - it names every tool that can move funds, so none is used without its rules.
"""

from __future__ import annotations

import re
from pathlib import Path

from test_agent_trades import _Ctx, _load_plugin

ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / "skills" / "playbook" / "SKILL.md"
#: The tools that can move funds: the approval hook escalates exactly these.
FUND_MOVING = ("coinfello_execute", "coinfello_chat")


def _frontmatter(text: str) -> dict[str, str]:
    block = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    assert block, "the skill has no frontmatter"
    fields = {}
    for line in block.group(1).splitlines():
        top = re.match(r"^([a-z_-]+):\s*(.+)$", line)
        if top:
            fields[top.group(1)] = top.group(2).strip().strip("\"'")
    return fields


def _registered(monkeypatch) -> set[str]:
    """The tools ``register`` hands Hermes."""
    ctx = _Ctx()
    _load_plugin(monkeypatch).register(ctx)
    return set(ctx.tools)


def test_register_hands_hermes_every_shipped_skill(monkeypatch):
    plugin = _load_plugin(monkeypatch)
    ctx = _Ctx()
    plugin.register(ctx)
    assert sorted(ctx.skills) == sorted(plugin.SKILLS) == ["playbook"]
    for name, path in ctx.skills.items():
        assert Path(path) == ROOT / "skills" / name / "SKILL.md"
        assert Path(path).is_file()
    # Every skill directory in the repo is registered: none ships unlisted.
    shipped = sorted(p.parent.name for p in (ROOT / "skills").glob("*/SKILL.md"))
    assert shipped == sorted(plugin.SKILLS)


def test_the_skill_is_in_the_shape_hermes_lists():
    fields = _frontmatter(SKILL.read_text())
    assert fields["name"] == SKILL.parent.name == "playbook"
    assert re.fullmatch(r"[a-zA-Z0-9_-]+", fields["name"])
    assert 0 < len(fields["description"]) <= 60, fields["description"]
    assert fields["description"].startswith("Use when ")


def test_the_skill_names_only_tools_the_plugin_registers(monkeypatch):
    named = set(re.findall(r"`(coinfello_[a-z_]+)`", SKILL.read_text()))
    assert named, "the playbook names no tool"
    assert sorted(named - _registered(monkeypatch)) == []


def test_the_skill_names_every_tool_that_can_move_funds(monkeypatch):
    text = SKILL.read_text()
    registered = _registered(monkeypatch)
    assert set(FUND_MOVING) <= registered
    prepares = sorted(name for name in registered if name.startswith("coinfello_prepare_"))
    assert prepares
    for name in (*FUND_MOVING, *prepares):
        assert f"`{name}`" in text, name
