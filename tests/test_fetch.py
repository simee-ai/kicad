"""Downloads shared by the packagers (kicad_bundle/fetch.py)."""

import hashlib
import ssl
import urllib.error

import certifi
import pytest

from kicad_bundle import fetch


class _Response:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return b"data"


def test_downloads_trust_certifis_roots_not_the_os_bundle(monkeypatch):
    """macOS's /etc/ssl/cert.pem lacks roots its Keychain has, such as GlobalSign Root R46, which signs
    gitlab.arm.com, where Arm's toolchain downloads are from 15.3: certifi's bundle is the same everywhere."""
    seen = {}

    def urlopen(req, timeout, context):
        seen["context"] = context
        return _Response()

    monkeypatch.setattr(fetch.urllib.request, "urlopen", urlopen)
    assert fetch.fetch_url("https://gitlab.arm.com/x") == b"data"
    context = seen["context"]
    assert isinstance(context, ssl.SSLContext) and context.verify_mode == ssl.CERT_REQUIRED
    assert context.cert_store_stats()["x509_ca"] >= len(open(certifi.where()).read().split("BEGIN CERTIFICATE")) - 1


def _urlopen(monkeypatch, broken: dict[str, Exception]) -> list[str]:
    """Every download works but those from a host in broken; returns the URLs asked for."""
    asked = []

    def urlopen(req, timeout, context):
        asked.append(req.full_url)
        if error := next((e for host, e in broken.items() if f"//{host}/" in req.full_url), None):
            raise error
        return _Response()

    monkeypatch.setattr(fetch.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(fetch.time, "sleep", lambda seconds: None)
    return asked


def test_a_file_whose_host_fails_comes_from_a_mirror(tmp_path, monkeypatch):
    """ftpmirror.gnu.org sends a caller to the same nearby mirror every time, so trying again can't help
    (simee-kicad#68: one with a broken certificate chain failed the macOS build)."""
    urls = [f"https://{host}/gettext-1.0.tar.gz" for host in ("ftpmirror.gnu.org", "gone.example", "ftp.gnu.org")]
    asked = _urlopen(monkeypatch, {
        "ftpmirror.gnu.org": urllib.error.URLError(ssl.SSLCertVerificationError("certificate verify failed")),
        "gone.example": urllib.error.HTTPError(urls[1], 404, "Not Found", {}, None)})
    digest = hashlib.sha256(b"data").hexdigest()
    file = fetch.cached_file("gettext-1.0.tar.gz", urls[0], digest, tmp_path, fetch.fetch_url, mirrors=urls[1:])
    assert file.read_bytes() == b"data"
    assert list(dict.fromkeys(asked)) == urls


def test_a_file_from_a_mirror_must_have_the_same_checksum(tmp_path, monkeypatch):
    _urlopen(monkeypatch, {"a.example": urllib.error.URLError("no route")})
    with pytest.raises(RuntimeError, match="https://b.example/x doesn't match"):
        fetch.cached_file("x", "https://a.example/x", "0" * 64, tmp_path, fetch.fetch_url, mirrors=["https://b.example/x"])


def test_a_download_that_fails_says_which(monkeypatch):
    asked = _urlopen(monkeypatch, {"example.org": urllib.error.URLError("no route")})
    with pytest.raises(urllib.error.URLError) as failed:
        fetch.fetch_url("https://example.org/a.tar.gz")
    assert "https://example.org/a.tar.gz" in "".join(failed.value.__notes__)
    assert asked == ["https://example.org/a.tar.gz"] * 4


def test_a_file_that_isnt_there_is_not_asked_for_again(monkeypatch):
    asked = _urlopen(monkeypatch, {"example.org": urllib.error.HTTPError("https://example.org/a", 404, "Not Found", {}, None)})
    with pytest.raises(urllib.error.HTTPError):
        fetch.fetch_url("https://example.org/a")
    assert asked == ["https://example.org/a"]


def test_requests_name_curl_as_their_client(monkeypatch):
    """With a token, GitHub's API answers curl in indented JSON and any other client in minified: only the former has
    the SHA512 vcpkg's pcre2 port gives for its download from the API."""
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    req = fetch.request("https://api.github.com/repos/a/b/contents/c")
    assert req.get_header("User-agent").startswith("curl/")
    assert req.get_header("Authorization") == "Bearer t"
