# /// script
# requires-python = ">=3.11"
# dependencies = ["playwright==1.65.3"]
# ///
"""Read-only Chromium checks against synthetic HTML fulfilled by Playwright."""

from contextlib import contextmanager
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(os.path.abspath(__file__)).parents[1] / "scripts"))
import vw

LOGIN = "https://login.example.test/login"
FRAME = "https://login.example.test/frame"
OUTSIDE = "https://outside.example.test/frame"
SELECTORS = ("#login", "#user", "#password", "#submit")
FORM = """<form id="login" action="/session" method="post">
  <input id="user">
  <input id="password" type="password">
  <button id="submit" type="submit">Continue</button>
</form>"""


@contextmanager
def _fixture_browser():
    vw.scrub_playwright_debug_environment(os.environ)
    from playwright.sync_api import sync_playwright

    with sync_playwright() as driver:
        browser = driver.chromium.launch(headless=True, args=["--mute-audio"], env=dict(os.environ))
        try:
            yield browser
        finally:
            browser.close()


class BrowserBoundaryTests(unittest.TestCase):
    def test_debug_environment_is_scrubbed_at_import_start_and_launch(self):
        debug = {
            "DEBUG": "dummy",
            "DEBUGP": "dummy",
            "PWDEBUG": "dummy",
            "PW_DEBUG": "dummy",
            "PW_DEBUG_TEST": "dummy",
            "NODE_DEBUG": "dummy",
            "NODE_DEBUG_NATIVE": "dummy",
            "NODE_OPTIONS": "dummy",
            "SSLKEYLOGFILE": "/unused/dummy-keylog",
        }
        driver = mock.MagicMock()
        manager = mock.MagicMock()
        import_observations = []
        start_observations = []
        real_import = __import__

        def observe():
            return {key for key in debug if key in os.environ}

        def fake_import(name, *args, **kwargs):
            if name == "playwright.sync_api":
                import_observations.append(observe())
                return SimpleNamespace(sync_playwright=lambda: manager)
            return real_import(name, *args, **kwargs)

        def start():
            start_observations.append(observe())
            return driver

        manager.__enter__.side_effect = start
        with mock.patch.dict(os.environ, {**debug, "FIXTURE_SENTINEL": "keep"}), \
             mock.patch("builtins.__import__", side_effect=fake_import):
            with _fixture_browser():
                pass
        self.assertEqual(import_observations, [set()])
        self.assertEqual(start_observations, [set()])
        launch_kwargs = driver.chromium.launch.call_args.kwargs
        self.assertTrue(launch_kwargs["headless"])
        self.assertFalse(debug.keys() & launch_kwargs["env"].keys())
        self.assertEqual(launch_kwargs["env"]["FIXTURE_SENTINEL"], "keep")

    def test_untrusted_urls_and_inspection_failure_fail_closed(self):
        for page_url, frame_url in ((OUTSIDE, FRAME), (LOGIN, OUTSIDE)):
            with self.subTest(page_url=page_url, frame_url=frame_url):
                evaluate = mock.Mock(return_value=True)
                self.assertFalse(vw.login_form_matches(
                    login_url=LOGIN, page_url=page_url, frame_url=frame_url,
                    selectors=SELECTORS, evaluate=evaluate,
                ))
                evaluate.assert_not_called()
        self.assertFalse(vw.login_form_matches(
            login_url=LOGIN, page_url=LOGIN, frame_url=LOGIN, selectors=SELECTORS,
            evaluate=mock.Mock(side_effect=RuntimeError("DUMMY-PRIVATE-DOM")),
        ))


@unittest.skipUnless(os.environ.get("DOTFILES_FIXTURE_BROWSER") == "1", "opt in to isolated Chromium")
class ChromiumFixtureTests(unittest.TestCase):
    def test_effective_form_destination_method_and_ownership(self):
        cases = (
            ("ordinary POST", FORM, True),
            ("image submit", FORM.replace('<button id="submit" type="submit">Continue</button>', '<input id="submit" type="image">'), True),
            ("clobbering names", FORM.replace("<input id=\"user\">", """
                <input id="user" name="action"><input name="method"><input name="getAttribute">
            """), True),
            ("default action", FORM.replace(' action="/session"', ""), True),
            ("default action with cross-origin base", f'<base href="{OUTSIDE}">' + FORM.replace(
                ' action="/session"', "",
            ), True),
            ("empty submit action with cross-origin base", f'<base href="{OUTSIDE}">' + FORM.replace(
                'id="submit"', 'id="submit" formaction=""',
            ), True),
            ("same-origin base", '<base href="/path/">' + FORM.replace('"/session"', '"session"'), True),
            ("cross-origin base", f'<base href="{OUTSIDE}">' + FORM, False),
            ("submit override wins", FORM.replace('method="post"', 'method="get"').replace(
                'id="submit"', 'id="submit" formaction="/override" formmethod="POST"',
            ), True),
            ("cross-origin submit override", FORM.replace('id="submit"', f'id="submit" formaction="{OUTSIDE}"'), False),
            ("GET submit override", FORM.replace('id="submit"', 'id="submit" formmethod="get"'), False),
            ("implicit GET", FORM.replace(' method="post"', ""), False),
            ("HTTP action", FORM.replace('"/session"', '"http://login.example.test/session"'), False),
            ("non-HTTPS blob action", FORM.replace('"/session"', '"blob:https://login.example.test/id"'), False),
            ("different port", FORM.replace('"/session"', '"https://login.example.test:444/session"'), False),
            ("another form owner", '<form id="other"></form>' + FORM.replace(
                'id="password"', 'id="password" form="other"',
            ), False),
            ("duplicate username", FORM.replace('<input id="user">', '<input id="user"><input id="user">'), False),
        )
        fixtures = {}
        requests = []

        def route_fixture(route):
            request = (route.request.method, route.request.url)
            requests.append(request)
            if request[0] != "GET" or request[1] not in fixtures:
                route.abort()
                return
            route.fulfill(
                content_type="text/html", body=fixtures[request[1]],
                headers={"Content-Security-Policy": "default-src 'none'; frame-src https:"},
            )

        with mock.patch.dict(os.environ), _fixture_browser() as browser:
            context = browser.new_context(service_workers="block")
            context.route("**/*", route_fixture)
            page = context.new_page()
            for label, markup, accepted in cases:
                with self.subTest(label=label):
                    requests.clear()
                    fixtures[LOGIN] = markup
                    page.goto(LOGIN, timeout=5_000)
                    self.assertEqual(vw.login_form_matches(
                        login_url=LOGIN, page_url=page.url, frame_url=page.main_frame.url,
                        selectors=SELECTORS, evaluate=page.main_frame.evaluate,
                    ), accepted)
                    self.assertEqual(requests, [("GET", LOGIN)])

            fixtures[LOGIN] = FORM.replace(
                '<button id="submit" type="submit">Continue</button>', '<input id="submit" type="image">',
            )
            page.goto(LOGIN, timeout=5_000)
            with page.expect_request("https://login.example.test/session", timeout=5_000) as submitted:
                self.assertTrue(page.evaluate(vw.FILL_LOGIN_FORM, {
                    "origin": "https://login.example.test", "url": LOGIN, "selectors": SELECTORS,
                    "username": "demo", "password": "synthetic",
                }))
            self.assertEqual(submitted.value.method, "POST")
            page.close()
            page = context.new_page()

            for frame_url, sandbox, accepted in ((FRAME, "", True), (OUTSIDE, "", False), (FRAME, "sandbox", False)):
                with self.subTest(frame_url=frame_url, sandbox=sandbox):
                    requests.clear()
                    fixtures[LOGIN] = f'<iframe src="{frame_url}" {sandbox}></iframe>'
                    fixtures[frame_url] = FORM
                    page.goto(LOGIN, timeout=5_000)
                    frame, = page.main_frame.child_frames
                    self.assertEqual(vw.login_form_matches(
                        login_url=LOGIN, page_url=page.url, frame_url=frame.url,
                        selectors=SELECTORS, evaluate=frame.evaluate,
                    ), accepted)
                    self.assertEqual(requests, [("GET", LOGIN), ("GET", frame_url)])
            context.close()


if __name__ == "__main__":
    unittest.main()
