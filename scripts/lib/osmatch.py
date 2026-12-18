#!/usr/bin/env python3
"""osmatch.py - match a target OS against the bundle target OS.

The old preflight compared the raw /etc/os-release ID (e.g. "ol") against
the bundle family (e.g. "rhel") with a plain !=, so every Oracle Linux
target failed preflight against a rhel9 bundle. This helper normalises
ID + ID_LIKE into a distro FAMILY and compares family + major against
the bundle metadata (bundle.json target_os / os_family).

Family rules
  rhel-like : ID in {rhel, ol, centos, rocky, almalinux, fedora}, or
              ID_LIKE mentions any of them (tokens split on space/comma)
  ubuntu    : ID == ubuntu, or ID_LIKE mentions ubuntu
  debian    : ID == debian, or ID_LIKE mentions debian
  otherwise : the ID itself (unrecognised - only matches an identical ID)

Major rules
  host   : first dot-separated part of VERSION_ID, numeric only
           ("9.9" -> 9, "22.04" -> 22, "unknown" -> not comparable)
  bundle : parsed from target_os ("rhel9" -> rhel/9, "ubuntu22" ->
           ubuntu/22); an explicit os_family overrides the FAMILY only

A match requires equal families; when both sides have a numeric major the
majors must be equal too. When only one side has a major, the major
comparison is skipped and noted in the output.

CLI (the preflight role calls this via `command` on localhost):
  osmatch.py --id ol --version-id 9.9 --target-os rhel9 [--os-family F]
             [--id-like "rhel centos"] [--bundle-major 9]

Exit codes: 0 = match, 1 = mismatch, 2 = usage/parse error.
stdout: one line starting with MATCH:/MISMATCH: showing BOTH sides.
"""

import argparse
import re
import sys

RHEL_LIKE_IDS = {"rhel", "ol", "centos", "rocky", "almalinux", "fedora"}


def family_from_release(dist_id, id_like=""):
    """Map /etc/os-release ID (+ ID_LIKE) to a normalised family."""
    dist_id = (dist_id or "").strip().lower()
    if dist_id in RHEL_LIKE_IDS:
        return "rhel"
    if dist_id == "ubuntu":
        return "ubuntu"
    if dist_id == "debian":
        return "debian"
    # Unrecognised ID: fall back to ID_LIKE tokens (space/comma separated).
    tokens = {t.strip().lower() for t in re.split(r"[\s,]+", id_like or "")}
    tokens.discard("")
    if tokens & RHEL_LIKE_IDS:
        return "rhel"
    if "ubuntu" in tokens:
        return "ubuntu"
    if "debian" in tokens:
        return "debian"
    return dist_id or "unknown"


def major_from_version(version_id):
    """First numeric dot-separated part of VERSION_ID, else None."""
    part = (version_id or "").strip().split(".")[0].strip()
    return part if part.isdigit() else None


def parse_target_os(target_os):
    """Parse a bundle target_os string into (family, major-or-None).

    "rhel9" -> ("rhel", "9"); "ubuntu22" -> ("ubuntu", "22");
    "ol9"   -> ("rhel", "9")  (family normalised); "rhel" -> ("rhel", None).
    """
    m = re.match(r"^([A-Za-z]+)([0-9]+)?$", (target_os or "").strip())
    if not m:
        return None, None
    family = family_from_release(m.group(1))
    return family, m.group(2)


def compare(dist_id, version_id, id_like="", target_os=None,
            os_family=None, bundle_major=None):
    """Compare a target OS against the bundle target.

    Returns (ok: bool, line: str). `line` always shows BOTH sides so the
    preflight summary is self-explanatory. Raises ValueError when the
    bundle records no target OS at all (nothing to compare against).
    """
    b_family = None
    b_major = None
    if (os_family or "").strip():
        b_family = family_from_release(os_family.strip())
    if (target_os or "").strip():
        p_family, p_major = parse_target_os(target_os.strip())
        if p_family is None:
            raise ValueError(
                "unparseable bundle target_os %r" % (target_os,))
        if b_family is None:
            b_family = p_family
        if b_major is None:
            b_major = p_major
    if (bundle_major or "").strip():
        b_major = str(bundle_major).strip()
    if b_family is None:
        raise ValueError("bundle records no target_os / os_family")

    dist_id = (dist_id or "").strip()
    version_id = (version_id or "").strip()
    h_family = family_from_release(dist_id, id_like)
    h_major = major_from_version(version_id)

    host = "target %s %s (family %s, major %s)" % (
        dist_id or "unknown", version_id or "?",
        h_family, h_major or "-")
    bundle = "bundle %s (family %s, major %s)" % (
        (target_os or os_family or "?").strip(), b_family, b_major or "-")

    if h_family != b_family:
        return False, ("MISMATCH: %s does NOT match %s: family %s != %s"
                       % (host, bundle, h_family, b_family))
    if h_major is not None and b_major is not None and h_major != b_major:
        return False, ("MISMATCH: %s does NOT match %s: major %s != %s"
                       % (host, bundle, h_major, b_major))
    if h_major is None or b_major is None:
        return True, ("MATCH: %s matches %s - family-only match "
                      "(major not comparable)" % (host, bundle))
    return True, "MATCH: %s matches %s" % (host, bundle)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--id", required=True, help="/etc/os-release ID")
    ap.add_argument("--version-id", default="", help="VERSION_ID")
    ap.add_argument("--id-like", default="", help="ID_LIKE (raw)")
    ap.add_argument("--target-os", default="", help="bundle target_os")
    ap.add_argument("--os-family", default="", help="bundle os_family "
                    "(overrides the family parsed from target_os)")
    ap.add_argument("--bundle-major", default="",
                    help="explicit bundle major (overrides target_os parse)")
    args = ap.parse_args(argv)

    try:
        ok, line = compare(
            args.id, args.version_id, id_like=args.id_like,
            target_os=args.target_os or None,
            os_family=args.os_family or None,
            bundle_major=args.bundle_major or None)
    except ValueError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return 2
    print(line)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())