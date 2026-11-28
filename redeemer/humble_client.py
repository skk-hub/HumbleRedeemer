"""Humble Bundle client backed by a dedicated browser session."""
import threading
import time

from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException

from .cookie_store import load_cookie_list, save_cookie_list
from .humble_library import HumbleLibrary, KEY_NAMESPACE

HUMBLE_ORIGIN = "https://www.humblebundle.com/"
HUMBLE_AUTH_ORIGIN = "https://auth.humblebundle.com/"
HUMBLE_KEYS_PAGE = "https://www.humblebundle.com/home/library"
COOKIE_FILE = ".humblecookies"

# The current Library serves a signed-in UserLibrary component. A signed-out
# request may return a Next.js redirect in an HTML response with status 200.
CHECK_SESSION_JS = r'''
const done = arguments[arguments.length - 1];
fetch("/home/library", {credentials: "same-origin", cache: "no-store",
                         redirect: "manual", signal: AbortSignal.timeout(12000)})
  .then(async response => {
    if (response.status === 401) return "signed_out";
    if (!response.ok) return "offline";
    const html = await response.text();
    if (html.includes("NEXT_REDIRECT") &&
        html.includes("https://auth.humblebundle.com/self-service/login/")) {
      return "signed_out";
    }
    return /,"UserLibrary"\]/.test(html.replaceAll(String.fromCharCode(92, 34), '"')) ? "ok" : "offline";
  }).then(done, () => done("offline"));
'''


def _network_error(err):
    """chromedriver reports a navigation that couldn't reach the site
    (offline, DNS failure) as a WebDriverException carrying a net::ERR_ code.
    That is a dead connection, not a dead browser."""
    return "net::ERR_" in str(err)


class HumbleClient:
    def __init__(self):
        self._driver = None
        self._lock = threading.RLock()
        self._logged_in = False
        self.login_state = {"status": "idle", "message": ""}
        # What the last check against Humble proved: 'ok' (signed in),
        # 'offline' (no answer) or 'signed_out'. Drives the header light.
        self.conn_state = "signed_out"
        self.conn_checked = 0.0

    # ---------------- driver ----------------

    def _ensure_driver(self):
        if self._driver is not None:
            return self._driver
        self._driver = self._start_driver()
        return self._driver

    @staticmethod
    def _start_driver():
        from .driverutil import chrome_service, firefox_service
        drivers = [
            (webdriver.Chrome, webdriver.ChromeOptions, chrome_service),
            (webdriver.Firefox, webdriver.FirefoxOptions, firefox_service),
        ]
        errors = []
        for browser, options_class, service in drivers:
            try:
                options = options_class()
                if browser == webdriver.Chrome:
                    options.add_experimental_option("excludeSwitches", ["enable-logging"])
                driver = browser(options=options, service=service())
                driver.set_page_load_timeout(30)
                driver.set_script_timeout(30)
                return driver
            except WebDriverException as error:
                errors.append(str(error).splitlines()[0] if str(error) else type(error).__name__)
        raise RuntimeError("Could not start Chrome or Firefox. " + " | ".join(errors))

    def shutdown(self):
        with self._lock:
            if self._driver is not None:
                # Grab the service process first: if quit() fails or hangs,
                # a surviving chromedriver inherits the app's server socket
                # and holds the port after we exit.
                proc = getattr(getattr(self._driver, "service", None),
                               "process", None)
                try:
                    self._driver.quit()
                except Exception:
                    pass
                if proc is not None and proc.poll() is None:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                self._driver = None
                self._logged_in = False

    def _driver_crashed(self, err):
        """The browser died mid-call (Chrome update, OOM, killed
        process). Drop it so the next call starts a fresh one and restores
        the session from cookies, instead of failing forever until restart."""
        self.shutdown()
        self._record("offline")  # lets the session watcher restore it
        first = str(err).splitlines()[0] if str(err) else err.__class__.__name__
        return RuntimeError(
            "The Humble browser session crashed and was reset — try the same "
            f"action again; your sign-in restores from saved cookies. ({first})")

    # ---------------- session ----------------

    def _record(self, state):
        self.conn_state = state
        self.conn_checked = time.time()
        return state

    def connection(self):
        return {"state": self.conn_state, "checked": self.conn_checked}

    def _check_session(self, driver, reset_on_crash=True):
        """Ask Humble whether the browser's session is signed in: 'ok',
        'signed_out' or 'offline'. Caller holds the lock."""
        try:
            if driver.current_url.startswith(HUMBLE_AUTH_ORIGIN):
                return "signed_out"
            if not driver.current_url.startswith(HUMBLE_ORIGIN):
                # A load that failed while offline leaves Chrome on its error
                # page. The check's fetch must run from Humble's own origin to
                # carry the session cookies, or it reads as signed out.
                driver.get(HUMBLE_KEYS_PAGE)
                if driver.current_url.startswith(HUMBLE_AUTH_ORIGIN):
                    return "signed_out"
                if not driver.current_url.startswith(HUMBLE_ORIGIN):
                    return "offline"
            return driver.execute_async_script(CHECK_SESSION_JS) or "offline"
        except TimeoutException:
            return "offline"
        except WebDriverException as e:
            if _network_error(e):
                return "offline"
            if reset_on_crash:
                raise self._driver_crashed(e) from e
            raise

    def is_logged_in(self, recheck=False):
        """Without recheck: whether a session is held (it may be unverified
        while Humble is unreachable). With recheck: whether Humble confirms
        it right now; a session Humble rejects is dropped."""
        # Non-blocking: if another thread holds the driver (login, sync,
        # reveal), report the last known state instead of stalling the UI.
        if not self._lock.acquire(blocking=False):
            return self._logged_in and (not recheck or self.conn_state == "ok")
        try:
            if not recheck or not self._logged_in or self._driver is None:
                return self._logged_in
            state = self._record(self._check_session(self._driver))
            if state == "signed_out":
                self._logged_in = False
            return state == "ok"
        finally:
            self._lock.release()

    def try_cookie_login(self):
        """Attempt to restore a previous session from .humblecookies."""
        with self._lock:
            cookies = load_cookie_list(COOKIE_FILE)
            if not cookies:
                if not self._logged_in:
                    self._record("signed_out")
                return False
            driver = self._ensure_driver()
            try:
                driver.get(HUMBLE_ORIGIN)
                # cookies only attach to the page's own domain: if Humble
                # didn't load (offline), don't claim a session; the watcher
                # retries the restore once Humble answers
                if not driver.current_url.startswith(HUMBLE_ORIGIN):
                    self._record("offline")
                    return False
                for cookie in cookies:
                    try:
                        driver.add_cookie(cookie)
                    except Exception:
                        pass
            except TimeoutException:
                self._record("offline")
                return False
            except WebDriverException as e:
                if _network_error(e):
                    self._record("offline")
                    return False
                raise self._driver_crashed(e) from e
            state = self._record(self._check_session(driver))
            self._logged_in = state != "signed_out"
            return state == "ok"

    def refresh_connection(self):
        """Periodic check behind the header light: re-verify a held session,
        or retry the saved cookies if Humble was unreachable before. Skips
        while a job holds the browser; the job is exercising the session."""
        if not self._lock.acquire(blocking=False):
            return
        try:
            if self._logged_in:
                self.is_logged_in(recheck=True)
            elif self.conn_state == "offline":
                self.try_cookie_login()
        finally:
            self._lock.release()

    def login(self):
        with self._lock:
            if self.login_state["status"] == "waiting":
                return self.login_state
            self.login_state = {
                "status": "waiting",
                "message": "Complete sign-in in the Humble browser window.",
            }
            threading.Thread(target=self._interactive_login, daemon=True).start()
            return self.login_state

    def _interactive_login(self):
        driver = None
        try:
            driver = self._start_driver()
            driver.get(HUMBLE_KEYS_PAGE)
            deadline = time.monotonic() + 600
            while time.monotonic() < deadline:
                if (driver.current_url.startswith(HUMBLE_ORIGIN)
                        and self._check_session(driver, reset_on_crash=False) == "ok"):
                    cookies = driver.get_cookies()
                    with self._lock:
                        self.shutdown()
                        save_cookie_list(COOKIE_FILE, cookies)
                        self._driver, driver = driver, None
                        self._logged_in = True
                        self._record("ok")
                        self.login_state = {"status": "ok", "message": "Signed in to Humble."}
                    return
                time.sleep(2)
            message = "Humble sign-in timed out. Open the sign-in window again."
        except WebDriverException:
            message = "The Humble sign-in window closed or stopped responding."
        except RuntimeError as error:
            message = str(error)
        except OSError:
            message = "Could not save the Humble session to disk."
        finally:
            if driver is not None:
                try:
                    driver.quit()
                except WebDriverException:
                    pass
        self.login_state = {"status": "error", "message": message}

    # ---------------- data ----------------

    def fetch_library(self, progress=None, cancelled=None):
        with self._lock:
            driver = self._ensure_driver()
            try:
                return HumbleLibrary(driver).fetch_keys(progress, cancelled)
            except WebDriverException as error:
                raise self._driver_crashed(error) from error

    def reveal_key(self, gamekey, machine_name, keyindex, gift=False):
        if gift:
            return False, "Create gift links directly in your Humble Library."
        if not gamekey.startswith(KEY_NAMESPACE) or not machine_name.startswith(KEY_NAMESPACE):
            return False, "Run Sync Humble to find this purchase in the new Library."
        with self._lock:
            driver = self._ensure_driver()
            try:
                return HumbleLibrary(driver).reveal_key(
                    gamekey.removeprefix(KEY_NAMESPACE), machine_name.removeprefix(KEY_NAMESPACE)
                )
            except WebDriverException as error:
                raise self._driver_crashed(error) from error
