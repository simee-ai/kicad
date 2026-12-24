import subprocess
import tarfile

import pytest

from fake_gitlab import branch, not_found
from kicad_bundle import macbuilder
from kicad_bundle.macbuilder import GitSource, Pins

WX_CMAKE = """include(ExternalProject)

ExternalProject_Add(
    wxwidgets
    PREFIX  wxwidgets
    GIT_REPOSITORY https://gitlab.com/kicad/code/wxWidgets.git
    GIT_TAG kicad/macos-wx-3.2
    CONFIGURE_COMMAND ./configure --with-zlib=builtin
 )

ExternalProject_Add(
    wxpython
    GIT_REPOSITORY https://github.com/wxWidgets/Phoenix.git
    GIT_TAG 78938da1218483024b3a7acf55b5fb5513882916
)
"""
NGSPICE_CMAKE = """ExternalProject_Add(
    ngspice
    PREFIX  ngspice
    GIT_REPOSITORY git://git.code.sf.net/p/ngspice/ngspice
    GIT_TAG ngspice-45.2
    UPDATE_COMMAND      ""
    PATCH_COMMAND       ""
    CONFIGURE_COMMAND ./autogen.sh
    COMMAND ./configure --prefix=${ngspice_INSTALL_DIR} --with-ngshared
        --enable-xspice --enable-cider --disable-debug --disable-openmp
        LDFLAGS=-L/usr/local/opt/bison/lib
    BUILD_COMMAND  ${BIN_DIR}/run-with-path.sh ${CMAKE_MAKE_PROGRAM} /usr/local/opt/bison/bin:$ENV{PATH}
    BUILD_IN_SOURCE 1
    INSTALL_COMMAND make install
)
"""
LISTS = "set( PYTHON_VERSION 3.9.13 )\nset( PYTHON_X_Y_VERSION 3.9 )\n"
API = "https://gitlab.com/api/v4/projects"


def test_external_projects_reads_each_projects_git_source():
    assert macbuilder.external_projects(WX_CMAKE) == {
        "wxwidgets": GitSource("https://gitlab.com/kicad/code/wxWidgets.git", "kicad/macos-wx-3.2"),
        "wxpython": GitSource("https://github.com/wxWidgets/Phoenix.git", "78938da1218483024b3a7acf55b5fb5513882916")}


def test_pins_come_from_the_builders_release_branch_as_it_was_at_the_release():
    files = {"kicad-mac-builder/wx.cmake": WX_CMAKE, "kicad-mac-builder/ngspice.cmake": NGSPICE_CMAKE,
             "kicad-mac-builder/CMakeLists.txt": LISTS}

    history = branch("kicad/packaging/kicad-mac-builder", "10.0",
                     [("kmb2", "2026-09-02T10:00:00.000Z"), ("kmb1", "2026-08-20T10:00:00.000Z")])

    def fetch(url: str) -> bytes:
        kmb = f"{API}/kicad%2Fpackaging%2Fkicad-mac-builder/repository"
        if url in history:
            return history[url]
        for path, text in files.items():
            if url == f"{kmb}/files/{path.replace('/', '%2F')}/raw?ref=kmb1":
                return text.encode()
        raise AssertionError(url)

    assert macbuilder.pins("10.0.6", "2026-08-29T15:43:28Z", fetch) == Pins(
        "kmb1", GitSource("https://gitlab.com/kicad/code/wxWidgets.git", "kicad/macos-wx-3.2"),
        GitSource("https://git.code.sf.net/p/ngspice/ngspice", "ngspice-45.2"), "3.9.13", WX_CMAKE,
        NGSPICE_CMAKE)


def test_a_release_candidate_from_before_its_release_branch_takes_the_pins_from_master():
    # kicad-mac-builder branched 10.0 in March 2026, after 10.0.0-rc1: the RC was built from master
    files = {"kicad-mac-builder/wx.cmake": WX_CMAKE, "kicad-mac-builder/ngspice.cmake": NGSPICE_CMAKE,
             "kicad-mac-builder/CMakeLists.txt": LISTS}

    history = branch("kicad/packaging/kicad-mac-builder", "master", [("kmb-master", "2027-02-01T10:00:00.000Z")])

    def fetch(url: str) -> bytes:
        kmb = f"{API}/kicad%2Fpackaging%2Fkicad-mac-builder/repository"
        if url == f"{kmb}/branches/11.0":
            raise not_found(url)  # no such branch yet
        if url in history:
            return history[url]
        for path, text in files.items():
            if url == f"{kmb}/files/{path.replace('/', '%2F')}/raw?ref=kmb-master":
                return text.encode()
        raise AssertionError(url)

    assert macbuilder.pins("11.0.0-rc1", "2027-02-12T22:27:56Z", fetch).builder == "kmb-master"


def test_commit_of_a_tag_is_exact_and_of_a_gitlab_branch_is_its_head_at_the_release():
    refs = {"https://git.code.sf.net/p/ngspice/ngspice": "aaa\trefs/tags/ngspice-45.2\nbbb\trefs/tags/ngspice-45.2^{}\n",
            "https://gitlab.com/kicad/code/wxWidgets.git": "ccc\trefs/heads/kicad/macos-wx-3.2\n"}

    wx = branch("kicad/code/wxWidgets", "kicad/macos-wx-3.2",
                [("wx-now", "2026-09-23T17:12:23.000-07:00"), ("wx-then", "2026-08-01T09:00:00.000Z")])

    def fetch(url: str) -> bytes:
        return wx[url]

    def ls_remote(url: str, ref: str) -> str:
        return refs[url]

    until = "2026-08-29T15:43:28Z"
    assert macbuilder.commit(GitSource("https://git.code.sf.net/p/ngspice/ngspice", "ngspice-45.2"), until,
                             fetch, ls_remote) == "bbb"  # the commit an annotated tag points at
    assert macbuilder.commit(GitSource("https://gitlab.com/kicad/code/wxWidgets.git", "kicad/macos-wx-3.2"),
                             until, fetch, ls_remote) == "wx-then"
    sha = "78938da1218483024b3a7acf55b5fb5513882916"
    assert macbuilder.commit(GitSource("https://x/y.git", sha), until, fetch, ls_remote) == sha
    with pytest.raises(RuntimeError, match="branch"):
        macbuilder.commit(GitSource("https://github.com/x/y.git", "main"), until, fetch,
                          lambda url, ref: "ddd\trefs/heads/main\n")


def _git(*args, cwd):
    subprocess.run(["git", "-c", "protocol.file.allow=always", "-c", "user.name=t", "-c", "user.email=t@t",
                    *args], cwd=cwd, check=True, capture_output=True)


def test_git_archive_holds_the_commit_and_its_submodules_without_git_metadata(tmp_path):
    sub, top = tmp_path / "png", tmp_path / "wx"
    for repo in (sub, top):
        repo.mkdir()
        _git("init", "-q", cwd=repo)
    (sub / "LICENSE").write_text("png licence")
    _git("add", ".", cwd=sub)
    _git("commit", "-qm", "png", cwd=sub)
    (top / "README").write_text("wx")
    _git("add", "README", cwd=top)
    _git("submodule", "add", "-q", sub.as_uri(), "src/png", cwd=top)
    _git("commit", "-qm", "wx", cwd=top)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=top, capture_output=True, text=True).stdout.strip()

    archive = macbuilder.git_archive(GitSource(top.as_uri(), "main"), head, "wxWidgets", tmp_path / "cache")
    assert archive.name == f"wxWidgets-{head[:12]}.tar.gz"
    with tarfile.open(archive) as tar:
        names = sorted(m.name for m in tar if m.isfile())
    assert names == [f"wxWidgets-{head[:12]}/{n}" for n in (".gitmodules", "README", "src/png/LICENSE")]
    assert macbuilder.git_archive(GitSource("unused", "main"), head, "wxWidgets", tmp_path / "cache") == archive


WX_BUILD = """if (NOT DEFINED KICAD_CMAKE_BUILD_TYPE )
    message( FATAL_ERROR "KICAD_CMAKE_BUILD_TYPE must be set." )
elseif ( KICAD_CMAKE_BUILD_TYPE STREQUAL "Release" )
    set(wxwidgets_MAKE_ARGS "BUILD=release")
else ( ) # assume debug
    set(wxwidgets_MAKE_ARGS "BUILD=debug")
endif()

ExternalProject_Add(
    wxwidgets
    GIT_TAG kicad/macos-wx-3.2
    CONFIGURE_COMMAND   CPPFLAGS=-D__ASSERT_MACROS_DEFINE_VERSIONS_WITHOUT_UNDERSCORES=1 MAC_OS_X_VERSION_MIN_REQUIRED=${MACOS_MIN_VERSION} CC=clang CXX=clang++ ./configure
                        --prefix=${wxwidgets_INSTALL_DIR}
                        --with-macosx-version-min=${MACOS_MIN_VERSION}
                        --enable-monolithic
                        --with-opengl
    UPDATE_COMMAND ""
    BUILD_COMMAND make ${wxwidgets_MAKE_ARGS}
    BUILD_IN_SOURCE 1
 )
"""


def test_wx_build_is_the_builders_release_configure_and_make_command():
    build = macbuilder.wx_build(WX_BUILD, minos="11.6", prefix="/w/wx")
    assert build.env == {"CPPFLAGS": "-D__ASSERT_MACROS_DEFINE_VERSIONS_WITHOUT_UNDERSCORES=1",
                         "MAC_OS_X_VERSION_MIN_REQUIRED": "11.6", "CC": "clang", "CXX": "clang++"}
    assert build.configure == ["--prefix=/w/wx", "--with-macosx-version-min=11.6", "--enable-monolithic",
                               "--with-opengl"]
    assert build.make == ["BUILD=release"]


def test_ngspice_configure_is_the_builders_without_its_homebrews_paths():
    assert macbuilder.ngspice_configure(NGSPICE_CMAKE, prefix="/w/ngspice") == [
        "--prefix=/w/ngspice", "--with-ngshared", "--enable-xspice", "--enable-cider", "--disable-debug",
        "--disable-openmp"]
