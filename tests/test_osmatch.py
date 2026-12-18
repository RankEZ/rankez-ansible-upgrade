"""Regression tests for the preflight OS-vs-bundle matching (T6).

A real `./rankez-upgrade check` run against three Oracle Linux 9.9 targets
with a rhel9 bundle produced false-positive OS failures: the old preflight
compared the raw /etc/os-release ID ("ol") against the bundle family
("rhel") with a literal !=. scripts/lib/osmatch.py now normalises ID +
ID_LIKE into a family and compares family + major. These tests pin the
cases from that run plus the CLI contract (exit codes) the preflight role
relies on when it invokes the helper via `command` on localhost.
"""

import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "lib"))

import osmatch  # noqa: E402  (scripts/lib/osmatch.py)

OSMATCH = REPO / "scripts" / "lib" / "osmatch.py"


# ------------------------------------------------------------ family rules
@pytest.mark.parametrize("dist_id,id_like,expected", [
    ("ol", "", "rhel"),                       # Oracle Linux -> rhel family
    ("ol", "rhel centos fedora", "rhel"),
    ("rhel", "", "rhel"),
    ("centos", "", "rhel"),
    ("rocky", "", "rhel"),
    ("almalinux", "", "rhel"),
    ("fedora", "", "rhel"),
    ("kylin", "rhel fedora", "rhel"),         # via ID_LIKE only
    ("ubuntu", "", "ubuntu"),
    ("debian", "", "debian"),
    ("sles", "", "sles"),                     # unrecognised passes through
])
def test_family_from_release(dist_id, id_like, expected):
    assert osmatch.family_from_release(dist_id, id_like) == expected


# ------------------------------------------------------------ major rules
@pytest.mark.parametrize("version_id,expected", [
    ("9.9", "9"),          # Oracle Linux 9.9 -> major 9
    ("9", "9"),
    ("22.04", "22"),       # Ubuntu 22.04 -> major 22
    ("24.04", "24"),
    ("10.1", "10"),
    ("unknown", None),
    ("", None),
])
def test_major_from_version(version_id, expected):
    assert osmatch.major_from_version(version_id) == expected


@pytest.mark.parametrize("target_os,expected", [
    ("rhel9", ("rhel", "9")),
    ("rhel10", ("rhel", "10")),
    ("ubuntu22", ("ubuntu", "22")),
    ("ubuntu24", ("ubuntu", "24")),
    ("ol9", ("rhel", "9")),       # bundle family normalised too
    ("rhel", ("rhel", None)),     # no major recorded
])
def test_parse_target_os(target_os, expected):
    assert osmatch.parse_target_os(target_os) == expected


# ------------------------------------------------- the T6 false-positive set
# (host id, id_like, version_id, bundle meta, expected match)
COMPARE_CASES = [
    # The real run: Oracle Linux 9.9 targets vs a rhel9 bundle must PASS.
    ("ol", "", "9.9", {"target_os": "rhel9"}, True),
    # Major mismatch must still FAIL.
    ("ol", "", "8.10", {"target_os": "rhel9"}, False),
    ("ubuntu", "", "22.04", {"target_os": "ubuntu22"}, True),
    ("ubuntu", "", "24.04", {"target_os": "ubuntu22"}, False),
    ("rocky", "", "9.4", {"target_os": "rhel9"}, True),
    # bundle.json os_family + target_os together (the normal case).
    ("ol", "", "9.9", {"target_os": "rhel9", "os_family": "rhel"}, True),
    # ID_LIKE maps an exotic id into the rhel family.
    ("kylin", "rhel fedora", "9.9", {"target_os": "rhel9"}, True),
    # Different families never match.
    ("debian", "", "12", {"target_os": "ubuntu22"}, False),
    # Unrecognised host id never matches a known bundle family.
    ("unknown", "", "unknown", {"target_os": "rhel9"}, False),
    # Bundle without a major: family-only match, still a match.
    ("ol", "", "9.9", {"target_os": "rhel"}, True),
]


@pytest.mark.parametrize("dist_id,id_like,version_id,bundle,expected",
                         COMPARE_CASES)
def test_compare(dist_id, id_like, version_id, bundle, expected):
    ok, line = osmatch.compare(dist_id, version_id, id_like=id_like, **bundle)
    assert ok is expected, line
    # The message must show BOTH sides (target and bundle).
    assert dist_id in line and "bundle" in line


def test_compare_no_bundle_target_raises():
    with pytest.raises(ValueError):
        osmatch.compare("ol", "9.9")


def test_os_family_field_beats_target_os_family():
    # Contradictory bundle metadata: the os_family field wins for the
    # family (an ubuntu host must NOT match a bundle that declares
    # os_family rhel, even though its target_os says ubuntu22).
    ok, line = osmatch.compare("ubuntu", "22.04",
                               target_os="ubuntu22", os_family="rhel")
    assert ok is False
    assert "family ubuntu != rhel" in line


# ------------------------------------------------------------------ CLI
def _cli(*args):
    return subprocess.run(
        [sys.executable, str(OSMATCH), *args],
        capture_output=True, text=True, timeout=30)


def test_cli_match_exit0():
    r = _cli("--id", "ol", "--version-id", "9.9", "--target-os", "rhel9")
    assert r.returncode == 0
    assert r.stdout.startswith("MATCH:")
    assert "ol" in r.stdout and "rhel9" in r.stdout


def test_cli_mismatch_exit1():
    r = _cli("--id", "ol", "--version-id", "8.10", "--target-os", "rhel9")
    assert r.returncode == 1
    assert r.stdout.startswith("MISMATCH:")


def test_cli_usage_error_exit2():
    # No bundle target recorded at all -> nothing to compare against.
    r = _cli("--id", "ol", "--version-id", "9.9")
    assert r.returncode == 2
    assert "ERROR" in r.stderr