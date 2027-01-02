import pytest

from kicad_bundle.portfile import Download, commands, downloads

SHA = "ab" * 64


def test_commands_split_cmake_into_calls_with_quoted_bracket_and_nested_arguments():
    text = '''# a comment (with parens)
set(A "x y" b) # trailing
string(REPLACE "." "_" OUT "R_${VERSION}")
vcpkg_replace_string("${SOURCE_PATH}/x.h" [[-DEV"]] [["]])
if((A AND B) OR C)
endif()
'''
    assert commands(text) == [
        ("set", [("A", False), ("x y", True), ("b", False)]),
        ("string", [("REPLACE", False), (".", True), ("_", True), ("OUT", False), ("R_${VERSION}", True)]),
        ("vcpkg_replace_string", [("${SOURCE_PATH}/x.h", True), ('-DEV"', True), ('"', True)]),
        ("if", [("(A", False), ("AND", False), ("B)", False), ("OR", False), ("C", False)]),
        ("endif", [])]


def test_from_github_with_a_ref_built_by_string_replace():
    portfile = f'''string(REPLACE "." "_" curl_version "curl-${{VERSION}}")
vcpkg_from_github(
    OUT_SOURCE_PATH SOURCE_PATH
    REPO curl/curl
    REF ${{curl_version}}
    SHA512 {SHA}
    HEAD_REF master
    PATCHES
        dependencies.patch # why
)'''
    assert downloads(portfile, "8.18.0") == [Download(
        ("https://github.com/curl/curl/archive/curl-8_18_0.tar.gz",), "curl-curl-curl-8_18_0.tar.gz", SHA,
        ("dependencies.patch",), main=True)]


def test_from_gitlab_from_sourceforge_and_a_regex_match():
    portfile = f'''string(REGEX MATCH "^([0-9]+)\\\\.([0-9]+)" PYVER "${{VERSION}}")
set(MINOR "${{CMAKE_MATCH_2}}")
vcpkg_from_gitlab(GITLAB_URL https://gitlab.freedesktop.org/ OUT_SOURCE_PATH SOURCE_PATH
    REPO freetype/freetype REF "VER-${{MINOR}}" SHA512 {SHA} PATCHES a.patch ${{EXTRA}})
set(PCRE_VERSION 8.45)
vcpkg_from_sourceforge(OUT_SOURCE_PATH OTHER REPO pcre/pcre REF ${{PCRE_VERSION}}
    FILENAME "pcre-${{PCRE_VERSION}}.zip" SHA512 {SHA})'''
    assert downloads(portfile, "2.13.3") == [
        Download(("https://gitlab.freedesktop.org/freetype/freetype/-/archive/VER-13/freetype-VER-13.tar.gz",),
                 "freetype-freetype-VER-13.tar.gz", SHA, ("a.patch",), main=True),
        Download(("https://sourceforge.net/projects/pcre/files/pcre/8.45/pcre-8.45.zip/download",),
                 "pcre-8.45.zip", SHA, (), main=False)]


def test_distfile_takes_its_patches_from_the_extraction_and_lists_go_through_variables():
    portfile = f'''set(PATCHES fix-a.patch)
list(APPEND PATCHES fix-b.patch)
vcpkg_download_distfile(ARCHIVE
    URLS "https://sourceware.org/pub/bzip2/bzip2-${{VERSION}}.tar.gz" "https://mirror/bzip2-${{VERSION}}.tar.gz"
    FILENAME "bzip2-${{VERSION}}.tar.gz"
    SHA512 {SHA}
)
vcpkg_extract_source_archive(SOURCE_PATH ARCHIVE "${{ARCHIVE}}" PATCHES ${{PATCHES}})'''
    assert downloads(portfile, "1.0.8") == [Download(
        ("https://sourceware.org/pub/bzip2/bzip2-1.0.8.tar.gz", "https://mirror/bzip2-1.0.8.tar.gz"),
        "bzip2-1.0.8.tar.gz", SHA, ("fix-a.patch", "fix-b.patch"), main=True)]


def test_function_bodies_do_not_change_the_variables():
    portfile = f'''function(helper)
    set(VERSION "3.11")
endfunction()
vcpkg_from_github(OUT_SOURCE_PATH SOURCE_PATH REPO python/cpython REF v${{VERSION}} SHA512 {SHA})'''
    assert downloads(portfile, "3.11.5")[0].urls == ("https://github.com/python/cpython/archive/v3.11.5.tar.gz",)


def test_an_unresolvable_download_fails():
    portfile = f'vcpkg_from_github(OUT_SOURCE_PATH SOURCE_PATH REPO a/b REF ${{UNKNOWN}} SHA512 {SHA})'
    with pytest.raises(RuntimeError, match="REF"):
        downloads(portfile, "1")


def test_an_unsupported_fetcher_fails():
    with pytest.raises(RuntimeError, match="vcpkg_from_git"):
        downloads("vcpkg_from_git(OUT_SOURCE_PATH SOURCE_PATH URL https://x REF abc)", "1")


# vcpkg's pcre2 10.49#2, in short: it reads the commit of pcre2's sljit submodule from GitHub's API.
PCRE2 = f'''vcpkg_from_github(OUT_SOURCE_PATH SOURCE_PATH REPO PCRE2Project/pcre2 REF "pcre2-${{VERSION}}" SHA512 {SHA})
if("jit" IN_LIST FEATURES)
    if(VCPKG_USE_HEAD_VERSION)
        set(pcre2_ref "${{VCPKG_HEAD_VERSION}}")
        set(sljit_gitlink_hash SKIP_SHA512)
    else()
        set(pcre2_ref "pcre2-${{VERSION}}")
        set(sljit_gitlink_hash SHA512 {"cd" * 64})
    endif()
    vcpkg_download_distfile(sljit_gitlink
        URLS "https://api.github.com/repos/PCRE2Project/pcre2/contents/deps/sljit?ref=${{pcre2_ref}}"
        FILENAME "pcre2-${{pcre2_ref}}-sljit-gitlink.json"
        ${{sljit_gitlink_hash}}
    )
    file(READ "${{sljit_gitlink}}" sljit_gitlink_contents)
    string(JSON sljit_ref GET "${{sljit_gitlink_contents}}" sha)
    if(VCPKG_USE_HEAD_VERSION)
        vcpkg_download_distfile(sljit_archive
            URLS "https://github.com/zherczeg/sljit/archive/${{sljit_ref}}.tar.gz"
            FILENAME "zherczeg-sljit-${{sljit_ref}}.tar.gz"
            SKIP_SHA512
        )
        vcpkg_extract_source_archive(SLJIT_SOURCE_PATH ARCHIVE "${{sljit_archive}}")
    else()
        vcpkg_from_github(OUT_SOURCE_PATH SLJIT_SOURCE_PATH REPO zherczeg/sljit REF "${{sljit_ref}}" SHA512 {"ef" * 64})
    endif()
endif()
'''


def test_a_download_named_by_another_downloads_json_is_resolved_by_reading_that():
    asked = []

    def read(download):
        asked.append(download.filename)
        return b'{"name": "sljit", "sha": "de0259c7", "_links": {"git": "https://x"}}'

    found = downloads(PCRE2, "10.49", read)
    assert [(d.urls, d.sha512, d.main) for d in found] == [
        (("https://github.com/PCRE2Project/pcre2/archive/pcre2-10.49.tar.gz",), SHA, True),
        (("https://api.github.com/repos/PCRE2Project/pcre2/contents/deps/sljit?ref=pcre2-10.49",), "cd" * 64, False),
        (("https://github.com/zherczeg/sljit/archive/de0259c7.tar.gz",), "ef" * 64, False)]
    assert asked == ["pcre2-pcre2-10.49-sljit-gitlink.json"]


def test_a_download_named_by_another_fails_when_that_cannot_be_read():
    with pytest.raises(RuntimeError, match="REF"):
        downloads(PCRE2, "10.49")


@pytest.mark.parametrize("conditions, ref", [
    (["NOT VCPKG_USE_HEAD_VERSION", "WIN32", None], "ref0"),  # the rest run only with --head, the else() too
    (["VCPKG_USE_HEAD_VERSION", "WIN32", None], "ref2"),  # all but the first may run: as listed, the last set stands
    (["WIN32", "VCPKG_USE_HEAD_VERSION"], "ref0"),
    (["WIN32", "NOT VCPKG_USE_HEAD_VERSION", None], "ref1"),
])
def test_an_elseif_keeps_what_the_branches_before_it_say_of_a_head_build(conditions, ref):
    branches = [f"{'else()' if c is None else f'elseif({c})' if i else f'if({c})'}\nset(REF ref{i})"
                for i, c in enumerate(conditions)]
    portfile = "\n".join([*branches, "endif()", "vcpkg_from_github(OUT_SOURCE_PATH SOURCE_PATH REPO a/b REF ${REF} "
                          f"SHA512 {SHA})"])
    assert downloads(portfile, "1")[0].urls == (f"https://github.com/a/b/archive/{ref}.tar.gz",)


def test_what_only_a_head_build_does_is_left_out_whichever_way_it_is_asked():
    portfile = f'''if(NOT VCPKG_USE_HEAD_VERSION)
    set(REF v1)
else()
    set(REF main)
endif()
if(VCPKG_TARGET_IS_WINDOWS)
    set(EXTRA win.patch)
else()
    list(APPEND EXTRA other.patch)
endif()
vcpkg_from_github(OUT_SOURCE_PATH SOURCE_PATH REPO a/b REF ${{REF}} SHA512 {SHA} PATCHES ${{EXTRA}})'''
    assert downloads(portfile, "1") == [Download(("https://github.com/a/b/archive/v1.tar.gz",), "a-b-v1.tar.gz", SHA,
                                                 ("win.patch", "other.patch"), main=True)]
