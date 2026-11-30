"""A browser tab: the server owns its place in the layout, the page itself runs in WebKitGTK here (the Mac app uses WKWebView)."""
import os
import re

import gi
from gi.repository import Adw, Gdk, GLib, Gtk

try:
    gi.require_version("WebKit", "6.0")
    from gi.repository import WebKit
except (ValueError, ImportError):
    WebKit = None

LOCAL = re.compile(r"^(localhost|127(\.\d+){3}|0\.0\.0\.0|\[::1\])(?=[:/]|$)")
_sessions = {}


def network_session(proxy=None):
    """Local tabs share one persistent session, so logins survive restarts. Tabs of an SSH workspace get an ephemeral
    session per SOCKS proxy: they reach the remote network, and remote cookies stay apart from local ones."""
    if proxy not in _sessions:
        if proxy is None:
            data = os.path.join(GLib.get_user_data_dir(), "cmux-gtk", "browser")
            session = WebKit.NetworkSession.new(data, os.path.join(GLib.get_user_cache_dir(), "cmux-gtk", "browser"))
            session.get_cookie_manager().set_persistent_storage(os.path.join(data, "cookies.sqlite"), WebKit.CookiePersistentStorage.SQLITE)
        else:
            session = WebKit.NetworkSession.new_ephemeral()
            # No ignored hosts: localhost must also go through the tunnel, to the remote machine.
            session.set_proxy_settings(WebKit.NetworkProxyMode.CUSTOM, WebKit.NetworkProxySettings.new(proxy, None))
        session.connect("download-started", on_download)
        _sessions[proxy] = session
    return _sessions[proxy]


def firefox_cookies():
    """(profile, cookies) from the most recently used Firefox profile (snap or classic), read from a copy because
    Firefox keeps its database locked. Expired cookies are left out."""
    import glob
    import shutil
    import sqlite3
    import tempfile
    import time
    found = glob.glob(os.path.expanduser("~/snap/firefox/common/.mozilla/firefox/*/cookies.sqlite")) + \
        glob.glob(os.path.expanduser("~/.mozilla/firefox/*/cookies.sqlite"))
    if not found:
        return None, []
    source = max(found, key=os.path.getmtime)
    with tempfile.TemporaryDirectory() as tmp:
        for suffix in ("", "-wal"):
            if os.path.exists(source + suffix):
                shutil.copy2(source + suffix, os.path.join(tmp, "cookies.sqlite" + suffix))
        db = sqlite3.connect(f"file:{os.path.join(tmp, 'cookies.sqlite')}?mode=ro", uri=True)
        rows = db.execute("SELECT host, name, value, path, expiry, isSecure, isHttpOnly, sameSite FROM moz_cookies").fetchall()
        db.close()
    now, cookies = time.time(), []
    for host, name, value, path, stored, secure, http_only, same_site in rows:
        expiry = stored / 1000 if stored > 1e11 else stored  # newer Firefox stores milliseconds
        if expiry > now:
            cookies.append((host, name, value, path or "/", int(expiry - now), bool(secure), bool(http_only), same_site))
    return os.path.dirname(source), cookies


# Chromium-family browsers: (name, config folder under ~/.config, the keyring `application` holding its cookie key).
CHROMIUMS = [("Chrome", "google-chrome", "chrome"), ("Chromium", "chromium", "chromium"),
             ("Brave", "BraveSoftware/Brave-Browser", "brave"), ("Edge", "microsoft-edge", "microsoft-edge")]
CHROME_EPOCH = 11644473600  # seconds from 1601-01-01 (Chrome's clock) to 1970-01-01


def chromium_db(folder):
    import glob
    roots = [os.path.join(os.path.expanduser("~/.config"), folder)]
    if folder == "chromium":
        roots.append(os.path.expanduser("~/snap/chromium/common/chromium"))
    found = [p for root in roots for p in glob.glob(f"{glob.escape(root)}/*/Cookies") + glob.glob(f"{glob.escape(root)}/*/Network/Cookies")]
    return max(found, key=os.path.getmtime) if found else None


def safe_storage_key(app):
    """The browser's cookie password from the desktop keyring (GNOME Keyring / KWallet's Secret Service), or None."""
    try:
        gi.require_version("Secret", "1")
        from gi.repository import Secret
        schema = Secret.Schema.new("chrome_libsecret_os_crypt_password_v2", Secret.SchemaFlags.DONT_MATCH_NAME,
                                   {"application": Secret.SchemaAttributeType.STRING})
        return Secret.password_lookup_sync(schema, {"application": app}, None)
    except (ImportError, ValueError, GLib.Error):
        return None


def chromium_cookies(folder, app):
    """(profile, cookies) from a Chromium-family browser, decrypted: `v10` values use Chromium's fixed Linux password,
    `v11` ones the password in the keyring. Cookie database version 24 and later put a SHA-256 of the host first."""
    import hashlib
    import shutil
    import sqlite3
    import tempfile
    import time

    from cryptography.hazmat.primitives import hashes, padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    source = chromium_db(folder)
    if not source:
        return None, []

    def derive(password):
        return PBKDF2HMAC(algorithm=hashes.SHA1(), length=16, salt=b"saltysalt", iterations=1).derive(password.encode())  # noqa: S303  (Chromium's scheme)
    keys = {b"v10": derive("peanuts")}
    with tempfile.TemporaryDirectory() as tmp:
        copy = os.path.join(tmp, "Cookies")
        shutil.copy2(source, copy)
        db = sqlite3.connect(f"file:{copy}?mode=ro", uri=True)
        version = int((db.execute("SELECT value FROM meta WHERE key='version'").fetchone() or ["0"])[0])
        rows = db.execute("SELECT host_key, name, value, encrypted_value, path, expires_utc, is_secure, is_httponly, samesite FROM cookies").fetchall()
        db.close()
    if any(bytes(r[3][:3]) == b"v11" for r in rows):
        password = safe_storage_key(app)
        if password is None:
            raise ValueError("its cookie key is not in the keyring (is the keyring unlocked?)")
        keys[b"v11"] = derive(password)
    now, cookies = time.time(), []
    for host, name, stored, stored_encrypted, path, expires, secure, http_only, same_site in rows:
        encrypted, value = bytes(stored_encrypted or b""), stored
        if encrypted:
            key = keys.get(encrypted[:3])
            if key is None:
                continue
            try:
                decryptor = Cipher(algorithms.AES(key), modes.CBC(b" " * 16)).decryptor()
                padded = decryptor.update(encrypted[3:]) + decryptor.finalize()
                unpadder = padding.PKCS7(128).unpadder()
                plain = unpadder.update(padded) + unpadder.finalize()
            except ValueError:
                continue  # another key or a damaged value: leave this cookie out
            if version >= 24:
                if plain[:32] != hashlib.sha256(host.encode()).digest():
                    continue
                plain = plain[32:]
            value = plain.decode("utf-8", "replace")
        expiry = expires / 1_000_000 - CHROME_EPOCH if expires else 0
        if expires and expiry <= now:
            continue
        cookies.append((host, name, value, path or "/", int(expiry - now) if expires else -1, bool(secure), bool(http_only),
                        1 if same_site == -1 else same_site))  # unspecified SameSite is Lax in Chromium
    return os.path.dirname(source), cookies


def cookie_sources():
    """[(browser name, reader)] for the browsers on this machine that have cookies."""
    import glob
    sources = []
    if glob.glob(os.path.expanduser("~/snap/firefox/common/.mozilla/firefox/*/cookies.sqlite")) + glob.glob(os.path.expanduser("~/.mozilla/firefox/*/cookies.sqlite")):
        sources.append(("Firefox", firefox_cookies))
    for name, folder, app in CHROMIUMS:
        if chromium_db(folder):
            sources.append((name, lambda folder=folder, app=app: chromium_cookies(folder, app)))
    return sources


def import_browser(win):
    """Mac "browser import": another browser's cookies go into cmux's browser session, so signed-in sites stay signed in."""
    if WebKit is None:
        return win.toast("The browser needs WebKitGTK: sudo apt install gir1.2-webkit-6.0")
    sources = cookie_sources()
    if not sources:
        return win.toast("No Firefox, Chrome, Chromium, Brave or Edge cookies found")
    dialog = Adw.AlertDialog(heading="Import logins from another browser?",
                             body="Its cookies are copied into cmux browser tabs, so sites you are signed in to there are signed in here.")
    picker = Gtk.DropDown(model=Gtk.StringList.new([name for name, _reader in sources]))
    dialog.set_extra_child(picker)
    dialog.add_response("cancel", "Cancel")
    dialog.add_response("import", "Import")
    dialog.set_response_appearance("import", Adw.ResponseAppearance.SUGGESTED)

    def answered(_d, response):
        if response != "import":
            return
        name, reader = sources[picker.get_selected()]
        try:
            _profile, cookies = reader()
        except ImportError:
            return win.toast("Importing from Chromium browsers needs python3-cryptography and gir1.2-secret-1")
        except Exception as e:  # noqa: BLE001  (no key, a locked or newer-format database: say so, import nothing)
            return win.toast(f"Could not read {name}'s cookies: {e}")
        add_cookies(cookies)
        win.toast(f"Imported {len(cookies)} cookies from {name}")
    dialog.connect("response", answered)
    dialog.present(win)


def add_cookies(cookies):
    gi.require_version("Soup", "3.0")
    from gi.repository import Soup
    manager = network_session().get_cookie_manager()
    policies = {1: Soup.SameSitePolicy.LAX, 2: Soup.SameSitePolicy.STRICT}
    for host, name, value, path, max_age, secure, http_only, same_site in cookies:
        cookie = Soup.Cookie.new(name, value, host, path, max_age)
        cookie.set_secure(secure)
        cookie.set_http_only(http_only)
        cookie.set_same_site_policy(policies.get(same_site, Soup.SameSitePolicy.NONE))
        manager.add_cookie(cookie, None, None, None)


def on_download(_session, download):
    """Downloads go to the Downloads folder under their suggested name, with a toast when they finish."""
    def destination(dl, suggested):
        folder = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD) or os.path.expanduser("~/Downloads")
        os.makedirs(folder, exist_ok=True)
        stem, ext = os.path.splitext(os.path.basename(suggested) or "download")
        path, n = os.path.join(folder, stem + ext), 1
        while os.path.exists(path):
            path, n = os.path.join(folder, f"{stem} ({n}){ext}"), n + 1
        dl.set_destination(path)
        return True

    def toast(text):
        win = Gtk.Application.get_default() and Gtk.Application.get_default().get_active_window()
        if win is not None and hasattr(win, "toast"):
            win.toast(text)
    download.connect("decide-destination", destination)
    download.connect("finished", lambda dl: toast(f"Downloaded {os.path.basename(dl.get_destination() or '')}"))
    download.connect("failed", lambda _dl, error: toast(f"Download failed: {error.message}"))


def normalize_url(text, search_engine):
    text = text.strip()
    if not text or (re.match(r"^[a-zA-Z][\w+.-]*:", text) and not re.match(r"^[\w.-]+:\d+", text)):
        return text or "about:blank"
    if " " not in text and ("." in text or LOCAL.match(text) or re.match(r"^[\w.-]+:\d+", text)):
        return ("http://" if LOCAL.match(text) else "https://") + text
    return search_engine.replace("%s", GLib.Uri.escape_string(text, None, False))


class Browser(Gtk.Box):
    kind = "browser"

    def __init__(self, win, surface, url, key, proxy=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, hexpand=True, vexpand=True, css_classes=["cmux-browser"])
        self.win, self.surface, self.key, self.pane, self.view, self.scale = win, surface, key, None, None, 1.0
        bar = self.bar = Gtk.Box(spacing=2, css_classes=["browser-bar"], visible=key not in win.state.get("chromeless", []))
        self.back = self.tool(bar, "go-previous-symbolic", "Back", lambda: self.view.go_back())
        self.forward = self.tool(bar, "go-next-symbolic", "Forward", lambda: self.view.go_forward())
        self.tool(bar, "view-refresh-symbolic", "Reload", self.reload)
        self.entry = Gtk.Entry(hexpand=True, input_purpose=Gtk.InputPurpose.URL, placeholder_text="Search or enter address")
        self.entry.connect("activate", lambda e: self.load(e.get_text()))
        bar.append(self.entry)
        self.tool(bar, "applications-engineering-symbolic", "Developer Tools", self.devtools)
        self.append(bar)
        if WebKit is None:
            bar.set_sensitive(False)
            self.append(Adw.StatusPage(icon_name="web-browser-symbolic", title="The browser needs WebKitGTK", vexpand=True,
                                       description="Install it, then reopen this tab:\nsudo apt install gir1.2-webkit-6.0"))
            return
        settings = WebKit.Settings(enable_developer_extras=True, enable_back_forward_navigation_gestures=True)
        self.view = WebKit.WebView(network_session=network_session(proxy), settings=settings, hexpand=True, vexpand=True)
        self.view.connect("notify::uri", self.on_uri)
        self.view.connect("notify::title", lambda *_: win.on_tab_title(surface))
        self.view.connect("notify::estimated-load-progress", self.on_progress)
        self.view.connect("create", self.on_create)
        focus = Gtk.EventControllerFocus()
        focus.connect("enter", lambda *_: win.on_surface_focus(self))
        self.add_controller(focus)
        keys = Gtk.ShortcutController(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        for accel, fn in (("<Ctrl>l", self.focus_entry), ("<Alt>Left", self.view.go_back), ("<Alt>Right", self.view.go_forward),
                          ("<Ctrl>r", self.reload), ("F5", self.reload), ("<Ctrl>bracketleft", self.view.go_back),
                          ("<Ctrl>bracketright", self.view.go_forward)):
            keys.add_shortcut(Gtk.Shortcut(trigger=Gtk.ShortcutTrigger.parse_string(accel),
                                           action=Gtk.CallbackAction.new(lambda *_a, fn=fn: fn() or True)))
        self.add_controller(keys)
        escape = Gtk.EventControllerKey()
        escape.connect("key-pressed", lambda _c, key, _code, _state: key == Gdk.KEY_Escape and self.view.grab_focus())
        self.entry.add_controller(escape)
        self.append(self.view)
        self.load(url)

    @staticmethod
    def tool(bar, icon, tip, fn):
        button = Gtk.Button(icon_name=icon, tooltip_text=tip, css_classes=["flat"])
        button.connect("clicked", lambda _b: fn())
        bar.append(button)
        return button

    def load(self, text):
        url = normalize_url(text, self.win.settings["search_engine"])
        self.entry.set_text("" if url == "about:blank" else url)
        if self.view:
            self.view.load_uri(url)
            self.view.grab_focus()

    def reload(self):
        if self.view:
            self.view.reload()

    def devtools(self):
        if self.view:
            self.view.get_inspector().show()  # the inspector has its own close button

    def on_uri(self, view, _pspec):
        uri = view.get_uri() or ""
        if not self.entry.has_focus():
            self.entry.set_text("" if uri == "about:blank" else uri)
        self.back.set_sensitive(view.can_go_back())
        self.forward.set_sensitive(view.can_go_forward())
        if self.key and uri and uri != "about:blank":
            self.win.state["browser_urls"][self.key] = uri
            self.win.save_state()

    def on_progress(self, view, _pspec):
        progress = view.get_estimated_load_progress()
        self.entry.set_progress_fraction(0 if progress >= 1 else progress)

    def on_create(self, _view, action):
        """Pages that open a window (target=_blank, window.open) get a new browser tab in this pane."""
        uri = action.get_request().get_uri()
        if uri:
            self.win.ctl.call("new-browser-tab", url=uri, pane=self.pane)
        return None

    # Window commands -----------------------------------------------------

    def focus_surface(self):
        if self.view is None or not self.view.get_uri() or self.view.get_uri() == "about:blank":
            self.focus_entry()
        else:
            self.view.grab_focus()

    def focus_entry(self):
        self.entry.grab_focus()
        self.entry.select_region(0, -1)

    def title(self):
        return self.view and (self.view.get_title() or None)

    def find(self, text, backwards=False):
        if self.view is None:
            return
        finder = self.view.get_find_controller()
        if not text:
            return finder.search_finish()
        if text != finder.get_search_text():
            flags = WebKit.FindOptions.CASE_INSENSITIVE | WebKit.FindOptions.WRAP_AROUND
            finder.search(text, flags | (WebKit.FindOptions.BACKWARDS if backwards else 0), 1000)
        else:
            (finder.search_previous if backwards else finder.search_next)()

    def zoom(self, scale):
        self.scale = scale
        if self.view:
            self.view.set_zoom_level(scale)

    def copy(self):
        if self.view:
            self.view.execute_editing_command(WebKit.EDITING_COMMAND_COPY)

    def paste(self):
        if self.entry.has_focus():
            self.entry.emit("paste-clipboard")
        elif self.view:
            self.view.execute_editing_command(WebKit.EDITING_COMMAND_PASTE)

    def selection(self):
        return ""

    def clear_scrollback(self):
        pass

    def close(self):
        if self.view:
            self.view.try_close()
