"""Regression: control-node (delegate_to: localhost) command/shell tasks must
override the ansible_become VARIABLE (inventory sets it to yes for targets; a
variable beats the `become:` keyword), otherwise sudo runs on the control node.
Play-level `vars: ansible_become: false` also counts."""
import pathlib

import pytest

yaml = pytest.importorskip("yaml")

ROOT = pathlib.Path(__file__).resolve().parents[1]
FILES = [*ROOT.glob("roles/*/tasks/*.yml"), ROOT / "upgrade.yml", ROOT / "plan.yml", ROOT / "check.yml"]
EXEC_MODULES = {"command", "shell", "script", "raw", "ansible.builtin.command", "ansible.builtin.shell"}
OFF = (False, "false", "no")


def _tasks(items):
    for t in items or []:
        if not isinstance(t, dict):
            continue
        for key in ("block", "rescue", "always", "tasks"):
            if key in t:
                yield from _tasks(t[key])
        yield t


def _off(d):
    return ((d or {}).get("vars") or {}).get("ansible_become") in OFF


@pytest.mark.parametrize("path", [f for f in FILES if f.exists()], ids=lambda p: str(p.relative_to(ROOT)))
def test_localhost_exec_tasks_disable_become_var(path):
    data = yaml.safe_load(path.read_text()) or []
    bad = []
    for item in data:
        play_off = isinstance(item, dict) and "hosts" in item and _off(item)
        for t in _tasks([item] if "hosts" not in item else item.get("tasks")):
            if t.get("delegate_to") == "localhost" and EXEC_MODULES & set(t):
                if not (play_off or _off(t)):
                    bad.append(t.get("name", "?"))
    assert not bad, f"localhost exec tasks without ansible_become=false: {bad}"
