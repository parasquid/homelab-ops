import os
import http.client
import socket
from unittest import mock
import tempfile
import threading
import unittest
from html.parser import HTMLParser
from urllib.parse import urljoin

import renderer


class RequestPathTests(unittest.TestCase):
    def test_only_markdown_and_index_are_routable(self):
        self.assertIsNone(renderer.request_components("/"))
        self.assertEqual(("folder", "note.md"), renderer.request_components("/folder/note.md"))
        for path in ("/image.png", "/.obsidian/app.json", "/folder/../secret.md", "/%2fetc/passwd.md", "/?token=x", "/note\t.md"):
            with self.subTest(path=path), self.assertRaises(renderer.RequestError):
                renderer.request_components(path)

    def test_credentials_and_configuration_names_are_hidden(self):
        for path in (("credentials.md",), ("folder", "api-token.md"), ("My API Key.md",), ("pass phrase.md",), ("config", "notes.md"), (".private", "note.md")):
            with self.subTest(path=path), self.assertRaises(renderer.RequestError):
                renderer.read_note("/vault", path)


class SafeFilesystemTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        os.mkdir(os.path.join(self.root, "folder"))
        with open(os.path.join(self.root, "folder", "note.md"), "w", encoding="utf-8") as note:
            note.write("# hello")
        with open(os.path.join(self.root, "visible.md"), "w", encoding="utf-8") as note:
            note.write("visible")
        with open(os.path.join(self.root, "credentials.md"), "w", encoding="utf-8") as note:
            note.write("private")
        os.symlink("visible.md", os.path.join(self.root, "alias.md"))
        os.symlink("/etc/passwd", os.path.join(self.root, "outside.md"))
        os.symlink("/", os.path.join(self.root, "linked-dir"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_sensitive_body_hidden(self):
        with open(os.path.join(self.root, "ordinary.md"), "w") as f:
            f.write("password: synthetic-example")
        with self.assertRaises(renderer.RequestError):
            renderer.read_note(self.root, ("ordinary.md",))
        self.assertNotIn(("ordinary.md",), renderer.list_notes(self.root))

    def test_openat_reads_notes_but_rejects_symlinks(self):
        self.assertEqual(b"# hello", renderer.read_note(self.root, ("folder", "note.md")))
        for path in (("alias.md",), ("outside.md",), ("linked-dir", "etc", "passwd.md")):
            with self.subTest(path=path), self.assertRaises(OSError):
                renderer.read_note(self.root, path)

    def test_index_omits_hidden_credentials_and_symlinks(self):
        self.assertEqual([("folder", "note.md"), ("visible.md",)], renderer.list_notes(self.root))


class IndexLinkTests(unittest.TestCase):
    def test_index_links_are_relative_under_root_and_home_mount(self):
        class LinkParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.hrefs = []

            def handle_starttag(self, tag, attrs):
                if tag == "a":
                    self.hrefs.append(dict(attrs)["href"])

        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "nested folder"))
            with open(os.path.join(root, "nested folder", "Nested note.md"), "w", encoding="utf-8") as note:
                note.write("nested")
            with open(os.path.join(root, "Top level.md"), "w", encoding="utf-8") as note:
                note.write("top")

            _, body = renderer.index_page(root)
            parser = LinkParser()
            parser.feed(body.decode("utf-8"))
            expected_hrefs = ["./nested%20folder/Nested%20note.md", "./Top%20level.md"]

            for base_url in ("https://reader.invalid/", "https://reader.invalid/home/"):
                with self.subTest(base_url=base_url):
                    self.assertEqual(expected_hrefs, parser.hrefs)
                    self.assertTrue(all(href.startswith("./") for href in parser.hrefs))
                    expected_urls = [urljoin(base_url, href) for href in expected_hrefs]
                    self.assertEqual(expected_urls, [urljoin(base_url, href) for href in parser.hrefs])


class LinkPolicyTests(unittest.TestCase):
    def test_only_local_markdown_and_fragments_are_allowed(self):
        for href in ("note.md", "folder/note.md#section", "#section"):
            with self.subTest(href=href):
                self.assertTrue(renderer._link_is_safe(href))
        for href in ("https://example.invalid/", "//example.invalid/a.md", "javascript:alert(1)", "../secret.md", "credentials.md", "image.png", "data:text/html,x", "note%2fsecret.md"):
            with self.subTest(href=href):
                self.assertFalse(renderer._link_is_safe(href))

    def test_nested_inline_links_are_sanitized_and_images_are_removed(self):
        class Token:
            def __init__(self, token_type, attrs=None, children=None, content=""):
                self.type = token_type
                self.tag = ""
                self.nesting = 0
                self.attrs = attrs
                self.children = children
                self.content = content

            def attrGet(self, name):
                return (self.attrs or {}).get(name)

            def attrSet(self, name, value):
                if self.attrs is None:
                    self.attrs = {}
                self.attrs[name] = value

        external = Token("link_open", {"href": "https://example.invalid/"})
        local = Token("link_open", {"href": "note.md"})
        image = Token("image", {"src": "https://example.invalid/image.png", "alt": "diagram"})
        inline = Token("inline", children=[external, local, image])
        renderer._sanitize_tokens([inline])
        self.assertEqual("#", external.attrGet("href"))
        self.assertEqual("true", external.attrGet("aria-disabled"))
        self.assertEqual("nofollow noopener noreferrer", local.attrGet("rel"))
        self.assertEqual("text", image.type)
        self.assertEqual("diagram", image.content)
        self.assertIsNone(image.attrs)

    def test_markdown_h1_prevents_a_duplicate_filename_heading(self):
        class Token:
            type = "heading_open"
            tag = "h1"
            children = None

        class FakeRenderer:
            def render(self, tokens, options, env):
                return "<h1>Note title</h1>"

        class FakeMarkdown:
            options = {}
            renderer = FakeRenderer()

            def parse(self, source):
                return [Token()]

        with mock.patch.object(renderer, "_markdown_renderer", return_value=FakeMarkdown()):
            result = renderer.render_markdown("# Note title", "note.md")
        self.assertEqual("<h1>Note title</h1>", result)


class SocketHandlerTests(unittest.TestCase):
    def test_get_head_and_write_methods_use_read_only_http(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as runtime:
            with open(os.path.join(root, "note.md"), "w", encoding="utf-8") as note:
                note.write("note")
            path = os.path.join(runtime, "reader.sock")
            server = renderer.UnixHTTPServer(path, root)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            class UnixConnection(http.client.HTTPConnection):
                def connect(self):
                    self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    self.sock.connect(self.host)

            try:
                def request(method, target):
                    client = UnixConnection(path)
                    client.request(method, target)
                    response = client.getresponse()
                    body = response.read()
                    result = response.status, dict(response.getheaders()), body
                    client.close()
                    return result

                status, headers, body = request("GET", "/")
                self.assertEqual(200, status)
                self.assertIn(b"note.md", body)
                self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
                self.assertEqual("no-store", headers["Cache-Control"])
                class FakeRenderer:
                    def render(self, tokens, options, env):
                        return "<p>note body</p>"

                class FakeMarkdown:
                    options = {}
                    renderer = FakeRenderer()

                    def parse(self, source):
                        return []

                with mock.patch.object(renderer, "_markdown_renderer", return_value=FakeMarkdown()):
                    status, _, body = request("GET", "/note.md")
                self.assertEqual(200, status)
                self.assertIn(b"<h1>note.md</h1><p>note body</p>", body)
                status, _, body = request("HEAD", "/")
                self.assertEqual(200, status)
                self.assertEqual(b"", body)
                for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE"):
                    with self.subTest(method=method):
                        self.assertEqual(405, request(method, "/")[0])
            finally:
                server.shutdown()
                thread.join(timeout=2)
                server.server_close()


if __name__ == "__main__":
    unittest.main()
