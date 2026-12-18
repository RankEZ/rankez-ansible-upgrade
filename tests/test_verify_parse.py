"""Regression: docker ps output is parsed with a '|' separator.

The old '\\t' separator reached docker as a literal and came back as 't', so
every container name was mangled ('dr-managertpam/vault-base:5.9.0tUp 3 hours')
and verify reported 41 false failures after a real upgrade."""
import pathlib
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")
ROOT = pathlib.Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(shutil.which("ansible-playbook") is None, reason="ansible not installed")

FAKE_PS = [
    "vault|tpam/vault-base:5.10.0|Up 2 minutes (healthy)",
    "dr-manager|tpam/vault-base:5.10.0|Up 2 minutes",
    "store|tpam/vault-base:5.10.0|Exited (1) 1 minute ago",
]


def _task(role, name):
    tasks = yaml.safe_load((ROOT / f"roles/{role}/tasks/main.yml").read_text())
    return next(t for t in tasks if t.get("name") == name)


def test_docker_ps_commands_use_pipe_separator():
    for role, name in (("verify", "Collect container state (all containers, running and not)"),
                       ("preflight", "Snapshot baseline container state")):
        cmd = _task(role, name)["command"]
        assert "|" in cmd and "\\t" not in cmd, cmd


def test_verify_has_no_tcp_probe():
    text = (ROOT / "roles/verify/tasks/main.yml").read_text()
    assert "/dev/tcp" not in text


def test_parse_and_expected_containers(tmp_path):
    parse = _task("verify", "Parse container states (name -> status)")
    expect = _task("verify", "Build expected running-container list")
    show = {"name": "show", "debug": {"msg": "{{ _verify_states | to_json }}|{{ _verify_expected_containers | to_json }}"}}
    play = [{
        "hosts": "localhost", "connection": "local", "gather_facts": False,
        "vars": {"_verify_ps": {"stdout_lines": FAKE_PS},
                 "_docker_baseline": ["cache|tpam/vault-base:5.9.0|Up 3 hours"]},
        "tasks": [parse, expect, show],
    }]
    pb = tmp_path / "pb.yml"
    pb.write_text(yaml.safe_dump(play))
    r = subprocess.run(["ansible-playbook", str(pb), "-i", "localhost,"],
                       capture_output=True, text=True, cwd=tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    out = r.stdout
    assert "vault" in out and "Up 2 minutes (healthy)" in out
    assert "cache" in out and "dr-manager" in out
    assert "5.10.0|" not in out  # no unsplit 'name|image|status' lines left
