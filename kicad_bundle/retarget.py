"""Libraries of the official KiCad app that need a newer macOS than simee runs on, replaced in the unpacked
app before it is trimmed. Homebrew builds a bottle for the macOS it runs on, so what KiCad's DMG needs follows
KiCad's build machine: 10.0.8's libraries need macOS 15, though KiCad's own files target 11.6 (simee-kicad#68).
Each such library comes instead from the newest bottle of its formula, no newer than KiCad's, that runs on the
minimum and has the same install names; what kicad-mac-builder builds itself is built again for it. All later
steps (provenance by UUID, the prefix simee's build links against, the notices) then see only the new ones."""

import subprocess
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Callable, Iterable

from kicad_bundle import homebrew, macho
from kicad_bundle.cache import HOMEBREW_BOTTLES
from kicad_bundle.closure import closure
from kicad_bundle.fetch import Fetch
from kicad_bundle.macos_third_party import BUILT

# simee's minimum macOS: simee-core's studio/src-tauri/tauri.conf.json (bundle.macOS.minimumSystemVersion), whose
# installer.py refuses a release with a file that needs a newer one
MIN_MACOS = (14, 0)


def _leaf(name: str) -> str:
    return name.rsplit("/", 1)[-1]


def _component(file: Path) -> str | None:
    return homebrew.formula(file.name) or next((n for p, n in BUILT.items() if p.fullmatch(file.name)), None)


def relinked(image: bytes, name: str) -> bytes:
    """A bottle's library as KiCad's app ships it: called name, loading every library but macOS's from
    @rpath, with no path of the Homebrew it was built in."""
    with tempfile.TemporaryDirectory() as tmp:
        lib = Path(tmp) / "lib.dylib"
        lib.write_bytes(image)
        args = ["-id", name]
        for dep in macho.loads(image):
            if not dep.startswith(macho.SYSTEM_PREFIXES):
                args += ["-change", dep, f"@rpath/{_leaf(dep)}"]
        for rpath in macho.rpaths(lib):
            if "@@HOMEBREW" in rpath:
                args += ["-delete_rpath", rpath]
        subprocess.run(["install_name_tool", *args, str(lib)], check=True, capture_output=True)
        return lib.read_bytes()


def _write(path: Path, images: dict[str, bytes]) -> None:
    if path.exists():
        path.chmod(0o755)
    path.write_bytes(macho.join(images))


def _first(newer: dict[str, dict[str, list[Path]]], resolve) -> str:
    """The component none of the others links: an older build of a library may link others than the
    official one, which then needs no replacement."""
    files = {name: {f for fs in archs.values() for f in fs} for name, archs in newer.items()}
    linked = {name: {t.resolve() for f in fs for dep in macho.loads(f.read_bytes()) if (t := resolve(dep, f))}
              for name, fs in files.items()}
    return next(n for n in sorted(files) if not any(files[n] & linked[o] for o in files if o != n))


def retarget(contents: Path, roots: Iterable[Path], archs: tuple[str, ...], macos: tuple[int, int], until: str,
             cache: Path, fetch: Fetch, build: dict[str, Callable[[str], bytes]]) -> frozenset[str]:
    """Replace what roots need in a (universal) KiCad.app/Contents that doesn't run on macos. build: what
    makes one architecture's library of a component kicad-mac-builder builds. Returns those it built."""
    contents, bottles = contents.resolve(), cache / HOMEBREW_BOTTLES
    roots, resolve = [contents / r.resolve().relative_to(contents) for r in roots], macho.make_resolver(contents)
    built: set[str] = set()
    changed = False
    while True:
        missing: list[tuple[str, str]] = []
        files = {f.resolve() for f in closure(roots, lambda f: macho.loads(f.read_bytes()), resolve, missing=missing)}
        if missing:
            wanted = defaultdict(set)
            for _, dep in missing:
                wanted[homebrew.formula(_leaf(dep))].add(_leaf(dep))
            if not changed or None in wanted:
                raise RuntimeError(f"unresolved libraries: {missing}")
            for name, libs in wanted.items():
                found = {a: homebrew.newest_for(name, a, macos, libs, until, bottles, fetch) for a in archs}
                for lib in sorted(libs):
                    _write(contents / "Frameworks" / lib,
                           {a: relinked(homebrew.library(b, lib, bottles, fetch), f"@rpath/{lib}")
                            for a, b in found.items()})
                print(f"  added {', '.join(sorted(libs))} from {name} {', '.join(b.version for b in found.values())}")
            continue

        newer: dict[str, dict[str, list[Path]]] = defaultdict(lambda: defaultdict(list))
        slices = {f: macho.slices(f.read_bytes()) for f in sorted(files)}
        for f, by_arch in slices.items():
            for arch, s in by_arch.items():
                if s.minos > macos:
                    if not (name := _component(f)):
                        raise RuntimeError(f"{f.relative_to(contents)} ({arch}) needs macOS {s.minos[0]}.{s.minos[1]}, "
                                           f"and simee runs on {macos[0]}.{macos[1]}: neither Homebrew nor "
                                           f"kicad-mac-builder is known to build it")
                    newer[name][arch].append(f)
        if not newer:
            return frozenset(built)
        name, changed = _first(newer, resolve), True
        images = {f: {a: macho.extract(f.read_bytes(), a) for a in slices[f]} for f in files if _component(f) == name}
        for arch in newer[name]:
            libs = {f: slices[f][arch] for f in images}
            if name in build:
                built.add(name)
                for f, s in libs.items():
                    images[f][arch] = relinked(build[name](arch), s.name)
                continue
            # without those added above, which no bottle KiCad took holds
            official = homebrew.match(name, arch, {f.name: libs[f] for f in newer[name][arch]}, until, bottles, fetch)
            older = homebrew.newest_for(name, arch, macos, {_leaf(s.name) for s in libs.values()}, until, bottles,
                                        fetch, since=official.commit)
            print(f"  {name} {official.version} ({arch}) needs a newer macOS than {macos[0]}.{macos[1]}: "
                  f"{older.version}'s {older.tag} bottle instead", flush=True)
            for f, s in libs.items():
                images[f][arch] = relinked(homebrew.library(older, _leaf(s.name), bottles, fetch), s.name)
        for f, by_arch in images.items():
            _write(f, by_arch)
