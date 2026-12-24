"""Libraries built for a newer macOS than simee's minimum, replaced in the unpacked official app (simee-kicad#68)."""

import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

import tiny_macho
from kicad_bundle import homebrew, macho, retarget
from kicad_bundle.homebrew import Bottle

UNTIL = "2026-11-06T06:10:48Z"
ARCHES = ("arm64", "x86_64")
SEQUOIA, SONOMA, KICAD = (15, 0), (14, 0), (11, 6)


def _uuid(*what) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, repr(what)))


def _image(name: str, version: str, arch: str, minos: tuple[int, int], deps: tuple[str, ...] = ()) -> bytes:
    return tiny_macho.thin(arch, _uuid(name, version, arch), minos, (f"@rpath/{name}", version),
                           tuple(f"@rpath/{d}" for d in deps))


def _put(path: Path, name: str, version: str, minos: dict[str, tuple[int, int]], deps: tuple[str, ...] = ()) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(tiny_macho.fat(*((a, _image(name, version, a, minos[a], deps)) for a in ARCHES)))


@pytest.fixture
def app(tmp_path) -> Path:
    """10.0.8 in small: libgit2 1.9.7_2 links openssl@4, both for macOS 15; glib is for 15 on arm64 only."""
    contents = tmp_path / "KiCad.app/Contents"
    lib = contents / "Frameworks"
    new = dict.fromkeys(ARCHES, SEQUOIA)
    _put(contents / "MacOS/kicad-cli", "kicad-cli", "0.0.0", dict.fromkeys(ARCHES, KICAD),
         ("libgit2.1.9.dylib", "libglib-2.0.0.dylib"))
    _put(lib / "libgit2.1.9.7.dylib", "libgit2.1.9.dylib", "1.9.7", new, ("libssl.4.dylib",))
    (lib / "libgit2.1.9.dylib").symlink_to("libgit2.1.9.7.dylib")
    _put(lib / "libssl.4.dylib", "libssl.4.dylib", "4.0.3", new)
    _put(lib / "libglib-2.0.0.dylib", "libglib-2.0.0.dylib", "2.88.0", {"arm64": SEQUOIA, "x86_64": SONOMA})
    return contents


@pytest.fixture
def brew(tmp_path, monkeypatch):
    """Homebrew: which macOS 14 bottle has which library, and what was asked of it."""
    libs = {("libgit2", "libgit2.1.9.dylib"): ("1.9.7_1", ("libssl.3.dylib",)),
            ("openssl@3", "libssl.3.dylib"): ("3.6.4_1", ()),
            ("openssl@3", "libcrypto.3.dylib"): ("3.6.4_1", ()), ("glib", "libglib-2.0.0.dylib"): ("2.88.0", ())}
    asked = []

    def match(name, arch, found, until, cache, fetch):
        assert {s.minos for s in found.values()} == {SEQUOIA}  # the real one refuses a mix: no bottle holds it
        return Bottle(name, "official", "sequoia", "0" * 64, f"{name}-{arch}-commit", tmp_path)

    def newest_for(name, arch, macos, names, until, cache, fetch, since=None):
        asked.append((name, arch, macos, frozenset(names), since))
        if any((name, n) not in libs for n in names):
            raise RuntimeError(f"{name}: no bottle")
        return Bottle(name, libs[name, min(names)][0], arch, "0" * 64, "c", tmp_path)

    def library(bottle, name, cache, fetch):
        return _image(name, bottle.version.split("_")[0], bottle.tag, SONOMA, libs[bottle.formula, name][1])

    monkeypatch.setattr(homebrew, "match", match)
    monkeypatch.setattr(homebrew, "newest_for", newest_for)
    monkeypatch.setattr(homebrew, "library", library)
    monkeypatch.setattr(retarget, "relinked", lambda image, name: image)  # install_name_tool: macOS only
    return asked


def _run(contents: Path, build=None) -> frozenset[str]:
    return retarget.retarget(contents, [contents / "MacOS/kicad-cli"], ARCHES, SONOMA, UNTIL, contents.parent / "cache",
                             None, build or {})


def _minos(path: Path) -> dict[str, tuple[int, int]]:
    return {a: s.minos for a, s in macho.slices(path.read_bytes()).items()}


def test_libraries_for_a_newer_macos_come_from_older_bottles(app, brew):
    intel_glib = macho.extract((app / "Frameworks/libglib-2.0.0.dylib").read_bytes(), "x86_64")
    assert _run(app) == frozenset()
    for name in ("libgit2.1.9.7.dylib", "libglib-2.0.0.dylib"):
        assert _minos(app / "Frameworks" / name) == dict.fromkeys(ARCHES, SONOMA)
    assert (app / "Frameworks/libgit2.1.9.dylib").is_symlink()
    # only the images that need it, each no newer than the bottle it replaces
    assert macho.extract((app / "Frameworks/libglib-2.0.0.dylib").read_bytes(), "x86_64") == intel_glib
    assert [a for a in brew if a[0] == "glib"] == [
        ("glib", "arm64", SONOMA, frozenset({"libglib-2.0.0.dylib"}), "glib-arm64-commit")]


def test_what_an_older_library_links_instead_is_added(app, brew):
    _run(app)
    assert _minos(app / "Frameworks/libssl.3.dylib") == dict.fromkeys(ARCHES, SONOMA)
    # openssl@4 has no macOS 14 bottle here, and needs none: nothing links it any more
    assert "openssl@4" not in {name for name, *_ in brew}


def test_a_component_partly_in_the_app_and_partly_added_is_replaced(app, brew):
    # the official libcrypto.3 needs macOS 15 too; libssl.3 of the same formula is added for the older libgit2
    _put(app / "Frameworks/libcrypto.3.dylib", "libcrypto.3.dylib", "3.6.5", dict.fromkeys(ARCHES, SEQUOIA))
    _put(app / "MacOS/kicad-cli", "kicad-cli", "0.0.0", dict.fromkeys(ARCHES, KICAD),
         ("libcrypto.3.dylib", "libgit2.1.9.dylib"))
    _put(app / "Frameworks/libgit2.1.9.7.dylib", "libgit2.1.9.dylib", "1.9.7", dict.fromkeys(ARCHES, SEQUOIA),
         ("libssl.4.dylib", "libcrypto.3.dylib"))
    _run(app)
    for name in ("libcrypto.3.dylib", "libssl.3.dylib"):
        assert _minos(app / "Frameworks" / name) == dict.fromkeys(ARCHES, SONOMA)


def test_a_library_no_bottle_can_replace_fails(app, brew):
    _put(app / "Frameworks/libpng16.16.dylib", "libpng16.16.dylib", "1.6.58", dict.fromkeys(ARCHES, SEQUOIA))
    _put(app / "MacOS/kicad-cli", "kicad-cli", "0.0.0", dict.fromkeys(ARCHES, KICAD), ("libpng16.16.dylib",))
    with pytest.raises(RuntimeError, match="libpng: no bottle"):
        _run(app)


def test_a_library_kicads_builder_built_for_a_newer_macos_is_built_again(app, brew):
    ngspice = app / "PlugIns/sim/libngspice.0.dylib"
    name = "../PlugIns/sim/libngspice.0.dylib"
    _put(ngspice, name, "1.14.0", dict.fromkeys(ARCHES, SEQUOIA))
    _put(app / "MacOS/kicad-cli", "kicad-cli", "0.0.0", dict.fromkeys(ARCHES, KICAD), (name,))
    build = {"ngspice": lambda arch: _image(name, "1.14.0", arch, SONOMA)}
    assert _run(app, build) == frozenset({"ngspice"})
    assert _minos(ngspice) == dict.fromkeys(ARCHES, SONOMA)


def test_a_file_that_is_no_known_library_fails(app, brew):
    _put(app / "MacOS/kicad-cli", "kicad-cli", "0.0.0", dict.fromkeys(ARCHES, SEQUOIA))
    with pytest.raises(RuntimeError, match=r"kicad-cli.*15\.0"):
        _run(app)


def test_a_library_missing_from_the_official_app_fails(app, brew):
    (app / "Frameworks/libssl.4.dylib").unlink()
    with pytest.raises(RuntimeError, match="unresolved.*libssl.4.dylib"):
        _run(app)


def test_an_app_that_runs_on_the_minimum_is_left_alone(app, brew):
    _put(app / "MacOS/kicad-cli", "kicad-cli", "0.0.0", dict.fromkeys(ARCHES, KICAD))
    before = {p: p.read_bytes() for p in app.rglob("*") if p.is_file()}
    assert _run(app) == frozenset() and brew == []
    assert {p: p.read_bytes() for p in app.rglob("*") if p.is_file()} == before


@pytest.mark.skipif(not shutil.which("install_name_tool"), reason="install_name_tool is macOS's")
def test_relinked_finds_every_library_in_the_app(tmp_path):
    def dylib(name, *links):
        (tmp_path / "x.c").write_text(f"int {name}(void) {{ return 1; }}\n")
        out = tmp_path / f"lib{name}.1.dylib"
        subprocess.run(["clang", "-dynamiclib", "-arch", "arm64", "-mmacosx-version-min=14.0", "-o", out, tmp_path / "x.c",
                        "-Wl,-headerpad_max_install_names", "-Wl,-rpath,@@HOMEBREW_PREFIX@@/lib",
                        "-install_name", f"@@HOMEBREW_PREFIX@@/opt/{name}/lib/{out.name}",
                        *(f"-Wl,-needed_library,{link}" for link in links)], check=True)
        return out

    image = retarget.relinked(dylib("top", dylib("base")).read_bytes(), "@rpath/libtop.1.dylib")
    (tmp_path / "relinked").write_bytes(image)
    assert macho.slices(image)["arm64"].name == "@rpath/libtop.1.dylib"
    assert [n for n in macho.loads(image) if not n.startswith("/usr/lib/")] == ["@rpath/libbase.1.dylib"]
    assert macho.rpaths(tmp_path / "relinked") == []
