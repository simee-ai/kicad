"""Downloads shared by the packagers: authenticated requests, retries, and a cache of files keyed by
their checksum, so sources a build already fetched are reused by the next one."""

import hashlib
import os
import ssl
import tarfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import BinaryIO, Callable, Iterable

import certifi

Fetch = Callable[[str], bytes]
# certifi's roots, the same on every OS: macOS's /etc/ssl/cert.pem lacks some its Keychain has (GlobalSign
# Root R46, which signs gitlab.arm.com, where Arm's toolchain downloads are from 15.3).
SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())


def request(url: str) -> urllib.request.Request:
    """A GET for url with the credentials its host takes: GITHUB_TOKEN for GitHub's API (60 requests
    an hour without one), the anonymous token for Homebrew's bottles on ghcr.io. It names curl as its client:
    with a token, GitHub's API answers every other one in minified JSON, which doesn't have the SHA512 a vcpkg
    port gives for such an answer (pcre2's)."""
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "curl/8"})
    if url.startswith("https://api.github.com/") and (token := os.environ.get("GITHUB_TOKEN")):
        req.add_header("Authorization", f"Bearer {token}")
    elif url.startswith("https://ghcr.io/"):
        req.add_header("Authorization", "Bearer QQ==")
    return req


def fetch_url(url: str, tries: int = 4) -> bytes:
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(request(url), timeout=600, context=SSL_CONTEXT) as resp:
                return resp.read()
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt == tries - 1 or getattr(e, "code", 500) in (403, 404):
                e.add_note(f"downloading {url}")
                raise
            time.sleep(10 * (attempt + 1))  # snapshot.debian.org throttles bursts
    raise AssertionError("unreachable")


def write_atomically(dest: Path, write: Callable[[BinaryIO], None]) -> None:
    """write(f) into dest.part, then rename it to dest, so an interrupted download leaves no dest."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    with part.open("wb") as f:
        write(f)
    part.replace(dest)


def _first_of(urls: Iterable[str], fetch: Fetch) -> tuple[str, bytes]:
    """The first of these copies of a file that can be downloaded, and its url."""
    *others, last = urls
    for url in others:
        try:
            return url, fetch(url)
        except OSError as e:  # URLError and TimeoutError are
            print(f"  {url}: {e}; trying the next mirror", flush=True)
    return last, fetch(last)


def cached_file(name: str, url: str, digest: str, cache: Path, fetch: Fetch, algorithm: str = "sha256",
                mirrors: Iterable[str] = ()) -> Path:
    """cache/<digest[:2]>/<digest>/<name>, downloaded from url (or, when that fails, a mirror) unless it's
    there already, and refused if its checksum isn't digest. Touched on reuse, so cache.prune keeps what builds
    still use."""
    dest = cache / digest[:2] / digest / name
    if not dest.exists():
        url, data = _first_of((url, *mirrors), fetch)
        if hashlib.new(algorithm, data).hexdigest() != digest:
            raise RuntimeError(f"{name}: download from {url} doesn't match its {algorithm} {digest}")
        write_atomically(dest, lambda f: f.write(data))
    else:
        dest.touch()
    return dest


def add_dir(tar: tarfile.TarFile, name: str) -> None:
    info = tarfile.TarInfo(name)
    info.type, info.mode = tarfile.DIRTYPE, 0o755
    tar.addfile(info)
