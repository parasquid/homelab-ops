#!/usr/bin/python3
"""Read-only, local Markdown renderer for an Obsidian vault."""

from __future__ import annotations

import argparse
import html
import http.server
import os
import re
import socket
import socketserver
import stat
import urllib.parse


MAX_NOTE_BYTES = 1_000_000
MAX_INDEX_NOTES = 5_000
MAX_INDEX_DEPTH = 64
SENSITIVE_WORDS = {
    "config", "configuration", "credential", "credentials", "secret", "secrets",
    "password", "passwords", "passphrase", "token", "tokens", "key", "keys",
    "auth", "authentication", "private", "apikey", "accesskey", "privatekey",
}
SENSITIVE_PAIRS = {
    ("api", "key"), ("access", "key"), ("private", "key"), ("ssh", "key"),
    ("recovery", "key"), ("encryption", "key"), ("pass", "phrase"),
}
BAD_PERCENT = re.compile(r"%(?![0-9a-fA-F]{2})")
ENCODED_SEPARATOR = re.compile(r"%(?:2f|5c)", re.IGNORECASE)


class RequestError(Exception):
    """The request is outside the exposed Markdown view."""


def safe_component(name: str) -> bool:
    if not name or name in {".", ".."} or name.startswith(".") or "\\" in name:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in name):
        return False
    words = re.findall(r"[a-z0-9]+", name.casefold())
    return not any(word in SENSITIVE_WORDS for word in words) and not any(
        tuple(words[index : index + 2]) in SENSITIVE_PAIRS for index in range(len(words) - 1)
    )


def decode_request_path(raw_path: str) -> str:
    """Return a validated decoded absolute path, rejecting ambiguous encodings."""
    if not raw_path.startswith("/") or raw_path.startswith("//") or BAD_PERCENT.search(raw_path) or ENCODED_SEPARATOR.search(raw_path):
        raise RequestError
    try:
        path = urllib.parse.unquote_to_bytes(raw_path).decode("utf-8", "strict")
    except UnicodeError as exc:
        raise RequestError from exc
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path) or "\\" in path:
        raise RequestError
    return path


def request_components(raw_target: str) -> tuple[str, ...] | None:
    """Validate a target and return note components, or None for the index."""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_target):
        raise RequestError
    split = urllib.parse.urlsplit(raw_target)
    if split.query or split.fragment or split.scheme or split.netloc:
        raise RequestError
    path = decode_request_path(split.path)
    if path == "/":
        return None
    pieces = path[1:].split("/")
    if not pieces or any(not safe_component(part) for part in pieces):
        raise RequestError
    if not pieces[-1].endswith(".md"):
        raise RequestError
    return tuple(pieces)


def _open_directory(parent_fd: int, name: str) -> int:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    return os.open(name, flags, dir_fd=parent_fd)


def _open_root(root: str) -> int:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    return os.open(root, flags)


def read_note(root: str, components: tuple[str, ...]) -> bytes:
    if not components or any(not safe_component(part) for part in components) or not components[-1].endswith(".md"):
        raise RequestError
    current = _open_root(root)
    try:
        for component in components[:-1]:
            next_fd = _open_directory(current, component)
            os.close(current)
            current = next_fd
        return read_note_from_fd(current, components[-1])
    finally:
        os.close(current)


def _walk_notes(directory_fd: int, prefix: tuple[str, ...], found: list[tuple[str, ...]]) -> None:
    if len(found) >= MAX_INDEX_NOTES or len(prefix) >= MAX_INDEX_DEPTH:
        return
    try:
        entries = list(os.scandir(directory_fd))
    except OSError:
        return
    for entry in sorted(entries, key=lambda item: item.name.casefold()):
        name = entry.name
        if not safe_component(name):
            continue
        try:
            if entry.is_dir(follow_symlinks=False):
                sub_fd = _open_directory(directory_fd, name)
                try:
                    _walk_notes(sub_fd, prefix + (name,), found)
                finally:
                    os.close(sub_fd)
            elif name.endswith(".md") and entry.is_file(follow_symlinks=False):
                # Confirm the final component still resolves to a regular, non-symlink file.
                read_note_from_fd(directory_fd, name)
                found.append(prefix + (name,))
                if len(found) >= MAX_INDEX_NOTES:
                    return
        except (OSError, RequestError):
            continue


CREDENTIAL = re.compile(
    rb"-----BEGIN [^\r\n]*PRIVATE KEY-----|"
    rb"\b(?:password|passwd|passphrase|api[_-]?key|access[_-]?token|secret|client_secret|authorization)"
    rb"[\x22\x27]?[ \t]*[:=][ \t]*\S+|"
    rb"^(?:password|api[_-]?key|access[_-]?token|secret)[ \t]+\S{6,}|"
    rb"\b(?:gh[pousr]_|github_pat_|sk-|AKIA)[A-Za-z0-9_-]{16,}",
    re.I | re.M,
)


def read_note_from_fd(directory_fd: int, name: str) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    note_fd = os.open(name, flags, dir_fd=directory_fd)
    try:
        info = os.fstat(note_fd)
        if info.st_nlink != 1 or not stat.S_ISREG(info.st_mode) or info.st_size > MAX_NOTE_BYTES:
            raise RequestError
        chunks = bytearray()
        while len(chunks) <= MAX_NOTE_BYTES:
            block = os.read(note_fd, min(65536, MAX_NOTE_BYTES + 1 - len(chunks)))
            if not block:
                break
            chunks.extend(block)
        if len(chunks) > MAX_NOTE_BYTES or CREDENTIAL.search(chunks):
            raise RequestError
        return bytes(chunks)
    finally:
        os.close(note_fd)


def list_notes(root: str) -> list[tuple[str, ...]]:
    root_fd = _open_root(root)
    try:
        found: list[tuple[str, ...]] = []
        _walk_notes(root_fd, (), found)
        return sorted(found, key=lambda path: "/".join(path).casefold())
    finally:
        os.close(root_fd)


def _link_is_safe(href: str) -> bool:
    if not href or any(ord(ch) < 0x20 for ch in href) or "\\" in href or BAD_PERCENT.search(href) or ENCODED_SEPARATOR.search(href):
        return False
    parsed = urllib.parse.urlsplit(href)
    if parsed.scheme or parsed.netloc or parsed.query or href.startswith("//"):
        return False
    if not parsed.path:
        return href.startswith("#")
    try:
        path = urllib.parse.unquote_to_bytes(parsed.path).decode("utf-8", "strict")
    except UnicodeError:
        return False
    if path.startswith("/") or "%" in path and BAD_PERCENT.search(path):
        return False
    pieces = path.split("/")
    if any(not safe_component(part) for part in pieces) or not pieces[-1].endswith(".md"):
        return False
    return True


def _markdown_renderer():
    # Debian's python3-markdown-it provides this module. Import lazily so the
    # path and filesystem checks remain testable without the runtime package.
    from markdown_it import MarkdownIt

    return MarkdownIt("commonmark", {"html": False, "linkify": False}).enable("table")


def _sanitize_tokens(tokens) -> None:
    for token in tokens:
        if token.children:
            _sanitize_tokens(token.children)
        if token.type == "image":
            token.type = "text"
            token.tag = ""
            token.nesting = 0
            token.content = token.attrGet("alt") or token.content
            token.attrs = None
            token.children = None
        elif token.type == "link_open":
            href = token.attrGet("href") or ""
            if not _link_is_safe(href):
                token.attrSet("href", "#")
                token.attrSet("aria-disabled", "true")
            else:
                token.attrSet("rel", "nofollow noopener noreferrer")


def render_markdown(source: str, fallback_title: str | None = None) -> str:
    md = _markdown_renderer()
    tokens = md.parse(source)
    has_h1 = any(token.type == "heading_open" and token.tag == "h1" for token in tokens)
    _sanitize_tokens(tokens)
    body = md.renderer.render(tokens, md.options, {})
    if fallback_title and not has_h1:
        body = "<h1>" + html.escape(fallback_title) + "</h1>" + body
    return body


def _page(title: str, body: str, status: int = 200) -> tuple[int, bytes]:
    document = (
        "<!doctype html><html><head><meta charset=\"utf-8\"><meta name=\"viewport\" "
        "content=\"width=device-width, initial-scale=1\"><title>"
        + html.escape(title)
        + "</title><style>body{font:1rem/1.55 system-ui,sans-serif;max-width:72rem;margin:2rem auto;padding:0 1rem}"
        "h1,h2,h3,h4{overflow-wrap:anywhere}pre{overflow:auto}table{display:block;max-width:100%;overflow-x:auto;white-space:nowrap;border-collapse:collapse}"
        "th,td{border:1px solid;padding:.35rem .6rem}"
        "a[aria-disabled=true]{color:inherit;text-decoration:none}</style></head><body><main>"
        + body
        + "</main></body></html>"
    )
    return status, document.encode("utf-8")


def index_page(root: str) -> tuple[int, bytes]:
    rows = []
    for path in list_notes(root):
        rel = "/".join(path)
        url = "./" + "/".join(urllib.parse.quote(part, safe="-._~") for part in path)
        rows.append(f'<li><a href="{html.escape(url, quote=True)}">{html.escape(rel)}</a></li>')
    return _page("Obsidian notes", "<h1>Notes</h1><ul>" + "".join(rows) + "</ul>")


class ReaderHandler(http.server.BaseHTTPRequestHandler):
    server_version = ""
    sys_version = ""

    def log_message(self, _format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        self._serve(head=False)

    def do_HEAD(self) -> None:
        self._serve(head=True)

    def do_POST(self) -> None:
        self._reply(405, b"", "text/plain; charset=utf-8")

    def do_PUT(self) -> None:
        self._reply(405, b"", "text/plain; charset=utf-8")

    def do_PATCH(self) -> None:
        self._reply(405, b"", "text/plain; charset=utf-8")

    def do_DELETE(self) -> None:
        self._reply(405, b"", "text/plain; charset=utf-8")

    def do_OPTIONS(self) -> None:
        self._reply(405, b"", "text/plain; charset=utf-8")

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self._reply(405 if code == 501 else code, b"", "text/plain; charset=utf-8")

    def _serve(self, head: bool) -> None:
        try:
            components = request_components(self.path)
            if components is None:
                status, body = index_page(self.server.vault_root)  # type: ignore[attr-defined]
            else:
                data = read_note(self.server.vault_root, components)  # type: ignore[attr-defined]
                source = data.decode("utf-8", "replace")
                title = "/".join(components)
                status, body = _page(title, render_markdown(source, title))
        except RequestError:
            status, body = _page("Not found", "<h1>Not found</h1>", 404)
        except (FileNotFoundError, NotADirectoryError, PermissionError, OSError):
            status, body = _page("Not found", "<h1>Not found</h1>", 404)
        except Exception:
            status, body = _page("Unavailable", "<h1>Unavailable</h1>", 500)
        self._reply(status, body, "text/html; charset=utf-8", head=head)

    def _reply(self, status: int, body: bytes, content_type: str, head: bool = False) -> None:
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; img-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        if not head and body:
            self.wfile.write(body)


class UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, socket_path: str, vault_root: str):
        self.vault_root = vault_root
        super().__init__(socket_path, ReaderHandler)
        self.server_name = "localhost"
        self.server_port = 0

    def handle_error(self, request, client_address) -> None:
        # Request content and connection failures must not be copied to logs.
        return


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", default="/srv/obsidian/vault")
    parser.add_argument("--socket", default="/run/obsidian-reader/reader.sock")
    args = parser.parse_args()
    os.umask(0o007)
    try:
        info = os.lstat(args.socket)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
            raise SystemExit("refusing to replace an unrelated socket path")
        os.unlink(args.socket)
    server = UnixHTTPServer(args.socket, args.vault)
    os.chmod(args.socket, 0o660)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        try:
            os.unlink(args.socket)
        except FileNotFoundError:
            pass


if __name__ == "__main__":
    main()
