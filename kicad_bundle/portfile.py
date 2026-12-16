"""The source downloads a vcpkg portfile makes, read without running it: just enough CMake (set, list,
string, reading and including the port's own files, calling the portfile's own functions and macros,
and the vcpkg fetch helpers) to resolve their URLs, file names, SHA512s and patches.

Control flow is ignored, so a download behind an if() is listed whatever the condition: the sources
of a port are then a superset of what the build used, never less. Every download is checked against
the SHA512 in the portfile, so a URL resolved wrongly fails rather than shipping the wrong source."""

import json
import re
from dataclasses import dataclass

GITHUB = "https://github.com"
SOURCEFORGE = "https://sourceforge.net/projects"
UNKNOWN = "\0"  # marks the expansion of an undefined variable
_TOKEN = re.compile(r"""\s+|\#\[(=*)\[.*?\]\1\]|\#[^\n]*|\[(=*)\[\n?(.*?)\]\2\]|"((?:\\.|[^"\\])*)"|[^\s()#"]+|[()]""", re.S)
_CALL = re.compile(r"([A-Za-z_]\w*)\s*\(")
_VAR = re.compile(r"\$\{([^${}]*)\}")
_VAR_ONLY = re.compile(f"{UNKNOWN}[^{UNKNOWN}]*{UNKNOWN}")
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", ";": ";"}


@dataclass(frozen=True)
class Download:
    urls: tuple[str, ...]  # tried in order
    filename: str
    sha512: str
    patches: tuple[str, ...]  # applied to it, in order (files of the port, or paths vcpkg made)
    main: bool  # the port's own source (SOURCE_PATH), where its licence files are


def _unescape(text: str) -> str:
    return re.sub(r"\\(.)", lambda m: _ESCAPES.get(m.group(1), m.group(1)), text)


def commands(text: str) -> list[tuple[str, list[tuple[str, bool]]]]:
    """Every command call in CMake source as (name, [(argument, quoted)]). Comments are dropped;
    bracket and quoted arguments count as quoted; parentheses nested in arguments are kept in them."""
    found, pos = [], 0
    while pos < len(text):
        if text[pos] == "#":
            pos = _TOKEN.match(text, pos).end()
            continue
        call = _CALL.match(text, pos)
        if not call:
            pos += 1
            continue
        args, depth, pos, current = [], 0, call.end(), None
        while True:
            token = _TOKEN.match(text, pos)
            pos = token.end()
            raw = token.group(0)
            if raw.isspace() or raw.startswith("#"):
                if current is not None:
                    args.append((current, False))
                    current = None
                continue
            if raw == ")" and depth == 0:
                break
            if token.group(3) is not None or token.group(4) is not None:
                args.append((token.group(3) if token.group(3) is not None else _unescape(token.group(4)), True))
                continue
            depth += raw.count("(") - raw.count(")")
            current = (current or "") + raw
        if current is not None:
            args.append((current, False))
        found.append((call.group(1), args))
    return found


class _Scope:
    def __init__(self, version: str, parent: "_Scope | None" = None):
        self.vars = {"VERSION": version}
        self.parent = parent  # the caller's, in a function

    def expand(self, text: str) -> str:
        while m := _VAR.search(text):
            text = text[:m.start()] + self.vars.get(m.group(1), f"{UNKNOWN}{m.group(1)}{UNKNOWN}") + text[m.end():]
        return text

    def values(self, args: list[tuple[str, bool]]) -> list[str]:
        """Arguments after expansion; an unquoted one is a list and splits on ';'."""
        out = []
        for arg, quoted in args:
            value = self.expand(arg)
            # An undefined variable expands to nothing, so alone in an unquoted argument it's no item.
            out += [value] if quoted else [v for v in value.split(";") if v and not _VAR_ONLY.fullmatch(v)]
        return out


def _keywords(values: list[str], one: set[str], multi: set[str]) -> dict[str, str | list[str]]:
    """cmake_parse_arguments: one-value and multi-value keywords; anything else ends a multi-value run."""
    parsed, key = {}, None
    for v in values:
        if v in one or v in multi:
            key = v
            parsed[key] = [] if v in multi else ""
        elif key in one:
            parsed[key], key = v, None
        elif key in multi:
            parsed[key].append(v)
    return parsed


def _require(call: str, args: dict, *names: str) -> None:
    for name in names:
        value = args.get(name)
        if not value or UNKNOWN in "".join(value if isinstance(value, list) else [value]):
            shown = str(value).replace(UNKNOWN, "") if value else "nothing"
            raise RuntimeError(f"{call}: can't resolve {name} ({shown}) without running the portfile")


_FETCH_ONE = {"OUT_SOURCE_PATH", "REPO", "REF", "SHA512", "HEAD_REF", "GITHUB_HOST", "GITLAB_URL", "FILENAME",
              "FILE_DISAMBIGUATOR", "AUTHORIZATION_TOKEN", "WORKING_DIRECTORY"}


def _from_forge(name: str, values: list[str]) -> Download:
    a = _keywords(values, _FETCH_ONE, {"PATCHES"})
    _require(name, a, "REPO", "REF", "SHA512") if name != "vcpkg_from_sourceforge" else _require(name, a, "REPO", "SHA512", "FILENAME")
    repo, ref = a["REPO"], a.get("REF", "")
    sanitized = ref.replace("/", "_-")
    suffix = f"-{a['FILE_DISAMBIGUATOR']}" if a.get("FILE_DISAMBIGUATOR") else ""
    if name == "vcpkg_from_github":
        host = a.get("GITHUB_HOST", GITHUB).rstrip("/")
        url = (f"https://api.github.com/repos/{repo}/tarball/{ref}" if "USE_TARBALL_API" in values
               else f"{host}/{repo}/archive/{ref}.tar.gz")
        filename = f"{repo.replace('/', '-')}-{sanitized}{suffix}.tar.gz"
    elif name == "vcpkg_from_gitlab":
        _require(name, a, "GITLAB_URL")
        url = f"{a['GITLAB_URL'].rstrip('/')}/{repo}/-/archive/{ref}/{repo.rsplit('/', 1)[-1]}-{ref}.tar.gz"
        filename = f"{repo.replace('/', '-')}-{sanitized}{suffix}.tar.gz"
    else:
        org, _, project = repo.partition("/")
        url = (f"{SOURCEFORGE}/{org}/files/{project}/{ref}/{a['FILENAME']}/download" if ref
               else f"{SOURCEFORGE}/{repo}/files/{a['FILENAME']}/download")
        filename = a["FILENAME"]
    return Download((url,), filename, a["SHA512"].lower(), tuple(a.get("PATCHES", [])),
                    main=a.get("OUT_SOURCE_PATH") == "SOURCE_PATH")


FORGES = ("vcpkg_from_github", "vcpkg_from_gitlab", "vcpkg_from_sourceforge")


PORT_DIR = "\1port"  # CMAKE_CURRENT_LIST_DIR: the port folder, whose files are given
_MAX_DEPTH = 32  # nested include()s and calls of the portfile's own functions and macros


class _Run:
    """Runs the commands of a portfile that set variables or name its downloads, inlining the
    portfile's own functions and macros where it calls them and the port files it include()s."""

    def __init__(self, version: str, files: dict[str, bytes]):
        self.files, self.found, self.defined = files, [], {}
        self.scope = _Scope(version)
        self.scope.vars["CMAKE_CURRENT_LIST_DIR"] = PORT_DIR

    def file(self, path: str) -> str | None:
        """A file of the port folder, by the path the portfile names it with (None: not one)."""
        if not path.startswith(PORT_DIR + "/"):
            return None
        data = self.files.get(path.removeprefix(PORT_DIR + "/"))
        return data.decode(errors="replace") if data is not None else None

    def block(self, calls: list, depth: int = 0) -> None:
        if depth > _MAX_DEPTH:
            raise RuntimeError("the portfile nests include()s or calls too deeply to follow without running it")
        i = 0
        while i < len(calls):
            name, args = calls[i]
            lower = name.lower()
            if lower in ("function", "macro"):
                end, nested = i + 1, 1
                while end < len(calls) and nested:
                    n = calls[end][0].lower()
                    nested += n in ("function", "macro")
                    nested -= n in ("endfunction", "endmacro")
                    end += 1
                values = self.scope.values(args)
                if values:
                    self.defined[values[0].lower()] = (lower == "macro", values[1:], calls[i + 1:end - 1])
                i = end
                continue
            self.call(name, args, depth)
            i += 1

    def call(self, name: str, args: list, depth: int) -> None:
        scope, lower = self.scope, name.lower()
        values = scope.values(args)
        if lower in self.defined:
            self.inline(*self.defined[lower], values, depth)
        elif lower == "include" and values and (text := self.file(values[0])) is not None:
            self.block(commands(text), depth + 1)
        elif lower == "set" and values:
            kept = values[1:values.index("CACHE")] if "CACHE" in values else [v for v in values[1:] if v != "PARENT_SCOPE"]
            target = scope.parent if "PARENT_SCOPE" in values[1:] and scope.parent else scope
            if kept:
                target.vars[values[0]] = ";".join(kept)
            else:
                target.vars.pop(values[0], None)
        elif lower == "unset" and values:
            scope.vars.pop(values[0], None)
        elif lower == "list" and len(values) >= 2:
            _list(scope, values)
        elif lower == "string" and values:
            _string(scope, values)
        elif lower == "file" and len(values) >= 3 and values[0] in ("READ", "STRINGS"):
            self.read(values)
        elif lower in FORGES:
            self.found.append(_from_forge(lower, values))
        elif lower == "vcpkg_download_distfile":
            a = _keywords(values[1:], _FETCH_ONE, {"URLS", "HEADERS"})
            _require(name, a, "URLS", "FILENAME", "SHA512")
            self.found.append(Download(tuple(a["URLS"]), a["FILENAME"], a["SHA512"].lower(), (), main=False))
            scope.vars[values[0]] = f"{UNKNOWN}download:{len(self.found) - 1}{UNKNOWN}"
        elif lower in ("vcpkg_extract_source_archive", "vcpkg_extract_source_archive_ex"):
            a = _keywords(values, {"OUT_SOURCE_PATH", "ARCHIVE", "SOURCE_BASE", "BASE_DIRECTORY",
                                   "WORKING_DIRECTORY", "REF"}, {"PATCHES"})
            if m := re.fullmatch(f"{UNKNOWN}download:(\\d+){UNKNOWN}", a.get("ARCHIVE", "")):
                i = int(m.group(1))
                out = a.get("OUT_SOURCE_PATH") or (values[0] if values[0] != "ARCHIVE" else "")
                d = self.found[i]
                self.found[i] = Download(d.urls, d.filename, d.sha512, tuple(a.get("PATCHES", [])), out == "SOURCE_PATH")
        elif lower.startswith("vcpkg_from_"):
            raise RuntimeError(f"{name}: this kind of source download isn't supported yet")

    def read(self, values: list[str]) -> None:
        """file(READ <file> <var>) or file(STRINGS <file> <var> [REGEX <regex>]) of a port file. Any
        other file is left unread, so a download that uses what it holds fails as unresolved."""
        text = self.file(values[1])
        if text is None:
            return
        if values[0] == "READ":
            self.scope.vars[values[2]] = text
            return
        lines = text.splitlines()
        if "REGEX" in values[3:-1]:
            pattern = values[values.index("REGEX", 3) + 1]
            lines = [line for line in lines if re.search(pattern, line)]
        self.scope.vars[values[2]] = ";".join(line.replace(";", "\\;") for line in lines)

    def inline(self, macro: bool, params: list[str], body: list, values: list[str], depth: int) -> None:
        """A call of the portfile's own function (in a scope of its own, which only PARENT_SCOPE leaves)
        or macro (in the caller's scope, its arguments variables only while it runs)."""
        bound = {"ARGC": str(len(values)), "ARGV": ";".join(values), "ARGN": ";".join(values[len(params):]),
                 **{f"ARGV{i}": v for i, v in enumerate(values)}, **dict(zip(params, values))}
        caller = self.scope
        if macro:
            saved = {k: caller.vars.get(k) for k in bound}
            caller.vars.update(bound)
        else:
            self.scope = _Scope("", parent=caller)
            self.scope.vars = {**caller.vars, **bound}
        try:
            self.block(body, depth + 1)
        finally:
            if macro:
                for k, v in saved.items():
                    if v is None:
                        caller.vars.pop(k, None)
                    else:
                        caller.vars[k] = v
            self.scope = caller


def downloads(portfile: str, version: str, files: dict[str, bytes] | None = None) -> list[Download]:
    """The source downloads of a portfile, for the port version given, in the order it makes them.
    files: the port folder's files by their path in it, which the portfile may include() or read."""
    run = _Run(version, files or {})
    run.block(commands(portfile))
    return run.found


def _list(scope: _Scope, values: list[str]) -> None:
    mode, var = values[0], values[1]
    old = [v for v in scope.vars.get(var, "").split(";") if v]
    if mode in ("APPEND", "PREPEND"):
        scope.vars[var] = ";".join(values[2:] + old if mode == "PREPEND" else old + values[2:])
    elif mode == "GET" and len(values) >= 4:
        try:
            scope.vars[values[-1]] = ";".join(old[int(i)] for i in values[2:-1])
        except (ValueError, IndexError):
            scope.vars.pop(values[-1], None)
    elif mode == "LENGTH" and len(values) == 3:
        scope.vars[values[2]] = str(len(old))


def _json(text: str, path: list[str]) -> str | None:
    """string(JSON <out> GET <json> <member|index>...): None where there's no such element."""
    try:
        value = json.loads(text)
        for key in path:
            value = value[int(key)] if isinstance(value, list) else value[key]
    except (ValueError, KeyError, IndexError, TypeError):
        return None
    if isinstance(value, bool):
        return "ON" if value else "OFF"
    return value if isinstance(value, str) else "" if value is None else json.dumps(value)


def _string(scope: _Scope, values: list[str]) -> None:
    mode = values[0]
    if mode == "REPLACE" and len(values) >= 4:
        scope.vars[values[3]] = "".join(values[4:]).replace(values[1], values[2])
    elif mode == "REGEX" and len(values) >= 5 and values[1] in ("MATCH", "REPLACE"):
        if values[1] == "MATCH":
            pattern, out, text = values[2], values[3], "".join(values[4:])
            m = re.search(pattern, text)
            scope.vars[out] = m.group(0) if m else ""
            for i in range(10):
                scope.vars[f"CMAKE_MATCH_{i}"] = (m.group(i) or "") if m and i <= m.re.groups else ""
        elif len(values) >= 6:
            pattern, repl, out, text = values[2], values[3], values[4], "".join(values[5:])
            scope.vars[out] = re.sub(pattern, repl, text)
    elif mode in ("TOLOWER", "TOUPPER") and len(values) == 3:
        scope.vars[values[2]] = values[1].lower() if mode == "TOLOWER" else values[1].upper()
    elif mode == "STRIP" and len(values) == 3:
        scope.vars[values[2]] = values[1].strip()
    elif mode in ("APPEND", "PREPEND") and len(values) >= 2:
        old, new = scope.vars.get(values[1], ""), "".join(values[2:])
        scope.vars[values[1]] = old + new if mode == "APPEND" else new + old
    elif mode == "CONCAT" and len(values) >= 2:
        scope.vars[values[1]] = "".join(values[2:])
    elif mode == "SUBSTRING" and len(values) == 5:
        text, begin, length = values[1], int(values[2]), int(values[3])
        scope.vars[values[4]] = text[begin:] if length == -1 else text[begin:begin + length]
    elif mode == "JSON" and len(values) >= 4 and values[2] == "GET":
        found = _json(values[3], values[4:])
        if found is None:
            scope.vars.pop(values[1], None)
        else:
            scope.vars[values[1]] = found
