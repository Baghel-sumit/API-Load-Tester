"""Parse a pasted curl command (typically Chrome "Copy as cURL (bash)") into a loadtool API mapping.

Secret values (secret-named headers, ``-b`` cookies, secret-named query params) never appear in
``CurlImport.api``: they are replaced by ``${AUTH_TOKEN…}`` references and returned in ``variables``.
"""
from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field
from typing import Iterable, Mapping
from urllib.parse import urlsplit

from loadtool.config import METHODS, ConfigError
from loadtool.postman import SECRET_NAME, SecretMapper, hide_query_secrets
from loadtool.templates import PLACEHOLDER_RE, PLACEHOLDERS


class CurlError(ConfigError):
    """The input can't be imported; the message is user-facing."""


@dataclass
class CurlImport:
    api: dict
    variables: dict[str, str]
    warnings: list[str] = field(default_factory=list)


_DATA_OPTS = {"-d", "--data", "--data-raw", "--data-binary", "--data-ascii"}
_VALUE_OPTS = _DATA_OPTS | {"--json", "-X", "--request", "-H", "--header", "-b", "--cookie",
                            "-A", "--user-agent", "-e", "--referer", "--url", "-u", "--user"}
_IGNORED_FLAGS = {"--compressed", "-k", "--insecure", "-L", "--location", "-s", "--silent",
                  "-S", "--show-error", "-v", "--verbose", "-i", "--include", "--http1.1",
                  "--http2", "--http1.0", "--http3", "--no-keepalive", "--globoff", "-g"}
_IGNORED_VALUE_OPTS = {"-m", "--max-time", "--connect-timeout", "-o", "--output", "-w",
                       "--write-out", "--retry", "-x", "--proxy", "-c", "--cookie-jar",
                       "--resolve", "--retry-delay", "--max-redirs", "--cacert", "--cert",
                       "--key", "-E", "--interface", "--retry-max-time", "--limit-rate"}
_SHORT_WITH_VALUE = {o for o in _VALUE_OPTS | _IGNORED_VALUE_OPTS if len(o) == 2} | {"-F"}
_FLAG_GROUP = re.compile(r"^-[skLSviI]{2,}$")
_ANSI_ESC = re.compile(r"\\(x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|.)", re.S)
_VERSION_SEG = re.compile(r"^v\d+(\.\d+)*$", re.I)
_SHELL_VAR = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SHELL_OPERATORS = {"|", ">", ">>", "<", ";", "&&", "||", "&"}
_CURLY_QUOTES = "\u2018\u2019\u201c\u201d"
_POSTMAN_VAR = re.compile(r"\{\{[^{}]*\}\}")


def _decode_ansi(raw: str) -> str:
    def esc(e: re.Match) -> str:
        c = e.group(1)
        if c[0] in "xu" and len(c) > 1:
            return chr(int(c[1:], 16))
        return {"n": "\n", "t": "\t", "r": "\r"}.get(c, c if c in "\\'\"" else "\\" + c)
    return _ANSI_ESC.sub(esc, raw)


def _dollar(text: str, i: int) -> tuple[str, int]:
    """Text for the unescaped ``$`` at ``text[i]``: ``$NAME`` becomes ``${NAME}`` (a loadtool
    variable, like the shell would expand it); anything else (``${…}``, a lone ``$``) is kept."""
    m = _SHELL_VAR.match(text, i + 1)
    if m:
        return "${" + m.group(0) + "}", m.end()
    return "$", i + 1


def _split(text: str) -> tuple[list[str], str | None]:
    """Shell-like word splitting: plain words, '...', "..." and ANSI-C $'...' (outside quotes only).

    Stops at the first unquoted shell operator word (``|``, ``>``, ``&&``, …) and returns it
    with the words before it (``None`` when there is none).
    """
    words: list[str] = []
    cur: list[str] = []
    in_word = False
    plain = True   # the current word has no quoting or escapes
    i, n = 0, len(text)

    def unbalanced() -> CurlError:
        return CurlError("could not parse the command: no closing quotation")

    def end_word() -> str | None:
        nonlocal cur, in_word, plain
        word, was_plain = "".join(cur), plain
        cur, in_word, plain = [], False, True
        if was_plain and word in _SHELL_OPERATORS:
            return word
        words.append(word)
        return None

    while i < n:
        c = text[i]
        if c.isspace():
            if in_word and (op := end_word()):
                return words, op
            i += 1
        elif c == "\\":
            if i + 1 >= n:
                raise CurlError("could not parse the command: trailing backslash")
            if text[i + 1] == "\n" or (text[i + 1] == "\r" and text[i + 2:i + 3] == "\n"):
                if text[i + 1] == "\r":
                    i += 1
                if in_word and (op := end_word()):
                    return words, op
            else:
                cur.append(text[i + 1])
                in_word, plain = True, False
            i += 2
        elif c == "'":
            j = text.find("'", i + 1)
            if j < 0:
                raise unbalanced()
            cur.append(text[i + 1:j])
            in_word, plain, i = True, False, j + 1
        elif c == "$" and text[i + 1:i + 2] == "'":
            j = i + 2
            while j < n and text[j] != "'":
                j += 2 if text[j] == "\\" else 1
            if j >= n:
                raise unbalanced()
            cur.append(_decode_ansi(text[i + 2:j]))
            in_word, plain, i = True, False, j + 1
        elif c == '"':
            j, buf = i + 1, []
            while j < n and text[j] != '"':
                if text[j] == "\\" and j + 1 < n and text[j + 1] in '\\"$`\n':
                    if text[j + 1] != "\n":
                        buf.append(text[j + 1])
                    j += 2
                elif text[j] == "$":
                    part, j = _dollar(text, j)
                    buf.append(part)
                else:
                    buf.append(text[j])
                    j += 1
            if j >= n:
                raise unbalanced()
            cur.append("".join(buf))
            in_word, plain, i = True, False, j + 1
        elif c == "$":
            part, i = _dollar(text, i)
            cur.append(part)
            in_word = True
        elif c in _CURLY_QUOTES:
            # acting as a quote (outside straight quotes); inside '…' / "…" it's just text
            raise CurlError("the command has curly quotes (’ “) — copy it from a code block or plain text")
        else:
            cur.append(c)
            in_word = True
            i += 1
    if in_word and (op := end_word()):
        return words, op
    return words, None


def _tokenize(text: str) -> tuple[list[str], str | None]:
    if not isinstance(text, str):
        raise CurlError("paste a command that starts with curl")
    text = text.strip()
    if text.startswith("$ "):
        text = text[2:].lstrip()
    tokens, operator = _split(text)
    if not tokens or tokens[0] != "curl":
        raise CurlError("paste a command that starts with curl")
    return tokens[1:], operator


def _postman_vars(text: str, mapper: SecretMapper, field_name: str, warnings: list[str]) -> str:
    """Postman ``{{name}}`` (e.g. from Postman's code view) -> ``${NAME}``, as Postman import does;
    loadtool's own placeholders (``{{uuid}}``, ``{{random_int:1:5}}``, …) are kept."""
    def repl(m: re.Match) -> str:
        own = PLACEHOLDER_RE.fullmatch(m.group(0))
        if own and own.group(1) in PLACEHOLDERS:
            return m.group(0)
        return mapper.sub(m.group(0), field_name, warnings)
    return _POSTMAN_VAR.sub(repl, text)


def _name_from_url(url: str, existing: set[str]) -> str:
    path = urlsplit(url).path
    segs = [s for s in path.split("/") if s and not _VERSION_SEG.match(s) and not s.isdigit()
            and "${" not in s and "{{" not in s]
    name = re.sub(r"[^a-z0-9]+", "_", "_".join(segs[-3:]).lower()).strip("_") or "request"
    cand, n = name, 1
    while cand in existing:
        n += 1
        cand = f"{name}_{n}"
    return cand


def parse_curl(text: str, base_url: str | None = None,
               existing_names: Iterable[str] = (),
               known_values: Mapping[str, str] | None = None,
               taken_vars: Iterable[str] = ()) -> CurlImport:
    tokens, operator = _tokenize(text)
    warnings: list[str] = []

    def warn(msg: str) -> None:
        if msg not in warnings:
            warnings.append(msg)

    if operator:
        warn(f"text after '{operator}' ignored")

    urls: list[str] = []
    method: str | None = None
    head = get_flag = False
    data: list[tuple[str, str]] = []      # (option, value)
    headers: list[tuple[str, str]] = []   # in order of appearance
    json_flag = False

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok.startswith("-") or tok == "-":
            urls.append(tok)
            continue
        opt, value = tok, None
        if tok.startswith("--"):
            if "=" in tok:
                opt, value = tok.split("=", 1)
        elif len(tok) > 2 and tok[:2] in _SHORT_WITH_VALUE:
            opt, value = tok[:2], tok[2:]
        elif _FLAG_GROUP.match(tok):
            warn(f"{tok} ignored")
            head = head or "I" in tok
            continue

        takes_value = opt in _VALUE_OPTS or opt in _IGNORED_VALUE_OPTS or opt in (
            "-F", "--form", "--form-string", "--data-urlencode")
        if takes_value and value is None:
            if i >= len(tokens):
                raise CurlError(f"option {opt} needs a value")
            value = tokens[i]
            i += 1

        if opt in ("-F", "--form", "--form-string"):
            raise CurlError("form data (-F) isn't supported — only JSON bodies can be imported")
        if opt == "--data-urlencode":
            raise CurlError("--data-urlencode isn't supported — only JSON bodies can be imported")
        if opt in _DATA_OPTS or opt == "--json":
            if opt != "--data-raw" and value.startswith("@"):
                raise CurlError("data from a file (@…) isn't supported")
            data.append((opt, value))
            json_flag = json_flag or opt == "--json"
        elif opt in ("-X", "--request"):
            method = value.upper()
        elif opt in ("-H", "--header"):
            name, _, val = value.partition(":")   # "X;" / "X:" (no value) are skipped
            name, val = name.strip(), val.strip()
            if name and val:
                headers.append((name, val))
        elif opt in ("-b", "--cookie"):
            if "=" in value:
                headers.append(("Cookie", value))
            else:
                warn("cookie file (-b) not imported")
        elif opt in ("-A", "--user-agent"):
            headers.append(("User-Agent", value))
        elif opt in ("-e", "--referer"):
            headers.append(("Referer", value))
        elif opt == "--url":
            urls.append(value)
        elif opt in ("-u", "--user"):
            warn("basic auth (-u) not imported")
        elif opt in ("-I", "--head"):
            head = True
        elif opt in ("-G", "--get"):
            get_flag = True
        elif opt in _IGNORED_FLAGS or opt in _IGNORED_VALUE_OPTS:
            warn(f"{opt} ignored")
        else:
            warn(f"unknown option {opt if tok.startswith('--') else tok[:2]} ignored")

    if not urls:
        raise CurlError("no URL found in the command")
    if len(urls) > 1:
        raise CurlError("more than one URL — import one request at a time")

    mapper = SecretMapper(dict(known_values or {}), taken_vars)
    sub_warnings: list[str] = []
    url = _postman_vars(urls[0], mapper, "url", sub_warnings)
    headers = [(name, _postman_vars(val, mapper, f"header {name}", sub_warnings))
               for name, val in headers]
    data = [(opt, _postman_vars(val, mapper, "body", sub_warnings)) for opt, val in data]
    for w in sub_warnings:
        warn(w)
    if not re.match(r"^([A-Za-z][A-Za-z0-9+.-]*://|\$\{)", url):
        url = "https://" + url
        warn("url: no scheme, prefixed https://")
    try:
        urlsplit(url)
    except ValueError:
        raise CurlError("the URL is not valid") from None
    m = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*://)([^/?#]*)(.*)$", url, re.S)
    if m and "@" in m.group(2):
        url = m.group(1) + m.group(2).rsplit("@", 1)[1] + m.group(3)
        warn("basic auth (-u) not imported")

    # headers: merge duplicates (case-insensitive); cookies join with "; "
    merged: dict[str, tuple[str, str]] = {}
    for name, val in headers:
        key = name.lower()
        if key in merged:
            old_name, old = merged[key]
            merged[key] = (old_name, f"{old}; {val}" if key == "cookie" else val)
        else:
            merged[key] = (name, val)
    if json_flag:
        for name, val in (("Content-Type", "application/json"), ("Accept", "application/json")):
            merged.setdefault(name.lower(), (name, val))

    if head:
        verb = "HEAD"
    elif method:
        verb = method
    else:
        verb = "POST" if data and not get_flag else "GET"
    if verb not in METHODS:
        raise CurlError(f"method {verb} not supported")

    body = None
    if data:
        joined = "&".join(v for _, v in data)
        if get_flag:
            if joined:
                url += ("&" if "?" in url else "?") + joined
        elif verb not in ("GET", "HEAD") and joined.strip():
            try:
                body = json.loads(joined)
            except ValueError:
                raise CurlError("the body is not JSON — form and text bodies aren't supported") from None
        elif joined.strip() and verb in ("GET", "HEAD"):
            warn(f"body ignored for {verb}")
    if body is not None and "content-type" not in merged:
        merged["content-type"] = ("Content-Type", "application/json")
        warn("Content-Type: application/json added")

    used: dict[str, str] = {}
    orig_secret = mapper.secret

    def secret(value: str) -> str:
        ref = orig_secret(value)
        used[ref[2:-1]] = value
        return ref
    mapper.secret = secret  # type: ignore[method-assign]

    out_headers: dict[str, str] = {}
    for name, val in merged.values():
        if SECRET_NAME.search(name) and "{{" not in val and "${" not in val:
            val = mapper.secret(val)
        out_headers[name] = val
    url = hide_query_secrets(url, mapper)

    if base_url:
        b = base_url.rstrip("/")
        if url.startswith(b) and url[len(b):len(b) + 1] in ("", "/", "?", "#"):
            rest = url[len(b):]
            url = rest if rest.startswith("/") else "/" + rest

    api: dict = {"name": _name_from_url(url, set(existing_names)),
                 "method": verb, "url": url}
    if out_headers:
        api["headers"] = out_headers
    if body is not None:
        api["body"] = body
    return CurlImport(api=api, variables=used, warnings=warnings)
