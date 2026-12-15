"""Look and feel of the flasher window: palette, type scale, ttk theme, title bar, app icon.

The window uses rdbende's **Sun Valley** ttk theme (MIT), vendored under ``app/sv_ttk/`` so
there is no runtime pip dependency. Two facts about it shape everything here:

* Its sprites are opaque and pre-blended onto ``#1c1c1c``. A ttk widget therefore only looks
  right on that colour, so ``BG`` (cards, the command bar, the status bar) *is* ``#1c1c1c`` and
  the darker ``BACKDROP`` behind the cards carries plain tk widgets only.
* Its fonts ask for "Segoe UI Variable", which Windows 10 does not have (Tk then falls back to
  Arial). ``apply_theme`` re-points every named font at the best UI face installed.

Everything is best-effort and guarded: if the vendored theme is missing or the Tk build is too
old, ``apply_theme`` falls back to a hand-rolled ``clam`` dark style, so the window still works.
The command line never imports this module.
"""

import os

# -- palette ----------------------------------------------------------------------------
BACKDROP = "#121212"   # window backdrop: behind the cards, the navigation rail
BG       = "#1c1c1c"   # card / bar surface == the ttk theme background (see module docstring)
RAISED   = "#272727"   # chips, hovered rows
HOVER    = "#222222"   # hovered navigation item
SELECT   = "#2a2a2a"   # selected navigation item
BORDER   = "#2f2f2f"   # hairlines (matches the theme's separator sprite)
POP_BORDER = "#444444" # outline of a floating surface (tooltip), which sits on any background
FG       = "#f3f3f3"   # primary text
FG2      = "#c9cdd1"   # secondary text (field labels, navigation)
MUTED    = "#8d939a"   # captions, hints
FAINT    = "#5d636a"   # placeholders, disabled
ACCENT   = "#57c8ff"   # Sun Valley accent
OK       = "#4fd6a2"
WARN     = "#f2c14e"
DANGER   = "#ff6b6b"
SELBG    = "#2f60d8"   # text selection

# tinted surfaces for callouts / badges: (background, bar or text colour)
TINT = {
    "info":   ("#16232c", ACCENT),
    "ok":     ("#13271f", OK),
    "warn":   ("#2a2413", WARN),
    "danger": ("#2c1818", DANGER),
    "muted":  (RAISED, MUTED),
}

# log console
LOG_BG = "#0e1012"
LOG_FG = "#cfd4d9"
LOG_TAGS = (
    ("error", "#ff7b7b"),
    ("warn",  "#f2c14e"),
    ("ok",    "#4fd6a2"),
    ("phase", "#6cb6ff"),
    ("info",  "#cfd4d9"),
)

# -- type scale (named Tk fonts; widgets refer to them by name) ---------------------------
F_BODY     = "VQBody"        # 10 pt   body text, controls
F_SMALL    = "VQSmall"       #  9 pt   captions, hints
F_STRONG   = "VQStrong"      # 10 pt   semibold: values, emphasised labels
F_CARD     = "VQCardTitle"   # 11 pt   semibold: card headings
F_TITLE    = "VQTitle"       # 15 pt   semibold: page title
F_BRAND    = "VQBrand"       # 12 pt   semibold: product name in the rail
F_VALUE    = "VQValue"       # 20 pt   semibold: dashboard readings
F_MONO     = "VQMono"        # 10 pt   Consolas: ids, addresses
F_MONO_S   = "VQMonoSmall"   #  9 pt   Consolas: the output panel
F_ICON     = "VQIcon"        # 12 pt   Segoe MDL2 Assets
F_ICON_S   = "VQIconSmall"   # 10 pt   Segoe MDL2 Assets
F_OVERLINE = "VQOverline"    #  8 pt   semibold: section overlines

HAS_ICONS = False            # True once the icon font is known to exist (set by apply_theme)

# icon glyphs (Segoe MDL2 Assets) - every one verified to render on Windows 10
ICON = {
    "ecu": "", "logger": "", "read": "", "write": "", "patch": "",
    "settings": "", "gauge": "", "info": "", "ok": "", "warn": "",
    "danger": "", "lock": "", "search": "", "usb": "", "chevron_up": "",
    "chevron_down": "", "close": "",
}


def _tk_ok(root):
    """True if the Tk build is new enough for themed images (Sun Valley needs 8.6+)."""
    try:
        v = str(root.tk.call("info", "patchlevel"))
        major, minor = (int(x) for x in v.split(".")[:2])
        return (major, minor) >= (8, 6)
    except Exception:
        return False


def _families(root):
    try:
        from tkinter import font as tkfont
        return set(tkfont.families(root))
    except Exception:
        return set()


def _init_fonts(root):
    """Create the type scale and re-point the theme's and Tk's own named fonts at the same face."""
    global HAS_ICONS
    from tkinter import font as tkfont
    fams = _families(root)
    if "Segoe UI Variable Text" in fams:                       # Windows 11
        ui, semi = "Segoe UI Variable Text", "Segoe UI Variable Text Semibold"
        title = "Segoe UI Variable Display Semibold"
    elif "Segoe UI" in fams:                                   # Windows 7-10
        ui = "Segoe UI"
        semi = "Segoe UI Semibold" if "Segoe UI Semibold" in fams else "Segoe UI"
        title = semi
    else:                                                      # anything else: Tk's default face
        ui = semi = title = tkfont.nametofont("TkDefaultFont").actual("family")
    bold = "normal" if semi != ui else "bold"                  # no semibold face -> use bold
    mono = "Consolas" if "Consolas" in fams else tkfont.nametofont("TkFixedFont").actual("family")
    icon = "Segoe MDL2 Assets" if "Segoe MDL2 Assets" in fams else (
        "Segoe Fluent Icons" if "Segoe Fluent Icons" in fams else None)
    HAS_ICONS = icon is not None
    spec = {
        F_BODY: (ui, 10, "normal"), F_SMALL: (ui, 9, "normal"), F_STRONG: (semi, 10, bold),
        F_CARD: (semi, 11, bold), F_TITLE: (title, 15, bold), F_BRAND: (semi, 12, bold),
        F_VALUE: (semi, 20, bold), F_OVERLINE: (semi, 8, bold),
        F_MONO: (mono, 10, "normal"), F_MONO_S: (mono, 9, "normal"),
        F_ICON: (icon or ui, 12, "normal"), F_ICON_S: (icon or ui, 10, "normal"),
    }
    keep = []                # tkinter deletes a named font when its Font object is collected: hold them
    for name, (family, size, weight) in spec.items():
        try:
            keep.append(tkfont.Font(root=root, name=name, exists=False, family=family, size=size,
                                    weight=weight))
        except Exception:                                      # already created (themed twice)
            tkfont.Font(root=root, name=name, exists=True).configure(family=family, size=size, weight=weight)
    root._vq_fonts = getattr(root, "_vq_fonts", []) + keep
    # the theme's and Tk's named fonts -> the same face, so every ttk widget follows the scale
    for name, (family, size, weight) in {
        "SunValleyCaptionFont": (ui, 9, "normal"), "SunValleyBodyFont": (ui, 10, "normal"),
        "SunValleyBodyStrongFont": (semi, 10, bold), "SunValleyBodyLargeFont": (ui, 12, "normal"),
        "SunValleySubtitleFont": (semi, 13, bold), "SunValleyTitleFont": (title, 18, bold),
        "TkDefaultFont": (ui, 10, "normal"), "TkTextFont": (ui, 10, "normal"),
        "TkMenuFont": (ui, 10, "normal"), "TkHeadingFont": (semi, 10, bold),
        "TkCaptionFont": (ui, 10, "normal"), "TkSmallCaptionFont": (ui, 9, "normal"),
        "TkTooltipFont": (ui, 9, "normal"), "TkIconFont": (ui, 10, "normal"),
        "TkFixedFont": (mono, 10, "normal"),
    }.items():
        try:
            tkfont.Font(root=root, name=name, exists=True).configure(family=family, size=size, weight=weight)
        except Exception:
            pass


def apply_theme(root):
    """Apply the dark theme to ``root``. Returns the name of what actually loaded
    (``"sun-valley-dark"``, ``"clam-dark"`` or ``"default"``). Never raises."""
    name = "default"
    if _tk_ok(root):
        try:
            import sv_ttk                      # vendored under app/sv_ttk/
            sv_ttk.set_theme("dark", root)
            root.update_idletasks()            # let the theme's own <<ThemeChanged>> setup run first
            _tame_sun_valley(root)
            name = "sun-valley-dark"
        except Exception:
            name = "default"
    try:
        _init_fonts(root)
    except Exception:
        pass
    if name != "sun-valley-dark":
        name = _clam_dark(root)
    _register_styles(root, name)
    try:
        root.configure(background=BACKDROP)
        root.option_add("*Toplevel.background", BACKDROP)
        root.option_add("*Menu.background", RAISED)
        root.option_add("*Menu.foreground", FG)
        root.option_add("*TCombobox*Listbox.font", F_BODY)
        root.option_add("*TCombobox*Listbox.background", RAISED)
        root.option_add("*TCombobox*Listbox.foreground", FG)
        root.option_add("*TCombobox*Listbox.selectBackground", SELBG)
        root.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
    except Exception:
        pass
    return name


def _tame_sun_valley(root):
    """Stop the theme repainting the whole window behind our back.

    Sun Valley calls ``tk_setPalette`` on every ``<<ThemeChanged>>``, and Tk raises that event for
    every ttk style change. From Tk 9 on, ``tk_setPalette`` recolours *every* tk widget - explicit
    colours included - which would flatten the backdrop, the muted captions and the badges to the
    theme's two colours. Let it set the palette once (dark defaults for menus, list boxes and
    dialogs), then switch the repaint off: this module owns the colours from here on."""
    try:
        root.tk.eval("configure_colors")
    except Exception:
        pass
    try:
        root.tk.eval("proc configure_colors {} {}")
    except Exception:
        pass


def _clam_dark(root):
    """Hand-rolled dark ``ttk.Style`` on the ``clam`` base - the fallback when the Sun Valley
    theme can't be loaded. Covers the widgets the window actually uses."""
    try:
        from tkinter import ttk
        st = ttk.Style(root)
        st.theme_use("clam")
        st.configure(".", background=BG, foreground=FG, fieldbackground=RAISED,
                     bordercolor=BORDER, lightcolor=BG, darkcolor=BG,
                     troughcolor=RAISED, insertcolor=FG, focuscolor=ACCENT)
        st.map(".", foreground=[("disabled", FAINT)])
        st.configure("TButton", background=RAISED, foreground=FG, bordercolor=BORDER, focusthickness=1)
        st.map("TButton", background=[("active", "#3a3a3a"), ("pressed", "#454545"), ("disabled", "#232323")],
               foreground=[("disabled", FAINT)])
        st.configure("Accent.TButton", background=ACCENT, foreground="#06121c", bordercolor=ACCENT)
        st.map("Accent.TButton", background=[("active", "#7ad4ff"), ("pressed", "#3fb2ef"),
                                             ("disabled", "#2a3a44")],
               foreground=[("disabled", "#5a6b74")])
        st.configure("TEntry", fieldbackground=RAISED, foreground=FG, bordercolor=BORDER)
        st.configure("TCombobox", fieldbackground=RAISED, foreground=FG, background=RAISED,
                     bordercolor=BORDER, arrowcolor=FG)
        st.map("TCombobox", fieldbackground=[("readonly", RAISED)])
        st.configure("TProgressbar", background=ACCENT, troughcolor=RAISED, bordercolor=BORDER)
        st.configure("Vertical.TScrollbar", background=RAISED, troughcolor=BG, bordercolor=BG, arrowcolor=MUTED)
        return "clam-dark"
    except Exception:
        return "default"


def _register_styles(root, theme):
    """The named styles the window uses, on top of either theme."""
    try:
        from tkinter import ttk
        st = ttk.Style(root)
        st.configure(".", font=F_BODY, background=BG, foreground=FG)
        st.configure("TLabel", background=BG, foreground=FG, font=F_BODY)
        st.configure("TFrame", background=BG)
        # buttons: a comfortable hit target, never a fixed character width
        st.configure("TButton", padding=(12, 4, 12, 5), font=F_BODY)
        st.configure("Accent.TButton", padding=(14, 4, 14, 5), font=F_STRONG)
        st.configure("Danger.TButton", padding=(14, 4, 14, 5), font=F_STRONG, foreground=DANGER)
        st.map("Danger.TButton", foreground=[("disabled", "#6a6a6a"), ("pressed", "#ff9a9a")])
        st.configure("Small.TButton", padding=(8, 2, 8, 3), font=F_SMALL)
        # text styles
        st.configure("Muted.TLabel", foreground=MUTED)
        st.configure("Small.TLabel", foreground=MUTED, font=F_SMALL)
        st.configure("Field.TLabel", foreground=FG2)
        st.configure("Strong.TLabel", font=F_STRONG)
        st.configure("CardTitle.TLabel", font=F_CARD)
        st.configure("Mono.TLabel", font=F_MONO)
        st.configure("Value.TLabel", font=F_VALUE)
        # toggles
        st.configure("TCheckbutton", font=F_BODY, padding=(2, 3))
        st.configure("TRadiobutton", font=F_BODY, padding=(2, 3))
        st.configure("TEntry", padding=(8, 3, 6, 4))
        st.configure("TCombobox", padding=(8, 3, 0, 4))
        st.configure("Sash", sashthickness=6, gripcount=0)
        st.configure("TPanedwindow", background=BACKDROP)
    except Exception:
        pass


# -- tk (non-ttk) widget helpers -----------------------------------------------------------
def style_log(text):
    """Colour the output ``Text`` (a tk widget the ttk theme never touches) and its severity tags."""
    try:
        text.configure(background=LOG_BG, foreground=LOG_FG, insertbackground=LOG_FG,
                       highlightthickness=0, borderwidth=0, relief="flat", font=F_MONO_S,
                       selectbackground=SELBG, selectforeground="#ffffff", padx=12, pady=8)
        for tag, col in LOG_TAGS:
            text.tag_config(tag, foreground=col)
    except Exception:
        pass


def style_readonly_text(text):
    """Colour a read-only report ``Text`` box (the patch report)."""
    try:
        text.configure(background=LOG_BG, foreground=LOG_FG, insertbackground=LOG_FG,
                       highlightthickness=1, highlightbackground=BORDER, highlightcolor=BORDER,
                       borderwidth=0, relief="flat", font=F_MONO_S, padx=10, pady=8,
                       selectbackground=SELBG, selectforeground="#ffffff")
    except Exception:
        pass


# -- window chrome -------------------------------------------------------------------------
def dark_titlebar(win):
    """Ask Windows for a dark title bar on this toplevel (Windows 10 1809+ / 11). Best-effort."""
    try:
        import ctypes
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        val = ctypes.c_int(1)
        for attr in (20, 19):                # DWMWA_USE_IMMERSIVE_DARK_MODE (19 before build 18985)
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val),
                                                          ctypes.sizeof(val)) == 0:
                return True
    except Exception:
        pass
    return False


APP_USER_MODEL_ID = "VQ_Flasher"   # the taskbar identity; VQ_Flasher.lnk carries the same one, so a pinned
                                  # shortcut and the running window share one taskbar button


def set_app_id(app_id=APP_USER_MODEL_ID):
    """Give the process its own taskbar identity, so the taskbar shows this program's icon
    instead of grouping it under python.exe. Call before the first window exists."""
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


# -- app icon ------------------------------------------------------------------------------
_ICON_SIZES = (16, 24, 32, 48, 64)
_BOLT = ((0.585, 0.11), (0.25, 0.57), (0.465, 0.57), (0.40, 0.89), (0.75, 0.415), (0.53, 0.415))


def _render_icon_png(size, ss=4):
    """The app icon as PNG bytes: an accent-blue rounded tile with a white lightning bolt,
    anti-aliased by ``ss`` x ``ss`` supersampling. Pure Python (struct + zlib)."""
    rad = 0.22
    top, bot = (0x6b, 0xd2, 0xff), (0x23, 0x8f, 0xdc)

    def in_tile(x, y):
        cx = min(max(x, rad), 1 - rad); cy = min(max(y, rad), 1 - rad)
        return (x - cx) ** 2 + (y - cy) ** 2 <= rad * rad

    def in_bolt(x, y):
        inside, n = False, len(_BOLT)
        for i in range(n):
            x1, y1 = _BOLT[i]; x2, y2 = _BOLT[(i + 1) % n]
            if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
                inside = not inside
        return inside

    raw = bytearray()
    n = float(size * ss)
    for py in range(size):
        raw.append(0)
        for px in range(size):
            a = r = g = b = 0
            for sy in range(ss):
                y = (py * ss + sy + 0.5) / n
                for sx in range(ss):
                    x = (px * ss + sx + 0.5) / n
                    if not in_tile(x, y):
                        continue
                    a += 1
                    if in_bolt(x, y):
                        r += 255; g += 255; b += 255
                    else:
                        r += top[0] + (bot[0] - top[0]) * y
                        g += top[1] + (bot[1] - top[1]) * y
                        b += top[2] + (bot[2] - top[2]) * y
            if a:
                raw += bytes((int(r / a), int(g / a), int(b / a), int(255 * a / (ss * ss))))
            else:
                raw += b"\x00\x00\x00\x00"

    return _png_rgba(size, size, raw)


def _png_rgba(width, height, raw):
    """PNG bytes from filter-byte-prefixed RGBA rows (pure Python: struct + zlib)."""
    import struct, zlib

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b""))


# -- check boxes -----------------------------------------------------------------------------
def _hex_rgb(c):
    return int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)


def _render_check_png(kind, size=16, ss=4):
    """One check-box state as an anti-aliased RGBA PNG: 'off', 'off_hover', 'on', 'partial'."""
    rad, s = 3.0, float(size)
    edge = _hex_rgb(FG2 if kind == "off_hover" else MUTED)
    fill, ink = _hex_rgb(ACCENT), (0x08, 0x14, 0x1d)
    tick = ((0.24 * s, 0.53 * s), (0.42 * s, 0.70 * s), (0.77 * s, 0.31 * s))

    def in_round(x, y, inset, r):
        lo, hi = inset + r, s - inset - r
        cx, cy = min(max(x, lo), hi), min(max(y, lo), hi)
        return (x - cx) ** 2 + (y - cy) ** 2 <= r * r

    def near_seg(x, y, a, b, half):
        (x1, y1), (x2, y2) = a, b
        dx, dy = x2 - x1, y2 - y1
        t = max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / (dx * dx + dy * dy)))
        return (x - x1 - t * dx) ** 2 + (y - y1 - t * dy) ** 2 <= half * half

    raw = bytearray()
    for py in range(size):
        raw.append(0)
        for px in range(size):
            a = r = g = b = 0
            for sy in range(ss):
                y = py + (sy + 0.5) / ss
                for sx in range(ss):
                    x = px + (sx + 0.5) / ss
                    if not in_round(x, y, 0.0, rad):
                        continue
                    if kind in ("off", "off_hover"):
                        if in_round(x, y, 1.0, rad - 1.0):
                            continue                      # hollow: only the 1 px rim is drawn
                        col = edge
                    elif kind == "on":
                        col = ink if (near_seg(x, y, tick[0], tick[1], 0.85) or
                                      near_seg(x, y, tick[1], tick[2], 0.85)) else fill
                    else:                                 # partial: a dash
                        col = ink if (0.25 * s <= x <= 0.75 * s and abs(y - s / 2.0) <= 0.9) else fill
                    a += 1; r += col[0]; g += col[1]; b += col[2]
            if a:
                raw += bytes((r // a, g // a, b // a, 255 * a // (ss * ss)))
            else:
                raw += b"\x00\x00\x00\x00"
    return _png_rgba(size, size, raw)


def check_images(widget):
    """The check-box images for this Tk root: {'off', 'off_hover', 'on', 'partial'} -> PhotoImage,
    drawn once and cached on the root. An empty dict if they cannot be made (the caller then
    falls back to text glyphs)."""
    try:
        root = widget._root()
        imgs = getattr(root, "_vq_checks", None)
        if imgs is None:
            import base64
            import tkinter as tk
            imgs = {k: tk.PhotoImage(master=root, data=base64.b64encode(_render_check_png(k)))
                    for k in ("off", "off_hover", "on", "partial")}
            root._vq_checks = imgs
        return imgs
    except Exception:
        return {}


def set_app_icon(root):
    """Give the window (and every later Toplevel) the app icon. The PNGs live in app/assets/;
    any that are missing are drawn once and saved there. Best-effort."""
    try:
        import tkinter as tk
        folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
        imgs = []
        for size in reversed(_ICON_SIZES):
            path = os.path.join(folder, "icon_%d.png" % size)
            if not os.path.exists(path):
                data = _render_icon_png(size)
                try:
                    os.makedirs(folder, exist_ok=True)
                    with open(path, "wb") as fh:
                        fh.write(data)
                except Exception:
                    imgs.append(tk.PhotoImage(master=root, data=data))
                    continue
            imgs.append(tk.PhotoImage(master=root, file=path))
        root._vq_icons = imgs                  # keep references alive
        root.iconphoto(True, *imgs)
    except Exception:
        pass
