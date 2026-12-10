"""Browser helpers against fake DrissionPage pages (no Chrome needed).

The real thing can only be checked live; these pin down the decisions:
what counts as "still on a check page", and how login errors are classified.
"""

import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from cf_tool.codeforces import browser
from cf_tool.errors import BrowserUnavailable, CFError, LoginRejected, NotLoggedInError

FIXTURES = Path(__file__).parent / "fixtures"
PROBLEM = (FIXTURES / "problem_4a.html").read_text()
CHALLENGE = (FIXTURES / "challenge_enter.html").read_text()


class FakePage:
    def __init__(self, htmls, url="https://codeforces.com/contest/4/problem/A", js=None):
        self._htmls = list(htmls)
        self.url = url
        self.js = js or {}
        self.visited = []

    @property
    def html(self):
        return self._htmls.pop(0) if len(self._htmls) > 1 else self._htmls[0]

    def get(self, url):
        self.visited.append(url)

    def run_js(self, script):
        for key, value in self.js.items():
            if key in script:
                return value
        return None


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(browser, "_POLL", 0)


def deadline(seconds=1.0):
    return browser.time.monotonic() + seconds


def test_normal_page_with_bot_script_counts_as_passed():
    # the page carries /cdn-cgi/challenge-platform/... (Cloudflare's bot
    # script); this used to keep the browser waiting until its timeout
    page = FakePage([PROBLEM])
    browser._goto(page, page.url, deadline())  # returns at once instead of raising


def test_goto_waits_out_the_interstitial():
    page = FakePage([CHALLENGE, CHALLENGE, PROBLEM])
    browser._goto(page, page.url, deadline())
    assert page.visited == [page.url]


def test_goto_times_out_on_an_endless_challenge():
    page = FakePage([CHALLENGE])
    with pytest.raises(CFError, match="not passed in time"):
        browser._goto(page, page.url, deadline(0.05))


def test_a_missing_login_form_says_where_the_browser_stopped():
    check = (FIXTURES / "browser_check_enter.html").read_text()
    page = FakePage([check], url="https://codeforces.com/enter")
    with pytest.raises(CFError, match="still on Codeforces' browser check at /enter"):
        browser._login_form(page, page.url, deadline(0.05))


def test_a_browser_left_running_is_ended():
    # NOTE: a "browser" that ignores quit, with a child process of its own
    script = (
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "time.sleep(60)\n"
    )
    chrome = subprocess.Popen([sys.executable, "-c", script])
    until = time.monotonic() + 10
    while not psutil.Process(chrome.pid).children() and time.monotonic() < until:
        time.sleep(0.05)
    child = psutil.Process(chrome.pid).children()[0]

    class Stuck:
        process_id = chrome.pid

        def quit(self):
            pass

    browser._close(Stuck())
    assert chrome.wait(timeout=10) is not None
    assert psutil.wait_procs([child], timeout=10)[1] == []  # NOTE: none left running


def test_goto_retries_once_after_a_bounce_home():
    page = FakePage([PROBLEM], url="https://codeforces.com/")
    browser._goto(page, "https://codeforces.com/contest/4", deadline())
    assert page.visited == ["https://codeforces.com/contest/4"] * 2


def test_wrong_password_is_rejected_not_escalated():
    page = FakePage(
        ["<form>"], js={"querySelectorAll('.error')": ["Invalid handle/email or password"]}
    )
    with pytest.raises(LoginRejected, match="Invalid handle"):
        browser._login_result(page, deadline())


def test_captcha_complaint_escalates():
    page = FakePage(["<form>"], js={"querySelectorAll('.error')": ["Please verify you are human"]})
    with pytest.raises(CFError) as caught:
        browser._login_result(page, deadline())
    assert not isinstance(caught.value, LoginRejected)


def test_launch_failure_is_browser_unavailable(monkeypatch):
    import DrissionPage

    def broken(*args, **kwargs):
        raise RuntimeError("The browser connection fails.\nTip: ...")

    monkeypatch.setattr(DrissionPage, "ChromiumPage", broken)
    with pytest.raises(BrowserUnavailable, match="cannot start Chrome"):
        browser._launch(headless=True, proxy="")


def test_launch_uses_the_chrome_it_found(monkeypatch):
    # macOS has no "chrome" command, DrissionPage's default
    import DrissionPage

    found = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    launched = []
    monkeypatch.setattr(browser, "find_chrome", lambda: found)
    monkeypatch.setattr(DrissionPage, "ChromiumPage", lambda opts: launched.append(opts))
    browser._launch(headless=False, proxy="")
    assert launched[0].browser_path == found


class SubmitPage(FakePage):
    """The submit form in a browser: Turnstile fills its token after a while."""

    def __init__(self, handle='var handle = "tourist";', token_after=2):
        super().__init__([f"<script>{handle}</script><div class=cf-turnstile></div>"])
        self.cdp = []
        self.token_after = token_after

    def run_cdp(self, method, **params):
        self.cdp.append((method, params))

    def run_js(self, script):
        if "turnstileToken" in script:
            self.token_after -= 1
            return "tok" if self.token_after <= 0 else ""
        return "Mozilla/5.0" if "userAgent" in script else None

    def cookies(self, all_info=False):
        return [{"name": "cf_clearance", "value": "new", "domain": ".codeforces.com"}]

    def quit(self):
        pass


SESSION_COOKIES = [
    {
        "name": "JSESSIONID",
        "value": "s",
        "domain": "codeforces.com",
        "path": "/",
        "secure": False,
        "expires": None,
    },
    {
        "name": "X-User-Sha1",
        "value": "",
        "domain": ".codeforces.com",
        "path": "/",
        "secure": True,
        "expires": 1900000000,
    },
]


def test_submit_token_logs_the_browser_in_and_waits_for_the_token(monkeypatch):
    page = SubmitPage()
    monkeypatch.setattr(browser, "_launch", lambda headless, proxy: page)
    url = "https://codeforces.com/contest/4/submit"
    token, session = browser.submit_token(url, SESSION_COOKIES, headless=True)
    assert token == "tok" and page.visited == [url]
    assert session.cookies[0]["value"] == "new" and session.user_agent == "Mozilla/5.0"
    ((method, params),) = page.cdp
    assert method == "Network.setCookies"
    assert params["cookies"] == [
        {
            "name": "JSESSIONID",
            "value": "s",
            "secure": False,
            "domain": "codeforces.com",
            "path": "/",
        },
        {
            "name": "X-User-Sha1",
            "value": "",
            "secure": True,
            "domain": ".codeforces.com",
            "path": "/",
            "expires": 1900000000,
        },
    ]


def test_submit_token_refuses_a_logged_out_page(monkeypatch):
    monkeypatch.setattr(browser, "_launch", lambda headless, proxy: SubmitPage(handle=""))
    with pytest.raises(NotLoggedInError, match="didn't take this session's login"):
        browser.submit_token("https://codeforces.com/contest/4/submit", [], headless=True)


def test_submit_token_gives_up_in_time(monkeypatch):
    monkeypatch.setattr(browser, "_launch", lambda headless, proxy: SubmitPage(token_after=10**9))
    monkeypatch.setitem(browser.TIMEOUT, True, 0.05)
    with pytest.raises(CFError, match="anti-bot check .* not passed in time"):
        browser.submit_token("https://codeforces.com/contest/4/submit", [], headless=True)


def test_driver_errors_become_browser_errors(monkeypatch):
    class Page:
        def quit(self):
            pass

    monkeypatch.setattr(browser, "_launch", lambda headless, proxy: Page())

    def action(page):
        raise KeyError("boom")

    with pytest.raises(browser.BrowserError, match="KeyError"):
        browser._run(True, "", action)
