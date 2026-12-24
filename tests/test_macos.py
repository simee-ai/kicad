import pytest

import tiny_macho
from kicad_bundle import macos, macos_build


def _bundle(tmp_path, minos):
    contents = tmp_path / "KiCad.app/Contents"
    for rel, needs in {"MacOS/kicad-cli": (11, 6), "Frameworks/libTKBO.7.9.3.dylib": minos}.items():
        (contents / rel).parent.mkdir(parents=True)
        (contents / rel).write_bytes(tiny_macho.thin("arm64", "11111111-1111-1111-1111-111111111111", needs))
    return contents


def test_a_bundle_with_a_file_for_a_newer_macos_than_simees_minimum_fails(tmp_path, monkeypatch):
    # cli-10.0.8-2's Open CASCADE needed macOS 15, which only simee-core's release packaging noticed (simee-kicad#68)
    monkeypatch.setattr(macos_build, "check_imports", lambda contents, files, arch: None)
    with pytest.raises(RuntimeError, match=r"(?s)newer macOS than 14\.0.*libTKBO\.7\.9\.3\.dylib \(arm64\): 15\.0"):
        macos.check_bundle(_bundle(tmp_path, (15, 0)), "arm64")


def test_every_library_of_a_bundle_must_find_its_imports(tmp_path, monkeypatch):
    checked = []
    monkeypatch.setattr(macos_build, "check_imports", lambda contents, files, arch: checked.extend(files))
    contents = _bundle(tmp_path, (14, 0))
    macos.check_bundle(contents, "arm64")
    assert checked == [contents / "Frameworks/libTKBO.7.9.3.dylib", contents / "MacOS/kicad-cli"]
