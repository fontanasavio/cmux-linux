"""Terminal font and colors from the Ghostty config, as the Mac app reads ~/.config/ghostty/config."""
import os

from gi.repository import Gdk, Pango

# Ghostty's built-in defaults.
DEFAULTS = {
    "font-family": "monospace",
    "font-size": "12",
    "background": "#282c34",
    "foreground": "#ffffff",
    "palette": dict(enumerate(
        "#1d1f21 #cc6666 #b5bd68 #f0c674 #81a2be #b294bb #8abeb7 #c5c8c6 "
        "#666666 #d54e53 #b9ca4a #e7c547 #7aa6da #c397d8 #70c0b1 #eaeaea".split())),
}


def ghostty_dir():
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "ghostty")


def theme_dirs():
    dirs = [os.path.join(ghostty_dir(), "themes")]
    if os.environ.get("GHOSTTY_RESOURCES_DIR"):
        dirs.append(os.path.join(os.environ["GHOSTTY_RESOURCES_DIR"], "themes"))
    return dirs + ["/usr/share/ghostty/themes", "/usr/local/share/ghostty/themes"]


def theme_names():
    names = set()
    for d in theme_dirs():
        try:
            names.update(n for n in os.listdir(d) if not n.startswith("."))
        except OSError:
            pass
    return sorted(names, key=str.lower)


def read(path):
    """Ghostty `key = value` lines. Palette entries merge; the first font-family is the primary face."""
    # shortcut: `config-file` includes and per-OS conditionals are ignored; add them if a config relies on them.
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return out
    for line in lines:
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"')
        if not sep or not key or key.startswith("#"):
            continue
        if key == "palette":
            n, _, color = value.partition("=")
            if n.strip().isdigit():
                out.setdefault("palette", {})[int(n)] = color.strip()
        elif key == "font-family":
            out.setdefault(key, value)
        else:
            out[key] = value
    return out


def merge(into, extra):
    for key, value in extra.items():
        if key == "palette":
            into.setdefault("palette", {}).update(value)
        else:
            into[key] = value


def load(theme="", dark=True):
    """Ghostty order: defaults, then the theme, then explicit config keys. A theme picked in Settings wins over the config."""
    user = read(os.path.join(ghostty_dir(), "config"))
    merge(user, read(os.path.join(ghostty_dir(), "config.ghostty")))
    spec = theme or user.pop("theme", "")
    if ":" in spec:  # `theme = light:A,dark:B`
        parts = dict(p.strip().split(":", 1) for p in spec.split(",") if ":" in p)
        spec = parts.get("dark" if dark else "light") or next(iter(parts.values()), "")
    themed = next((read(os.path.join(d, spec)) for d in theme_dirs() if spec and os.path.isfile(os.path.join(d, spec))), {})
    cfg = {**DEFAULTS, "palette": dict(DEFAULTS["palette"])}
    for layer in ((user, themed) if theme else (themed, user)):
        merge(cfg, layer)
    return cfg


def rgba(value):
    color = Gdk.RGBA()
    if value and (color.parse(value) or color.parse("#" + value)):
        return color
    return None


def is_dark(cfg):
    bg = rgba(cfg.get("background")) or rgba(DEFAULTS["background"])
    return 0.2126 * bg.red + 0.7152 * bg.green + 0.0722 * bg.blue < 0.5


def hex_color(value):
    color = rgba(value)
    return color and "#%02x%02x%02x" % (round(color.red * 255), round(color.green * 255), round(color.blue * 255))


def font(cfg, override=""):
    return Pango.FontDescription.from_string(override or f"{cfg['font-family']} {cfg['font-size']}")
