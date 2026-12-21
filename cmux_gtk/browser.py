"""A browser tab: the server owns its place in the layout, the page itself runs in WebKitGTK here (the Mac app uses WKWebView)."""
import html
import ipaddress
import os
import re
import threading
from urllib.parse import urlsplit

import gi
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

try:
    gi.require_version("WebKit", "6.0")
    from gi.repository import WebKit
except (ValueError, ImportError):
    WebKit = None

LOCAL = re.compile(r"^(localhost|127(\.\d+){3}|0\.0\.0\.0|\[::1\])(?=[:/]|$)")
_sessions = {}


def popup_allowed(uri):
    """A page may open only web pages (and about:blank) in a new tab: not file:, javascript:, data: or other schemes."""
    return isinstance(uri, str) and re.match(r"(?i)(https?://|about:blank$)", uri) is not None


def download_path(folder, suggested, exists=os.path.exists):
    """Where a download goes: its suggested name inside `folder` (never a path out of it), numbered if the name is taken."""
    name = os.path.basename((suggested or "").replace("\\", "/"))
    if name in ("", ".", ".."):
        name = "download"
    stem, ext = os.path.splitext(name)
    path, n = os.path.join(folder, name), 1
    while exists(path):
        path, n = os.path.join(folder, f"{stem} ({n}){ext}"), n + 1
    return path


def may_continue_past_tls(url):
    """Only this machine's own addresses (a dev server with a self-signed certificate) offer "Continue anyway"."""
    try:
        parts = urlsplit(url or "")
        host = parts.hostname or ""
    except ValueError:
        return False
    return parts.scheme == "https" and (host in ("localhost", "::1") or re.fullmatch(r"127(\.\d+){3}", host) is not None)


def error_page(url, message, can_continue=False):
    """The page shown when a load fails: the address and the reason (escaped), a retry for web addresses, and for a local
    certificate problem a deliberate "Continue anyway"."""
    shown, reason, href = html.escape(url or ""), html.escape(message or "The page could not be loaded."), html.escape(url or "", quote=True)
    links = []
    if popup_allowed(url) and url != "about:blank":
        links.append(f'<a href="{href}">Try again</a>')
    if can_continue:
        links.append(f'<a href="cmux-continue:{href}">Continue anyway (this machine only)</a>')
    return ("<!doctype html><meta charset=utf-8><meta name=color-scheme content='light dark'>"
            "<body style='font:16px system-ui;max-width:34em;margin:12vh auto;padding:0 1em;line-height:1.5'>"
            f"<h2>This page did not load</h2><p>{reason}</p><p style='opacity:.65;word-break:break-all'>{shown}</p>"
            f"<p>{' · '.join(links)}</p>")


TLS_REASONS = {"unknown-ca": "the issuer is not known", "bad-identity": "the certificate is for another site",
               "not-activated": "it is not valid yet", "expired": "it has expired", "revoked": "it was revoked",
               "insecure": "it uses weak cryptography", "generic-error": "it is invalid"}


def tls_reason(nicks):
    """The certificate problems (Gio.TlsCertificateFlags value_nicks) in words."""
    reasons = [TLS_REASONS.get(n, n) for n in nicks if n != "no-flags"]
    return "The site's security certificate is not trusted" + (f": {', '.join(reasons)}." if reasons else ".")


def ignorable_failure(error):
    """A load that ended because the person clicked elsewhere, or because the address became a download, is not an error page."""
    return (error.matches(WebKit.NetworkError.quark(), int(WebKit.NetworkError.CANCELLED))
            or error.domain == GLib.quark_to_string(WebKit.PolicyError.quark()))


def permission_text(kind, origin, audio=False, video=False):
    """What to ask the person when a page requests a permission; None for kinds that are simply denied."""
    host = urlsplit(origin or "").hostname or origin or "This page"
    if kind == "GeolocationPermissionRequest":
        return f"{host} wants to know your location."
    if kind == "UserMediaPermissionRequest":
        things = " and ".join(t for t, on in (("camera", video), ("microphone", audio)) if on) or "camera or microphone"
        return f"{host} wants to use your {things}."
    if kind == "NotificationPermissionRequest":
        return f"{host} wants to show notifications."
    if kind == "DeviceInfoPermissionRequest":
        return f"{host} wants to list your cameras and microphones."
    return None


MOBILE_AGENT = ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Mobile Safari/537.36")
MOBILE_WIDTH = 390


def device_profile(mobile):
    """(user agent, view width) for the phone mode, or (None, -1): the default agent and the full width."""
    return (MOBILE_AGENT, MOBILE_WIDTH) if mobile else (None, -1)


def filter_cookies(cookies, text):
    """The cookies whose host contains `text` (everything for an empty text): import one site's logins, not all of them."""
    needle = (text or "").strip().lower().lstrip(".")
    return [c for c in cookies if needle in c[0].lower()] if needle else list(cookies)


def derive_key(password):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    return PBKDF2HMAC(algorithm=hashes.SHA1(), length=16, salt=b"saltysalt", iterations=1).derive(password.encode())  # noqa: S303  (Chromium's scheme)


def decrypt_cookie(encrypted, keys, host, version):
    """A Chromium cookie value: `v10` uses a fixed password, `v11` the keyring's (`keys` maps the prefix to its key). Database
    version 24 and later put a SHA-256 of the host first, which must match. None for a value this cannot read."""
    import hashlib

    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    key = keys.get(encrypted[:3])
    if key is None:
        return None
    try:
        decryptor = Cipher(algorithms.AES(key), modes.CBC(b" " * 16)).decryptor()
        padded = decryptor.update(encrypted[3:]) + decryptor.finalize()
        unpadder = padding.PKCS7(128).unpadder()
        plain = unpadder.update(padded) + unpadder.finalize()
    except ValueError:
        return None  # another key or a damaged value
    if version >= 24:
        if plain[:32] != hashlib.sha256(host.encode()).digest():
            return None
        plain = plain[32:]
    return plain.decode("utf-8", "replace")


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
    import shutil
    import sqlite3
    import tempfile
    import time
    source = chromium_db(folder)
    if not source:
        return None, []
    keys = {b"v10": derive_key("peanuts")}
    with tempfile.TemporaryDirectory() as tmp:
        copy = os.path.join(tmp, "Cookies")
        for suffix in ("", "-wal"):  # a running browser keeps its newest cookies in the write-ahead log
            if os.path.exists(source + suffix):
                shutil.copy2(source + suffix, copy + suffix)
        db = sqlite3.connect(f"file:{copy}?mode=ro", uri=True)
        version = int((db.execute("SELECT value FROM meta WHERE key='version'").fetchone() or ["0"])[0])
        rows = db.execute("SELECT host_key, name, value, encrypted_value, path, expires_utc, is_secure, is_httponly, samesite FROM cookies").fetchall()
        db.close()
    if any(bytes(r[3][:3]) == b"v11" for r in rows):
        password = safe_storage_key(app)
        if password is None:
            raise ValueError("its cookie key is not in the keyring (is the keyring unlocked?)")
        keys[b"v11"] = derive_key(password)
    now, cookies = time.time(), []
    for host, name, stored, stored_encrypted, path, expires, secure, http_only, same_site in rows:
        encrypted, value = bytes(stored_encrypted or b""), stored
        if encrypted:
            value = decrypt_cookie(encrypted, keys, host, version)
            if value is None:
                continue  # another key or a damaged value: leave this cookie out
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
    site = Gtk.Entry(placeholder_text="Only this site, e.g. github.com (empty: all sites)")
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    box.append(picker)
    box.append(site)
    dialog.set_extra_child(box)
    dialog.add_response("cancel", "Cancel")
    dialog.add_response("import", "Import")
    dialog.set_response_appearance("import", Adw.ResponseAppearance.SUGGESTED)

    def answered(_d, response):
        if response != "import":
            return
        name, reader = sources[picker.get_selected()]
        only = site.get_text()
        win.toast(f"Reading {name}'s cookies…")

        def work():  # reading, decrypting and the keyring lookup can take seconds: not on the UI thread
            try:
                result = (filter_cookies(reader()[1], only), None)
            except ImportError:
                result = (None, "Importing from Chromium browsers needs python3-cryptography and gir1.2-secret-1")
            except Exception as e:  # noqa: BLE001  (no key, a locked or newer-format database: say so, import nothing)
                result = (None, f"Could not read {name}'s cookies: {e}")
            GLib.idle_add(finish, *result)

        def finish(cookies, problem):
            if problem:
                win.toast(problem)
            else:
                added = add_cookies(cookies)
                win.toast(f"Imported {added} cookies from {name}" + (f" ({len(cookies) - added} skipped)" if added != len(cookies) else ""))
            return GLib.SOURCE_REMOVE
        threading.Thread(target=work, daemon=True).start()
    dialog.connect("response", answered)
    dialog.present(win)


def add_cookies(cookies):
    """Put the cookies in the browser session; returns how many were accepted (an invalid one is skipped, not counted)."""
    gi.require_version("Soup", "3.0")
    from gi.repository import Soup
    manager = network_session().get_cookie_manager()
    policies = {1: Soup.SameSitePolicy.LAX, 2: Soup.SameSitePolicy.STRICT}
    added = 0
    for host, name, value, path, max_age, secure, http_only, same_site in cookies:
        cookie = Soup.Cookie.new(name, value, host, path, max_age)
        if cookie is None:
            continue
        cookie.set_secure(secure)
        cookie.set_http_only(http_only)
        cookie.set_same_site_policy(policies.get(same_site, Soup.SameSitePolicy.NONE))
        manager.add_cookie(cookie, None, None, None)
        added += 1
    return added


def on_download(_session, download):
    """Downloads go to the Downloads folder under their suggested name, with a toast when they finish."""
    def destination(dl, suggested):
        folder = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD) or os.path.expanduser("~/Downloads")
        os.makedirs(folder, exist_ok=True)
        dl.set_destination(download_path(folder, suggested))
        return True

    def toast(text, action=None):
        win = Gtk.Application.get_default() and Gtk.Application.get_default().get_active_window()
        if win is not None and hasattr(win, "toast"):
            win.toast(text, action)

    def finished(dl):
        path = dl.get_destination() or ""
        window = Gtk.Application.get_default().get_active_window()
        toast(f"Downloaded {os.path.basename(path)}",
              ("Show in Folder", lambda: Gtk.FileLauncher.new(Gio.File.new_for_path(path)).open_containing_folder(window, None, None)))
    download.connect("decide-destination", destination)
    download.connect("created-destination", lambda _dl, path: toast(f"Downloading {os.path.basename(path)}…"))
    download.connect("finished", finished)
    download.connect("failed", lambda _dl, error: toast(f"Download failed: {error.message}"))


def plain_host(text):
    """An IP address or a dotless name (myhost:3000) is a LAN machine: it speaks http, not https."""
    try:
        host = urlsplit("//" + text).hostname or ""
    except ValueError:  # an unbalanced "[": not a host at all
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return "." not in host


def normalize_url(text, search_engine):
    text = text.strip()
    if not text or (re.match(r"^[a-zA-Z][\w+.-]*:", text) and not re.match(r"^[\w.-]+:\d+", text)):
        return text or "about:blank"
    if " " not in text and ("." in text or LOCAL.match(text) or re.match(r"^[\w.-]+:\d+", text)):
        return ("http://" if LOCAL.match(text) or plain_host(text) else "https://") + text
    return search_engine.replace("%s", GLib.Uri.escape_string(text, None, False))


class Browser(Gtk.Box):
    kind = "browser"

    def __init__(self, win, surface, url, key, proxy=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, hexpand=True, vexpand=True, css_classes=["cmux-browser"])
        self.win, self.surface, self.key, self.pane, self.view, self.scale = win, surface, key, None, None, 1.0
        bar = self.bar = Gtk.Box(spacing=2, css_classes=["browser-bar"], visible=key not in win.state.get("chromeless", []))
        self.back = self.tool(bar, "cmux-go-previous-symbolic", "Back", lambda: self.view.go_back())
        self.forward = self.tool(bar, "cmux-go-next-symbolic", "Forward", lambda: self.view.go_forward())
        self.tool(bar, "cmux-view-refresh-symbolic", "Reload", self.reload)
        self.entry = Gtk.Entry(hexpand=True, input_purpose=Gtk.InputPurpose.URL, placeholder_text="Search or enter address")
        self.entry.connect("activate", lambda e: self.load(e.get_text()))
        bar.append(self.entry)
        self.phone = Gtk.ToggleButton(icon_name="cmux-phone-symbolic", tooltip_text="Phone Mode (mobile page layout)", css_classes=["flat"])
        self.phone.connect("toggled", lambda b: self.set_phone(b.get_active()))
        bar.append(self.phone)
        self.tool(bar, "cmux-applications-engineering-symbolic", "Developer Tools", self.devtools)
        self.append(bar)
        if WebKit is None:
            bar.set_sensitive(False)
            self.append(Adw.StatusPage(icon_name="cmux-web-browser-symbolic", title="The browser needs WebKitGTK", vexpand=True,
                                       description="Install it, then reopen this tab:\nsudo apt install gir1.2-webkit-6.0"))
            return
        settings = WebKit.Settings(enable_developer_extras=True, enable_back_forward_navigation_gestures=True)
        self.view = WebKit.WebView(network_session=network_session(proxy), settings=settings, hexpand=True, vexpand=True)
        self.view.connect("notify::uri", self.on_uri)
        self.view.connect("notify::title", lambda *_: win.on_tab_title(surface))
        self.view.connect("notify::estimated-load-progress", self.on_progress)
        self.view.connect("create", self.on_create)
        self.view.connect("load-failed", self.on_load_failed)
        self.view.connect("load-failed-with-tls-errors", self.on_tls_error)
        self.view.connect("decide-policy", self.on_policy)
        self.view.connect("permission-request", self.on_permission)
        self.view.connect("notify::favicon", self.on_favicon)
        self.permissions, self.certificates, self.proxy = {}, {}, proxy
        wheel = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL, propagation_phase=Gtk.PropagationPhase.CAPTURE)
        wheel.connect("scroll", self.on_wheel)
        self.view.add_controller(wheel)
        focus = Gtk.EventControllerFocus()
        focus.connect("enter", lambda *_: win.on_surface_focus(self))
        self.add_controller(focus)
        keys = Gtk.ShortcutController(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        for accel, fn in (("<Ctrl>l", self.focus_entry), ("<Alt>Left", self.view.go_back), ("<Alt>Right", self.view.go_forward),
                          ("<Ctrl>r", self.reload), ("F5", self.reload), ("<Ctrl>p", self.print), ("<Ctrl>bracketleft", self.view.go_back),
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
            self.win.save_state_soon()

    def on_progress(self, view, _pspec):
        progress = view.get_estimated_load_progress()
        self.entry.set_progress_fraction(0 if progress >= 1 else progress)

    def on_create(self, _view, action):
        """A clicked link that wants a new window becomes a browser tab in this pane (web addresses only). A page's own
        window.open (sign-in with Google, GitHub…) gets a real popup tied to this page, so it can reply to its opener."""
        uri = action.get_request().get_uri()
        if action.get_navigation_type() in (WebKit.NavigationType.LINK_CLICKED, WebKit.NavigationType.FORM_SUBMITTED):
            if uri and popup_allowed(uri):
                self.win.ctl.call("new-browser-tab", url=uri, pane=self.pane)
            elif uri:
                self.win.toast("Blocked a page that tried to open a non-web address")
            return None
        popup = WebKit.WebView(related_view=self.view)
        toolbar = Adw.ToolbarView(content=popup)
        toolbar.add_top_bar(Adw.HeaderBar())
        window = Adw.Window(default_width=520, default_height=680, transient_for=self.win, content=toolbar)
        popup.connect("close", lambda _v: window.close())
        popup.connect("notify::title", lambda v, _p: window.set_title(v.get_title() or ""))
        popup.connect("decide-policy", self.on_popup_policy)
        window.present()
        return popup

    @staticmethod
    def on_popup_policy(_view, decision, kind):
        if kind == WebKit.PolicyDecisionType.NAVIGATION_ACTION:
            uri = decision.get_navigation_action().get_request().get_uri()
            if uri and not popup_allowed(uri) and not uri.startswith("blob:"):
                decision.ignore()
                return True
        return False

    def on_load_failed(self, view, _event, uri, error):
        """Show why a page did not load instead of leaving a blank tab; a cancelled load (a new click, a download) is not a failure."""
        if ignorable_failure(error):
            return False
        view.load_alternate_html(error_page(uri, error.message), uri, None)
        return True

    def on_tls_error(self, view, uri, certificate, errors):
        host = urlsplit(uri).hostname or ""
        can = may_continue_past_tls(uri)
        if can:
            self.certificates[host] = certificate
        view.load_alternate_html(error_page(uri, tls_reason(errors.value_nicks), can), uri, None)
        return True

    def on_policy(self, view, decision, kind):
        """The error page's "Continue anyway" link (cmux-continue:<address>) trusts that local certificate for this session only."""
        if kind != WebKit.PolicyDecisionType.NAVIGATION_ACTION:
            return False
        uri = decision.get_navigation_action().get_request().get_uri() or ""
        if not uri.startswith("cmux-continue:"):
            return False
        decision.ignore()
        target = uri.removeprefix("cmux-continue:")
        host = urlsplit(target).hostname or ""
        if may_continue_past_tls(target) and host in self.certificates:
            view.get_network_session().allow_tls_certificate_for_host(self.certificates[host], host)
            view.load_uri(target)
        return True

    def on_permission(self, view, request):
        """Ask before a page uses the camera, microphone, location or notifications; the answer holds for this tab's life."""
        origin = view.get_uri() or ""
        kind = type(request).__name__
        text = permission_text(kind, origin, audio=getattr(request.props, "is_for_audio_device", False),
                               video=getattr(request.props, "is_for_video_device", False))
        if text is None:
            request.deny()
            return True
        key = (urlsplit(origin).hostname, kind)
        if key in self.permissions:
            (request.allow if self.permissions[key] else request.deny)()
            return True
        dialog = Adw.AlertDialog(heading="Allow this page?", body=text)
        dialog.add_response("deny", "Deny")
        dialog.add_response("allow", "Allow")
        dialog.set_response_appearance("allow", Adw.ResponseAppearance.SUGGESTED)

        def answered(_d, response):
            self.permissions[key] = response == "allow"
            (request.allow if response == "allow" else request.deny)()
        dialog.connect("response", answered)
        dialog.present(self.win)
        return True

    def on_favicon(self, view, _pspec):
        self.entry.set_icon_from_paintable(Gtk.EntryIconPosition.PRIMARY, view.get_favicon())

    def on_wheel(self, controller, _dx, dy):
        """Ctrl + wheel zooms the page, as in other browsers."""
        if not controller.get_current_event_state() & Gdk.ModifierType.CONTROL_MASK:
            return False
        self.zoom(max(0.5, min(3.0, self.scale * (0.9 if dy > 0 else 1.1))))
        return True

    def set_phone(self, on):
        """Phone mode: a phone's user agent and a phone-wide view, so responsive sites show their mobile layout."""
        agent, width = device_profile(on)
        self.view.get_settings().set_user_agent(agent)
        self.view.set_hexpand(width < 0)
        self.view.set_halign(Gtk.Align.CENTER if width > 0 else Gtk.Align.FILL)
        self.view.set_size_request(width, -1)
        self.view.reload()

    def print(self):
        if self.view:
            WebKit.PrintOperation.new(self.view).run_dialog(self.win)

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
