import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from kicad_bundle import linux_build
from kicad_bundle.elf import ARCHES
from tiny_elf import make_elf

DIGEST = "kicad/kicad@sha256:" + "ab" * 32


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_only_binary_archives_can_use_the_live_debian_mirror(scheme):
    text = (linux_build.runtime_dockerfile("debian:trixie", "20261018T140053Z", ["zlib1g"])
            if scheme == "http" else linux_build.dockerfile(DIGEST, "20261018T140053Z"))
    # Live package lists would change the dependency versions. Restrict that mirror to debs.
    assert "deb.debian.org" not in text[:text.index("apt-get update")]
    assert f"{scheme}://deb.debian.org/debian/\\tpriority:1 type:deb" in text
    assert f"{scheme}://deb.debian.org/debian-security/\\tpriority:1 type:deb" in text
    assert f"{scheme}://snapshot.debian.org/archive/debian/20261018T140053Z/\\tpriority:2" in text
    assert "mirror+file:/etc/apt/simee-debian.mirrors trixie main" in text
    assert "mirror+file:/etc/apt/simee-debian.mirrors trixie-updates main" in text
    assert "mirror+file:/etc/apt/simee-debian-security.mirrors trixie-security main" in text


def test_snapshot_stamp_is_utc_to_the_second():
    when = datetime(2026, 9, 22, 12, 55, 49, 700000, tzinfo=timezone.utc).timestamp()
    assert linux_build.snapshot_stamp(when) == "20260922T125549Z"


IMAGE_STATUS = """\
Package: liblzma5
Status: install ok installed
Source: xz-utils
Version: 5.8.1-1+deb13u1

Package: xz-utils
Status: install ok installed
Version: 5.8.1-1+deb13u1

Package: libgmp10
Status: install ok installed
Source: gmp (2:6.3.0+dfsg-3)
Version: 2:6.3.0+dfsg-3+b1

Package: zlib1g
Status: install ok installed
Source: zlib
Version: 1:1.3.dfsg+really1.3.1-1+b1
"""


def test_pins_hold_every_source_the_image_has_at_the_versions_it_ships():
    # 2026-10-19: Debian's archive of the image's day had xz-utils' security update (deb13u2) but the image
    # still shipped deb13u1: liblzma-dev went for deb13u2 against the held liblzma5, and nothing installed.
    # The -dev packages come from the same sources, so each source is pinned to the image's binaries' versions.
    assert linux_build.pins(IMAGE_STATUS) == (
        "Package: src:gmp\nPin: version 2:6.3.0+dfsg-3+b1\nPin-Priority: 1001\n\n"
        "Package: src:xz-utils\nPin: version 5.8.1-1+deb13u1\nPin-Priority: 1001\n\n"
        "Package: src:zlib\nPin: version 1:1.3.dfsg+really1.3.1-1+b1\nPin-Priority: 1001\n")


def test_dockerfile_pins_the_images_sources_before_apt_reads_the_archive():
    lines = linux_build.dockerfile(DIGEST, "20260922T125549Z").splitlines()
    copy = lines.index(f"COPY {linux_build.PINS} /etc/apt/preferences.d/{linux_build.PINS}")
    assert copy < next(i for i, l in enumerate(lines) if "apt-get update" in l)


def test_runtime_dockerfile_pins_the_official_images_sources_too():
    lines = linux_build.runtime_dockerfile("debian:trixie-20260918", "20260922T125549Z", ["zlib1g"]).splitlines()
    copy = lines.index(f"COPY {linux_build.PINS} /etc/apt/preferences.d/{linux_build.PINS}")
    assert copy < next(i for i, l in enumerate(lines) if "apt-get update" in l)


@pytest.mark.parametrize("text", [
    linux_build.dockerfile(DIGEST, "20260922T125549Z"),
    linux_build.runtime_dockerfile("debian:trixie-20260918", "20260922T125549Z", ["zlib1g"]),
], ids=["build", "runtime"])
def test_apt_restarts_after_snapshot_failures_instead_of_retrying_inside_apt(text):
    # apt can consume all runner memory while retrying downloads (#53). Disable its internal
    # retries: each failed apt-get exits and the outer loop restarts it after a wait (#51).
    # Missing indexes must still fail, rather than letting apt-get update only warn.
    lines = text.splitlines()
    conf = next(i for i, l in enumerate(lines) if "/etc/apt/apt.conf.d/" in l)
    assert conf < next(i for i, l in enumerate(lines) if "apt-get update" in l)
    assert "'Acquire::Retries \"0\";'" in lines[conf]
    assert "'APT::Update::Error-Mode \"any\";'" in lines[conf]
    apt = [l.strip() for l in lines if "apt-get " in l]
    assert [l.split(";")[1].split()[1:3] for l in apt] == [["apt-get", "update"], ["apt-get", "install"]]
    assert all(l.startswith("{ n=0; until apt-get ") and "sleep $((n*60)); done; }" in l for l in apt)


@pytest.mark.skipif(shutil.which("sh") is None, reason="the Dockerfile retry loop uses a POSIX shell")
@pytest.mark.parametrize("succeed_at, expected_status, expected_waits", [
    (3, 0, "wait 60\nwait 120\n"),
    (6, 1, "wait 60\nwait 120\nwait 180\nwait 240\n"),
])
def test_apt_is_restarted_with_backoff_and_gives_up_after_five_attempts(
        tmp_path, succeed_at, expected_status, expected_waits):
    # Exercise the generated shell loop. sleep is replaced only to avoid waiting ten minutes.
    counter = tmp_path / "attempts"
    waits = tmp_path / "waits"
    shell = f"""n_attempts=0
sleep() {{ echo "wait $1" >> '{waits}'; }}
apt_get() {{ n_attempts=$((n_attempts+1)); echo attempt >> '{counter}'; [ "$n_attempts" -eq {succeed_at} ]; }}
{linux_build._retried('apt_get')}
"""
    result = subprocess.run(["sh", "-c", shell], timeout=5, capture_output=True, text=True)
    assert result.returncode == expected_status, result.stderr
    assert counter.read_text().splitlines() == ["attempt"] * min(succeed_at, 5)
    assert waits.read_text() == expected_waits


def test_dockerfile_builds_on_the_official_image_with_its_packages_held():
    text = linux_build.dockerfile(DIGEST, "20260922T125549Z")
    lines = text.splitlines()
    assert lines[0] == f"FROM {DIGEST}"
    # Debian as it was when the image was made, security updates included...
    for archive in ("debian", "debian-security"):
        assert f"https://snapshot.debian.org/archive/{archive}/20260922T125549Z/" in text
    # ...and no installed package may change, so the -dev packages match the image's libraries exactly.
    hold = next(i for i, l in enumerate(lines) if "apt-mark hold" in l)
    install = next(i for i, l in enumerate(lines) if "apt-get install" in l)
    assert hold < install
    for dev in ("libwxgtk3.2-dev", "libprotobuf-dev", "libgit2-dev", "libocct-foundation-dev", "libngspice0-dev"):
        assert dev in text
    # KiCad 11's CMake stops without these: 11.0.0-rc1's "RHI shader tool glslangValidator not found".
    for dep in ("glslang-tools", "spirv-tools", "libsqlite3-dev", "libjpeg62-turbo-dev"):
        assert f" {dep}" in lines[install]
    # KiCad's own cmake options for the official image (kicad-docker Dockerfile.10.0-stable).
    for flag in ("-DKICAD_SCRIPTING_WXPYTHON=ON", "-DKICAD_USE_OCC=ON", "-DKICAD_SPICE=ON",
                 "-DKICAD_USE_CMAKE_FINDPROTOBUF=ON", "-DCMAKE_BUILD_TYPE=Release", "-DCMAKE_INSTALL_PREFIX=/usr"):
        assert flag in text
    assert ("ninja kicad-cli eeschema_kiface cvpcb_kiface pcbnew_kiface s3d_plugin_idf s3d_plugin_oce "
            "s3d_plugin_vrml") in text
    for name in ("_cvpcb.kiface", "_pcbnew.kiface", "libs3d_plugin_oce.so"):  # copied out with the rest
        assert f"-name {name}" in text
    assert "-name 'libki*.so*'" in text  # 11.0's libkicad_3d_import.so has no version in its name


# KiCad's own files a build makes besides its libraries, and where the bundle has them.
OWN = ("kicad-cli", "_eeschema.kiface", "_cvpcb.kiface", "_pcbnew.kiface", "libs3d_plugin_idf.so",
       "libs3d_plugin_oce.so", "libs3d_plugin_vrml.so")
OWN_PLACED = ["libexec/_cvpcb.kiface", "libexec/_eeschema.kiface", "libexec/_pcbnew.kiface", "libexec/kicad-cli",
              "libexec/plugins/3d/libs3d_plugin_idf.so", "libexec/plugins/3d/libs3d_plugin_oce.so",
              "libexec/plugins/3d/libs3d_plugin_vrml.so"]


def _bundle(root: Path, libs: list[str]) -> None:
    for rel in (*OWN_PLACED, *(f"lib/{l}" for l in libs), "lib/libwx.so.0"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("official")


def test_overlay_replaces_kicads_own_files_only(tmp_path):
    root, built = tmp_path / "bundle", tmp_path / "built"
    _bundle(root, ["libkicommon.so.10.0.6", "libkigal.so.10.0.6"])
    built.mkdir()
    for name in (*OWN, "libkicommon.so.10.0.6", "libkigal.so.10.0.6",
                 "libkiapi.so.10.0.6"):
        (built / name).write_text("simee")
    replaced = linux_build.overlay(root, built)
    assert sorted(replaced) == ["lib/libkicommon.so.10.0.6", "lib/libkigal.so.10.0.6", *OWN_PLACED]
    for rel in replaced:
        assert (root / rel).read_text() == "simee"
    assert (root / "lib/libwx.so.0").read_text() == "official"
    assert not (root / "lib/libkiapi.so.10.0.6").exists()  # not in the official closure, so not needed


def test_overlay_refuses_to_leave_an_official_kicad_file(tmp_path):
    root, built = tmp_path / "bundle", tmp_path / "built"
    _bundle(root, ["libkicommon.so.10.0.6", "libkigal.so.10.0.6"])
    built.mkdir()
    for name in (*OWN, "libkicommon.so.10.0.6"):
        (built / name).write_text("simee")
    with pytest.raises(RuntimeError, match="libkigal.so.10.0.6"):
        linux_build.overlay(root, built)


def test_overlay_of_another_version_swaps_kicads_libraries_for_its_own(tmp_path):
    # a release-candidate rehearsal builds 10.0.7 on the 10.0.6 image: KiCad's libraries carry their version
    root, built = tmp_path / "bundle", tmp_path / "built"
    _bundle(root, ["libkicommon.so.10.0.6", "libkigal.so.10.0.6"])
    built.mkdir()
    for name in (*OWN, "libkicommon.so.10.0.7", "libkigal.so.10.0.7",
                 "libkiapi.so.10.0.7"):
        make_elf(built / name)
    replaced = linux_build.overlay(root, built)
    assert sorted(replaced) == ["lib/libkicommon.so.10.0.7", "lib/libkigal.so.10.0.7", *OWN_PLACED]
    assert sorted(p.name for p in (root / "lib").glob("libki*")) == ["libkicommon.so.10.0.7", "libkigal.so.10.0.7"]


def test_overlay_of_another_version_adds_the_libraries_only_that_version_has(tmp_path):
    # 11.0.0-rc1 on the 10.0.9 image: its libkicommon loads a new libkimdwproto, its 3D plugins a new libkicad_3d_import
    root, built = tmp_path / "bundle", tmp_path / "built"
    _bundle(root, ["libkicommon.so.10.0.9", "libkicad_3dsg.so.2.0"])
    needs = {"kicad-cli": ("libkicommon.so.11.0.0", "libwx.so.0", "libc.so.6"),
             "libs3d_plugin_oce.so": ("libkicad_3d_import.so", "libkicad_3dsg.so.2.0"),
             "libkicommon.so.11.0.0": ("libkimdwproto.so.11.0.0",)}
    for name in (*OWN, "libkicommon.so.11.0.0", "libkicad_3dsg.so.2.0", "libkimdwproto.so.11.0.0",
                 "libkicad_3d_import.so", "libkiunused.so.11.0.0"):
        make_elf(built / name, needed=needs.get(name, ()))
    replaced = linux_build.overlay(root, built)
    assert sorted(replaced) == ["lib/libkicad_3d_import.so", "lib/libkicad_3dsg.so.2.0", "lib/libkicommon.so.11.0.0",
                                "lib/libkimdwproto.so.11.0.0", *OWN_PLACED]
    for rel in replaced:
        assert (root / rel).read_bytes() == (built / Path(rel).name).read_bytes()


def test_source_versions_must_match_the_image():
    image = {"libwxgtk3.2-1t64": ("wxwidgets3.2", "3.2.8+dfsg-2"), "libgit2-1.9": ("libgit2", "1.9.0+ds-2")}
    same = {"libwxgtk3.2-dev": ("wxwidgets3.2", "3.2.8+dfsg-2"), "cmake": ("cmake", "3.31.6-2")}
    assert linux_build.mismatched_sources(image, same) == []
    newer = {"libgit2-dev": ("libgit2", "1.9.0+ds-2+deb13u1")}
    assert linux_build.mismatched_sources(image, newer) == [("libgit2", "1.9.0+ds-2", "1.9.0+ds-2+deb13u1")]


@pytest.mark.parametrize("platform", ["linux", "macos", "windows"])
def test_cli_passes_simee_ref_to_the_packager(monkeypatch, tmp_path, platform):
    from kicad_bundle import cli
    seen = {}
    monkeypatch.setitem(cli.PACKAGERS, platform, lambda *a, **k: seen.update(k) or [])
    cli.main(["--kicad-version", "10.0.6", "--platform", platform, "--simee-ref", "simee/10.0.6", "--cache", str(tmp_path)])
    assert seen == {"simee_ref": "simee/10.0.6"}


def test_cli_passes_a_base_image_to_the_linux_packager(monkeypatch, tmp_path):
    from kicad_bundle import cli
    seen = {}
    monkeypatch.setitem(cli.PACKAGERS, "linux", lambda *a, **k: seen.update(k) or [])
    cli.main(["--kicad-version", "11.0.0-rc1", "--platform", "linux", "--simee-ref", "rehearsal/11.0.0-rc1",
              "--base-image", "kicad/kicad:10.0.6", "--cache", str(tmp_path)])
    assert seen == {"simee_ref": "rehearsal/11.0.0-rc1", "base_image": "kicad/kicad:10.0.6"}


@pytest.mark.parametrize("platform", ["macos", "windows"])
def test_cli_refuses_a_base_image_outside_linux(monkeypatch, tmp_path, platform):
    from kicad_bundle import cli
    monkeypatch.setitem(cli.PACKAGERS, platform, lambda *a, **k: pytest.fail("packaged"))
    with pytest.raises(SystemExit):
        cli.main(["--kicad-version", "11.0.0-rc1", "--platform", platform, "--simee-ref", "x",
                  "--base-image", "kicad/kicad:10.0.6", "--cache", str(tmp_path)])


# The official image's history ends in the Debian image it was built FROM (debuerreotype's command).
HISTORY = ["USER kicad", "COPY /usr/installtemp/bin /usr/bin # buildkit",
           "ARG USER_NAME=kicad", "# debian.sh --arch 'amd64' out/ 'trixie' '@1789689600'"]


def test_debian_base_is_the_dated_debian_image_the_official_one_was_built_from():
    assert linux_build.debian_base(HISTORY) == "debian:trixie-20260918"
    assert linux_build.debian_base(["# debian.sh --arch 'arm64' --slim out/ 'trixie' '@1789689600'"]) == \
        "debian:trixie-20260918-slim"
    with pytest.raises(RuntimeError, match="Debian"):
        linux_build.debian_base(["FROM ubuntu"])


def test_runtime_dockerfile_installs_the_official_images_packages_from_debians_archive_of_that_day():
    text = linux_build.runtime_dockerfile("debian:trixie-20260918", "20260922T125549Z", ["zlib1g", "libgit2-1.9"])
    lines = text.splitlines()
    assert lines[0] == "FROM debian:trixie-20260918"
    for archive in ("debian", "debian-security"):
        # http: the Debian image has no CA certificates yet (apt checks the archive's signatures)
        assert f"http://snapshot.debian.org/archive/{archive}/20260922T125549Z/" in text
    # each package Debian has for the architecture (the official image has some amd64-only ones)
    assert "printf '%s\\n' libgit2-1.9 zlib1g | sort > /tmp/wanted" in text
    assert "apt-cache dumpavail" in text
    assert "apt-get install -y --no-install-recommends $(comm -12 /tmp/wanted /tmp/available)" in text


def test_native_context_lays_kicads_files_out_where_the_official_image_has_them(tmp_path):
    built, rootfs, context = tmp_path / "built", tmp_path / "rootfs", tmp_path / "context"
    built.mkdir()
    for name in (*OWN, "libkicommon.so.10.0.6", "dpkg-sources.txt"):
        (built / name).write_text(name)
    (rootfs / "usr/share/kicad/schemas").mkdir(parents=True)
    (rootfs / "usr/share/kicad/schemas/api.v1.schema.json").write_text("{}")
    linux_build.native_context(context, "simee-kicad-linux-arm64-runtime", built, rootfs,
                               ARCHES["arm64"], data=("usr/share/kicad/schemas",))
    found = sorted(str(p.relative_to(context)) for p in context.rglob("*") if p.is_file())
    assert found == ["Dockerfile", "usr/bin/_cvpcb.kiface", "usr/bin/_eeschema.kiface", "usr/bin/_pcbnew.kiface",
                     "usr/bin/kicad-cli", "usr/lib/aarch64-linux-gnu/kicad/plugins/3d/libs3d_plugin_idf.so",
                     "usr/lib/aarch64-linux-gnu/kicad/plugins/3d/libs3d_plugin_oce.so",
                     "usr/lib/aarch64-linux-gnu/kicad/plugins/3d/libs3d_plugin_vrml.so",
                     "usr/lib/aarch64-linux-gnu/libkicommon.so.10.0.6",
                     "usr/share/kicad/schemas/api.v1.schema.json"]
    assert (context / "Dockerfile").read_text().splitlines() == ["FROM simee-kicad-linux-arm64-runtime", "COPY usr/ /usr/"]


def test_cli_passes_an_arch_to_the_linux_packager(monkeypatch, tmp_path):
    from kicad_bundle import cli
    seen = {}
    monkeypatch.setitem(cli.PACKAGERS, "linux", lambda *a, **k: seen.update(k) or [])
    cli.main(["--kicad-version", "10.0.6", "--platform", "linux", "--arch", "arm64", "--simee-ref", "simee/10.0.6",
              "--cache", str(tmp_path)])
    assert seen == {"simee_ref": "simee/10.0.6", "arch": "arm64"}


@pytest.mark.parametrize("platform", ["macos", "windows"])
def test_cli_refuses_an_arch_outside_linux(monkeypatch, tmp_path, platform):
    from kicad_bundle import cli
    monkeypatch.setitem(cli.PACKAGERS, platform, lambda *a, **k: pytest.fail("packaged"))
    with pytest.raises(SystemExit):
        cli.main(["--kicad-version", "10.0.6", "--platform", platform, "--arch", "arm64", "--simee-ref", "x",
                  "--cache", str(tmp_path)])
