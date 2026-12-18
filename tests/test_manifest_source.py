"""Tests for manifest source resolution (T5): auto-refresh, cache, fallbacks.

No real network: the `requests` module inside scripts/lib/manifest.py is
replaced by a recording stub. Everything runs against a tmp workspace
(RANKEZ_UPGRADE_HOME) and a tmp 'committed' manifest, so the real repo copy
is never consulted.

Proves:
  (i)   remote newer wins (and populates the cache);
  (ii)  remote with invalid JSON / wrong schema_version is ignored;
  (iii) network error falls back to cache, then to the repo-committed file;
  (iv)  RANKEZ_MANIFEST_OFFLINE=1 skips the network entirely;
  (v)   stale manifests and unknown requested versions print WARNINGs;
  (vi)  `manifest.py status` prints source / generated_at / latest / count / age.
"""

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "lib"))

import manifest  # noqa: E402

REPO_MANIFEST = "repo-manifest.json"  # tmp name of the 'committed' manifest


def _mk_manifest(gen_at, version="5.12.0", schema=1):
    """Minimal valid manifest dict."""
    return {
        "schema_version": schema,
        "generated_at": gen_at,
        "releases": {
            version: {
                "major": version.split(".")[0],
                "components": {"vault": version},
                "upgrade_from": [],
            }
        },
    }


class _FakeResponse:
    def __init__(self, payload=None, decode_error=False):
        self._payload = payload
        self._decode_error = decode_error

    def raise_for_status(self):
        pass

    def json(self):
        if self._decode_error:
            raise ValueError("invalid JSON")
        return self._payload


class FakeRequests:
    """Stand-in for the requests module; records every .get() call."""

    def __init__(self, payload=None, error=None, decode_error=False):
        self.calls = []
        self.payload = payload
        self.error = error
        self.decode_error = decode_error

    def get(self, url, timeout=None):
        self.calls.append((url, timeout))
        if self.error is not None:
            raise self.error
        return _FakeResponse(self.payload, self.decode_error)


class BoomRequests(FakeRequests):
    """Fails the test if the network is touched at all."""

    def get(self, url, timeout=None):
        raise AssertionError("network must not be touched in this test")


@pytest.fixture(autouse=True)
def _sandbox(monkeypatch, tmp_path):
    """Clean env + tmp workspace + tmp 'committed' manifest."""
    for k in ("RANKEZ_MANIFEST_PATH", "RANKEZ_MANIFEST_URL",
              "RANKEZ_MANIFEST_OFFLINE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("RANKEZ_UPGRADE_HOME", str(tmp_path / "ws"))
    repo = tmp_path / REPO_MANIFEST
    repo.write_text(json.dumps(_mk_manifest("2026-12-01T00:00:00Z", "5.10.0")))
    monkeypatch.setattr(manifest, "default_manifest_path", lambda: repo)
    return tmp_path


# --------------------------------------------------------------------- (i) remote
class TestAutoRefresh:
    def test_remote_newer_wins_and_populates_cache(self, monkeypatch, capsys):
        remote = _mk_manifest("2026-12-18T00:00:00Z", "5.12.0")
        fake = FakeRequests(payload=remote)
        monkeypatch.setattr(manifest, "requests", fake)

        m = manifest.load()
        assert manifest.latest(m) == "5.12.0"

        err = capsys.readouterr().err
        assert "source=remote" in err, err
        assert manifest.CANONICAL_MANIFEST_URL in err

        cache = manifest.cache_path()
        assert cache.is_file()
        assert json.loads(cache.read_text())["generated_at"] == "2026-12-18T00:00:00Z"

        # Fetched from the canonical URL with the short timeout.
        assert fake.calls == [(manifest.CANONICAL_MANIFEST_URL, manifest.FETCH_TIMEOUT)]

    def test_remote_older_than_cache_keeps_cache(self, monkeypatch):
        cache = manifest.cache_path()
        cache.parent.mkdir(parents=True, exist_ok=True)
        newer = _mk_manifest("2026-12-17T00:00:00Z", "5.11.0")
        cache.write_text(json.dumps(newer))
        fake = FakeRequests(payload=_mk_manifest("2026-12-10T00:00:00Z", "5.9.0"))
        monkeypatch.setattr(manifest, "requests", fake)

        m = manifest.load()
        assert manifest.latest(m) == "5.11.0"          # cache wins
        assert json.loads(cache.read_text()) == newer  # cache NOT replaced

    def test_committed_file_stays_silent(self, monkeypatch, capsys):
        # Network error -> repo-committed file is used -> no source notice.
        monkeypatch.setattr(manifest, "requests",
                            FakeRequests(error=OSError("no network")))
        manifest.load()
        assert "manifest:" not in capsys.readouterr().err


# ------------------------------------------------------------------ (ii) bad remote
class TestInvalidRemoteIgnored:
    def test_wrong_schema_version_ignored(self, monkeypatch, capsys):
        bad = _mk_manifest("2026-12-18T00:00:00Z", schema=99)
        monkeypatch.setattr(manifest, "requests", FakeRequests(payload=bad))

        m = manifest.load()
        assert manifest.latest(m) == "5.10.0"  # fell through to committed file
        assert not manifest.cache_path().exists()
        assert "source=remote" not in capsys.readouterr().err

    def test_invalid_json_ignored(self, monkeypatch):
        monkeypatch.setattr(manifest, "requests",
                            FakeRequests(decode_error=True))
        assert manifest.latest(manifest.load()) == "5.10.0"
        assert not manifest.cache_path().exists()


# ------------------------------------------------------------------- (iii) fallback
class TestNetworkErrorFallback:
    def test_falls_back_to_cache(self, monkeypatch, capsys):
        cache = manifest.cache_path()
        cache.parent.mkdir(parents=True)
        cached = _mk_manifest("2026-12-15T00:00:00Z", "5.11.0")
        cache.write_text(json.dumps(cached))
        monkeypatch.setattr(manifest, "requests",
                            FakeRequests(error=OSError("no network")))

        m = manifest.load()
        assert manifest.latest(m) == "5.11.0"
        assert "source=cache" in capsys.readouterr().err

    def test_falls_back_to_repo_file(self, monkeypatch):
        monkeypatch.setattr(manifest, "requests",
                            FakeRequests(error=OSError("no network")))
        assert manifest.latest(manifest.load()) == "5.10.0"

    def test_http_error_falls_back(self, monkeypatch):
        class _Resp404:
            def raise_for_status(self):
                raise RuntimeError("404 Client Error")

            def json(self):
                return {}

        class Http404(FakeRequests):
            def get(self, url, timeout=None):
                self.calls.append((url, timeout))
                return _Resp404()

        monkeypatch.setattr(manifest, "requests", Http404())
        assert manifest.latest(manifest.load()) == "5.10.0"


# --------------------------------------------------------------------- (iv) offline
class TestOfflineFlag:
    def test_offline_skips_network(self, monkeypatch):
        monkeypatch.setenv("RANKEZ_MANIFEST_OFFLINE", "1")
        monkeypatch.setattr(manifest, "requests", BoomRequests())
        assert manifest.latest(manifest.load()) == "5.10.0"
        assert not manifest.cache_path().exists()

    def test_offline_zero_is_online(self, monkeypatch):
        monkeypatch.setenv("RANKEZ_MANIFEST_OFFLINE", "0")
        fake = FakeRequests(payload=_mk_manifest("2026-12-18T00:00:00Z"))
        monkeypatch.setattr(manifest, "requests", fake)
        assert manifest.latest(manifest.load()) == "5.12.0"
        assert fake.calls  # network was used


# ------------------------------------------------------------- env overrides (a)/(b)
class TestEnvOverrides:
    def test_env_path_wins_over_network(self, monkeypatch, tmp_path):
        p = tmp_path / "explicit.json"
        p.write_text(json.dumps(_mk_manifest("2026-12-01T00:00:00Z", "4.12.0")))
        monkeypatch.setenv("RANKEZ_MANIFEST_PATH", str(p))
        monkeypatch.setattr(manifest, "requests", BoomRequests())
        assert manifest.latest(manifest.load()) == "4.12.0"

    def test_env_url_is_fetched(self, monkeypatch):
        monkeypatch.setenv("RANKEZ_MANIFEST_URL", "https://example.com/m.json")
        fake = FakeRequests(payload=_mk_manifest("2026-12-18T00:00:00Z"))
        monkeypatch.setattr(manifest, "requests", fake)
        assert manifest.latest(manifest.load()) == "5.12.0"
        assert fake.calls == [("https://example.com/m.json", 15)]


# ---------------------------------------------------------------------- (v) warnings
class TestWarnings:
    def test_stale_warning_with_fix_hint(self, monkeypatch, capsys, tmp_path):
        monkeypatch.setenv("RANKEZ_MANIFEST_OFFLINE", "1")
        (tmp_path / REPO_MANIFEST).write_text(
            json.dumps(_mk_manifest("2026-01-01T00:00:00Z")))
        manifest.load()
        err = capsys.readouterr().err
        assert "WARNING" in err
        assert "days old" in err
        assert "tools/fetch_release_manifest.py" in err
        assert "onebox" in err

    def test_fresh_manifest_no_warning(self, monkeypatch, capsys):
        monkeypatch.setenv("RANKEZ_MANIFEST_OFFLINE", "1")
        manifest.load()
        assert "WARNING" not in capsys.readouterr().err

    def test_unknown_version_warning(self, monkeypatch, capsys):
        monkeypatch.setenv("RANKEZ_MANIFEST_OFFLINE", "1")
        manifest.load(version="9.9.9")
        err = capsys.readouterr().err
        assert "9.9.9" in err and "not found" in err
        assert "tools/fetch_release_manifest.py" in err

    def test_known_version_no_warning(self, monkeypatch, capsys):
        monkeypatch.setenv("RANKEZ_MANIFEST_OFFLINE", "1")
        manifest.load(version="5.10.0")
        assert "WARNING" not in capsys.readouterr().err


# --------------------------------------------------------------------- (vi) status CLI
class TestStatusCli:
    def test_status_prints_all_fields(self, monkeypatch, capsys):
        monkeypatch.setenv("RANKEZ_MANIFEST_OFFLINE", "1")
        rc = manifest._cli(["manifest.py", "status"])
        out = capsys.readouterr().out
        assert rc == 0
        assert "source" in out and "repo" in out
        assert "generated_at" in out
        assert "5.10.0" in out
        assert "releases" in out
        assert "age" in out

    def test_cli_unknown_version_warns(self, monkeypatch, capsys):
        monkeypatch.setenv("RANKEZ_MANIFEST_OFFLINE", "1")
        rc = manifest._cli(["manifest.py", "components", "9.9.9"])
        captured = capsys.readouterr()
        assert rc == 0
        assert captured.out.strip() == "{}"
        assert "9.9.9" in captured.err and "not found" in captured.err