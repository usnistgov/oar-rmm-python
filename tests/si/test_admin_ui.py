import re
from pathlib import Path

from fastapi.testclient import TestClient
from pydantic import SecretStr
from unittest.mock import patch

from app.main import app
from app.routers.admin_ui import UI_DIR
from app.si import admin_auth
from tests.si.helpers import ADMIN_KEY, SITestCase

UI_PATHS = ["/admin/ui/", "/admin/ui/app.js", "/admin/ui/app.css",
            "/admin/ui", "/admin/app.js", "/admin/app.css"]


class UICase(SITestCase):
    def setUp(self):
        super().setUp()
        self.use_settings(ADMIN_KEYS=SecretStr("alice=%s" % admin_auth.hash_key(ADMIN_KEY)), ADMIN_ALLOWED_CIDRS="")
        self.client = TestClient(app)


class TestGating(UICase):
    def test_served_when_keys_configured(self):
        for path in UI_PATHS:
            self.assertEqual(self.client.get(path).status_code, 200, path)

    def test_404_when_no_keys_configured(self):
        self.use_settings(ADMIN_KEYS=SecretStr(""))
        for path in UI_PATHS:
            self.assertEqual(self.client.get(path, follow_redirects=False).status_code, 404, path)

    def test_ip_allow_list_applies(self):
        self.use_settings(ADMIN_ALLOWED_CIDRS="10.0.0.0/8")
        for path in UI_PATHS:
            self.assertEqual(self.client.get(path).status_code, 404, path)
        with patch("app.si.admin_auth.clientip.client_ip", return_value="10.2.3.4"):
            self.assertEqual(self.client.get("/admin/ui/").status_code, 200)

    def test_only_listed_files_are_served(self):
        for path in ("/admin/ui/secret.txt", "/admin/ui/../config.py", "/admin/ui/..%2fconfig.py",
                     "/admin/ui/index.html", "/admin/ui/%2e%2e/%2e%2e/.env", "/admin/ui/app.js.map"):
            self.assertEqual(self.client.get(path).status_code, 404, path)

    def test_bare_path_serves_page_without_redirect(self):
        # A redirect to "ui/" loops behind proxies that strip trailing slashes.
        res = self.client.get("/admin/ui", follow_redirects=False)
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.headers["content-type"].startswith("text/html"))

    def test_shell_grants_no_data_access(self):
        self.client.get("/admin/ui/")
        self.assertEqual(self.client.get("/admin/status").status_code, 401)
        self.assertEqual(self.client.get("/admin/logs").status_code, 401)

    def test_absent_from_openapi(self):
        self.assertNotIn("/admin", self.client.get("/openapi.json").text)


class TestHeaders(UICase):
    def test_security_headers_on_every_file(self):
        for path in UI_PATHS:
            res = self.client.get(path)
            csp = res.headers["content-security-policy"]
            self.assertIn("default-src 'none'", csp)
            self.assertIn("script-src 'self'", csp)
            self.assertIn("frame-ancestors 'none'", csp)
            self.assertNotIn("unsafe-inline", csp)
            self.assertNotIn("unsafe-eval", csp)
            self.assertEqual(res.headers["cache-control"], "no-store")
            self.assertEqual(res.headers["x-frame-options"], "DENY")
            self.assertEqual(res.headers["x-content-type-options"], "nosniff")
            self.assertEqual(res.headers["referrer-policy"], "no-referrer")

    def test_content_types(self):
        self.assertTrue(self.client.get("/admin/ui/").headers["content-type"].startswith("text/html"))
        self.assertTrue(self.client.get("/admin/ui/app.js").headers["content-type"].startswith("text/javascript"))
        self.assertTrue(self.client.get("/admin/ui/app.css").headers["content-type"].startswith("text/css"))


class TestStaticSources(SITestCase):
    """Guards against regressions that would weaken the CSP or the key handling."""

    def read(self, name):
        return (UI_DIR / name).read_text(encoding="utf-8")

    def test_html_has_no_inline_code_or_external_resources(self):
        html = self.read("index.html")
        self.assertNotRegex(html, r"<script(?![^>]*\bsrc=)")
        self.assertNotRegex(html, r"<style")
        self.assertNotRegex(html, r"\sstyle=")
        self.assertNotRegex(html, r"\son[a-z]+=")
        self.assertNotRegex(html, r"https?://")

    def test_js_never_builds_html_or_evals(self):
        js = self.read("app.js")
        for token in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(",
                      "new Function", "srcdoc", "javascript:", "importScripts"):
            self.assertNotIn(token, js, token)
        self.assertNotRegex(js, r"setTimeout\(\s*[\"']")
        self.assertNotRegex(js.replace("http://www.w3.org/2000/svg", ""), r"https?://")

    def test_key_is_never_persisted(self):
        js = self.read("app.js")
        for token in ("localStorage", "sessionStorage", "document.cookie", "indexedDB", "history.pushState", "location.hash"):
            self.assertNotIn(token, js, token)
        self.assertIn('credentials: "omit"', js)
        self.assertIn('referrerPolicy: "no-referrer"', js)

    def test_css_is_flat(self):
        css = self.read("app.css")
        for token in ("gradient", "box-shadow", "text-shadow", "filter:", "@import", "url("):
            self.assertNotIn(token, css, token)
        # Only status indicators may use colour: every hex colour must be one of the whitelisted ones.
        colours = set(re.findall(r"#[0-9a-fA-F]{3,8}\b", css))
        self.assertTrue(colours <= {"#fff", "#000", "#34c759", "#ff3b30", "#ff9f0a", "#30d158", "#ff453a"}, colours)
