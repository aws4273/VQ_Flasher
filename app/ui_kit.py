"""Building blocks of the VQ_Flasher window: cards, wrapping text, flowing button rows, callouts,
badges, property lists, the navigation rail, slim scrollbars and a scrolling page area.

Layout rules these widgets exist to enforce:
  * text never truncates - ``WrapLabel`` re-wraps to whatever width it is given;
  * rows of buttons never run off the edge - ``Flow`` wraps them onto the next line;
  * nothing has a fixed character width - widgets take their natural size and grids stretch.

Colours and fonts come from ui_theme. ttk widgets may only sit on ``T.BG`` surfaces (cards,
bars); the darker backdrop carries plain tk widgets (see ui_theme's docstring).
"""

import tkinter as tk
from tkinter import ttk

import ui_theme as T


# ---- text ---------------------------------------------------------------------------------
class WrapLabel(tk.Label):
    """A left-aligned label that wraps to its own width, so it can never be cut off.
    Pack it with fill='x' (or grid it sticky='ew') so its width follows its container."""

    def __init__(self, parent, text="", fg=T.FG, bg=T.BG, font=T.F_BODY, **kw):
        super().__init__(parent, text=text, fg=fg, bg=bg, font=font, justify="left", anchor="w",
                         bd=0, padx=0, pady=0, highlightthickness=0, **kw)
        self._wrap_w = None
        self.bind("<Configure>", self._on_configure, add="+")

    def _on_configure(self, e):
        w = max(40, e.width)
        if w != self._wrap_w:
            self._wrap_w = w
            self.configure(wraplength=w)


def caption(parent, text, bg=T.BG, fg=T.MUTED, **kw):
    """Small muted helper text that wraps."""
    return WrapLabel(parent, text=text, fg=fg, bg=bg, font=T.F_SMALL, **kw)


def bullets(parent, items, bg=T.BG, fg=T.FG2, font=T.F_BODY, gap=4, numbered=False):
    """A bulleted (or numbered) list whose items wrap with a hanging indent. Returns the frame."""
    f = tk.Frame(parent, bg=bg)
    f.columnconfigure(1, weight=1)
    for i, text in enumerate(items):
        tk.Label(f, text=("%d." % (i + 1) if numbered else "•"), fg=T.MUTED, bg=bg, font=font, bd=0,
                 padx=0, pady=0).grid(row=i, column=0, sticky="nw", padx=(0, 10 if numbered else 8),
                                      pady=(0, gap))
        WrapLabel(f, text=text, fg=fg, bg=bg, font=font).grid(row=i, column=1, sticky="ew", pady=(0, gap))
    return f


def hairline(parent, color=T.BORDER, vertical=False):
    return tk.Frame(parent, bg=color, width=1 if vertical else 0, height=0 if vertical else 1,
                    bd=0, highlightthickness=0)


def icon_label(parent, name, fg=T.FG2, bg=T.BG, small=False):
    """A label showing one icon glyph (empty when the icon font is not installed)."""
    return tk.Label(parent, text=(T.ICON.get(name, "") if T.HAS_ICONS else ""), fg=fg, bg=bg,
                    font=(T.F_ICON_S if small else T.F_ICON), bd=0, padx=0, pady=0)


# ---- containers ----------------------------------------------------------------------------
class Card(tk.Frame):
    """A titled surface. ``card.body`` holds the content; ``card.actions`` is the right end of the
    title row (for the card's own buttons)."""

    def __init__(self, parent, title=None, note=None, pad=16):
        super().__init__(parent, bg=T.BORDER, bd=0, highlightthickness=0)
        inner = tk.Frame(self, bg=T.BG, bd=0, highlightthickness=0)
        inner.pack(fill="both", expand=True, padx=1, pady=1)
        self.inner = inner
        self.actions = None
        if title:
            head = tk.Frame(inner, bg=T.BG)
            head.pack(fill="x", padx=pad, pady=(12, 0))
            head.columnconfigure(0, weight=1)
            left = tk.Frame(head, bg=T.BG)
            left.grid(row=0, column=0, sticky="ew")
            tk.Label(left, text=title, fg=T.FG, bg=T.BG, font=T.F_CARD, bd=0, padx=0, pady=0,
                     anchor="w").pack(fill="x")
            if note:
                caption(left, note).pack(fill="x", pady=(1, 0))
            self.actions = tk.Frame(head, bg=T.BG)
            self.actions.grid(row=0, column=1, sticky="e", padx=(12, 0))
        self.body = tk.Frame(inner, bg=T.BG, bd=0, highlightthickness=0)
        self.body.pack(fill="both", expand=True, padx=pad, pady=(10 if title else pad, pad - 2))

    def divider(self, pady=(10, 10)):
        """A hairline across the card body, between two sections."""
        h = hairline(self.body)
        h.pack(fill="x", pady=pady)
        return h


class Flow(tk.Frame):
    """Lays its children out left to right and wraps onto further lines when the width runs out
    (so a row of buttons is never clipped). Create children with the Flow as parent, then add()."""

    def __init__(self, parent, bg=T.BG, gap=8, rowgap=6, align="left"):
        super().__init__(parent, bg=bg, bd=0, highlightthickness=0, height=1, width=1)
        self._items, self._gap, self._rowgap, self._align = [], gap, rowgap, align
        self._h = None
        self.bind("<Configure>", lambda e: self._relayout(), add="+")

    def add(self, widget, gap_before=0):
        self._items.append((widget, gap_before))
        self.after_idle(self._relayout)
        return widget

    def clear(self):
        for w, _g in self._items:
            try:
                w.destroy()
            except Exception:
                pass
        self._items = []
        self.after_idle(self._relayout)

    def _relayout(self):
        try:
            width = self.winfo_width()
        except Exception:
            return
        if width <= 1:
            width = max(self.winfo_reqwidth(), 1)
        rows, row, x = [], [], 0
        for w, extra in self._items:
            try:
                iw, ih = w.winfo_reqwidth(), w.winfo_reqheight()
            except Exception:
                continue
            lead = (self._gap + extra) if row else 0
            if row and x + lead + iw > width:
                rows.append(row); row, x, lead = [], 0, 0
            row.append((w, x + lead, iw, ih))
            x += lead + iw
        if row:
            rows.append(row)
        y = 0
        for r in rows:
            rh = max(ih for _w, _x, _iw, ih in r)
            shift = (width - (r[-1][1] + r[-1][2])) if self._align == "right" else 0
            for w, wx, _iw, ih in r:
                w.place(x=wx + max(0, shift), y=y + (rh - ih) // 2)
            y += rh + self._rowgap
        h = max(1, y - self._rowgap) if rows else 1
        if h != self._h:
            self._h = h
            self.configure(height=h)


class Callout(tk.Frame):
    """A tinted notice with a coloured edge and an icon: kind = info | ok | warn | danger."""

    def __init__(self, parent, kind="info", text="", title=None):
        tint, col = T.TINT.get(kind, T.TINT["info"])
        super().__init__(parent, bg=tint, bd=0, highlightthickness=0)
        self._tint = tint
        self._bar = tk.Frame(self, bg=col, width=3)
        self._bar.pack(side="left", fill="y")
        self._icon = icon_label(self, kind, fg=col, bg=tint)
        self._icon.pack(side="left", anchor="n", padx=(12, 0), pady=10)
        box = tk.Frame(self, bg=tint)
        box.pack(side="left", fill="both", expand=True, padx=(10, 14), pady=9)
        self._title = None
        if title:
            self._title = WrapLabel(box, text=title, fg=T.FG, bg=tint, font=T.F_STRONG)
            self._title.pack(fill="x")
        self._text = WrapLabel(box, text=text, fg=T.FG2, bg=tint, font=T.F_BODY)
        self._text.pack(fill="x")
        self._box = box

    def set(self, kind=None, text=None, title=None):
        if kind:
            tint, col = T.TINT.get(kind, T.TINT["info"])
            for w in (self, self._box, self._icon, self._text) + ((self._title,) if self._title else ()):
                w.configure(bg=tint)
            self._bar.configure(bg=col)
            self._icon.configure(fg=col, text=(T.ICON.get(kind, "") if T.HAS_ICONS else ""))
        if text is not None:
            self._text.configure(text=text)
        if title is not None and self._title is not None:
            self._title.configure(text=title)


class ConfirmDialog(tk.Toplevel):
    """A modal question in the program's own style (not the grey Windows message box): a dark title
    bar, an icon and heading, a short line, an optional bullet list, an optional callout, and a footer
    with Cancel and the confirm button.

        ok = ConfirmDialog(root, "Write full", "Write calibration and program?", ...).show()

    Cancel has the keyboard focus, Esc and the close box cancel, and show() returns True only when the
    confirm button was pressed. A dangerous action uses confirm_style="Danger.TButton"."""

    WIDTH = 460          # px: the card's width; every text line wraps inside it

    def __init__(self, parent, window_title, heading, text="", bullets_=(), callout=None, kind="warn",
                 confirm="OK", confirm_style="TButton", cancel="Cancel"):
        top = parent.winfo_toplevel()
        super().__init__(top, bg=T.BG)
        self.withdraw()
        self.result = False
        self.title(window_title)
        self.resizable(False, False)
        self.transient(top)
        self.configure(bg=T.BG)
        tw = self.WIDTH - 2 * 24                         # text width inside the side padding
        body = tk.Frame(self, bg=T.BG)
        body.pack(fill="x", padx=24, pady=(22, 18))
        head = tk.Frame(body, bg=T.BG)
        head.pack(fill="x")
        col = T.TINT.get(kind, T.TINT["info"])[1]
        ic = icon_label(head, kind, fg=col, bg=T.BG)
        if ic.cget("text"):
            ic.configure(font=T.F_TITLE)
            ic.pack(side="left", anchor="n", padx=(0, 12), pady=(1, 0))
            tw_head = tw - 36
        else:
            tw_head = tw
        tk.Label(head, text=heading, fg=T.FG, bg=T.BG, font=T.F_CARD, justify="left", anchor="w", bd=0,
                 padx=0, pady=0, wraplength=tw_head).pack(side="left", fill="x", expand=True)
        if text:
            tk.Label(body, text=text, fg=T.FG2, bg=T.BG, font=T.F_BODY, justify="left", anchor="w", bd=0,
                     padx=0, pady=0, wraplength=tw).pack(fill="x", pady=(10, 0))
        if bullets_:
            lst = tk.Frame(body, bg=T.BG)
            lst.pack(fill="x", pady=(8, 0))
            lst.columnconfigure(1, weight=1)
            for i, item in enumerate(bullets_):
                tk.Label(lst, text="•", fg=T.MUTED, bg=T.BG, font=T.F_BODY, bd=0, padx=0, pady=0).grid(
                    row=i, column=0, sticky="nw", padx=(2, 8), pady=(0, 3))
                tk.Label(lst, text=item, fg=T.FG, bg=T.BG, font=T.F_BODY, justify="left", anchor="w", bd=0,
                         padx=0, pady=0, wraplength=tw - 20).grid(row=i, column=1, sticky="ew", pady=(0, 3))
        if callout:
            c_title, c_text = callout
            box = Callout(body, kind, c_text, title=c_title)
            box.pack(fill="x", pady=(14, 0))
            for w in (box._text,) + ((box._title,) if box._title else ()):
                w.configure(wraplength=tw - 60)          # first layout; WrapLabel re-wraps to its width after
        hairline(self).pack(fill="x")
        foot = tk.Frame(self, bg=T.BG)                   # ttk buttons belong on T.BG (module docstring)
        foot.pack(fill="x")
        self.confirm_btn = ttk.Button(foot, text=confirm, style=confirm_style, command=self._ok)
        self.cancel_btn = ttk.Button(foot, text=cancel, command=self._cancel)
        self.confirm_btn.pack(side="right", padx=(8, 24), pady=14)
        self.cancel_btn.pack(side="right", pady=14)
        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self.bind("<Escape>", lambda e: self._cancel())
        for b in (self.confirm_btn, self.cancel_btn):
            b.bind("<Return>", lambda e, b=b: b.invoke())
        self.update_idletasks()
        w = max(self.WIDTH, self.winfo_reqwidth())
        h = self.winfo_reqheight()
        try:
            x = top.winfo_rootx() + (top.winfo_width() - w) // 2
            y = top.winfo_rooty() + max(0, (top.winfo_height() - h) // 3)
        except Exception:
            x, y = 200, 200
        self.geometry("%dx%d+%d+%d" % (w, h, max(0, x), max(0, y)))
        T.dark_titlebar(self)

    def _ok(self):
        self.result = True
        self._close()

    def _cancel(self):
        self.result = False
        self._close()

    def _close(self):
        try:
            self.grab_release()
        except Exception:
            pass
        self.destroy()

    def show(self, wait=True):
        """Show it modal over its window. With wait=True (normal use) returns True/False when it closes."""
        self.deiconify()
        self.lift()
        try:
            self.grab_set()
        except Exception:
            pass
        self.cancel_btn.focus_set()
        if wait:
            self.wait_window()
            return self.result
        return None


class Badge(tk.Label):
    """A small status pill: kind = ok | warn | danger | info | muted."""

    def __init__(self, parent, text="", kind="muted"):
        super().__init__(parent, font=T.F_SMALL, bd=0, padx=8, pady=1, highlightthickness=0)
        self.set(text, kind)

    def set(self, text, kind="muted"):
        tint, col = T.TINT.get(kind, T.TINT["muted"])
        self.configure(text=text, bg=tint, fg=col)


class Chip(tk.Label):
    """A monospaced token (a trouble code, an id)."""

    def __init__(self, parent, text, fg=T.FG, bg=T.RAISED):
        super().__init__(parent, text=text, fg=fg, bg=bg, font=T.F_MONO, bd=0, padx=8, pady=2)


class ValueField(tk.Entry):
    """A read-only value the user can still select and copy (looks like plain text)."""

    def __init__(self, parent, textvariable, mono=False, bg=T.BG):
        super().__init__(parent, textvariable=textvariable, state="readonly", relief="flat", bd=0,
                         readonlybackground=bg, fg=T.FG, font=(T.F_MONO if mono else T.F_BODY),
                         highlightthickness=0, selectbackground=T.SELBG, selectforeground="#ffffff",
                         insertwidth=0, cursor="arrow", takefocus=0)


class PropertyList(tk.Frame):
    """Label / value rows, in one column or two depending on the width available.
    add(key, label) returns the row's StringVar; set(key, text) updates it. A row can instead
    hold any widget (add_widget), e.g. a Badge."""

    TWO_COL_MIN = 620

    def __init__(self, parent, bg=T.BG, label_width=96, empty="–"):
        super().__init__(parent, bg=bg, bd=0, highlightthickness=0)
        self._bg, self._lw, self._empty = bg, label_width, empty
        self._rows, self.vars = [], {}
        self._cols = None
        self.bind("<Configure>", self._on_configure, add="+")

    def add(self, key, label, mono=False, wrap=False):
        """A text row. Short ids stay selectable (copy with Ctrl+C); ``wrap=True`` is for values
        that can be long - they wrap onto further lines instead of being cut off."""
        var = tk.StringVar(value=self._empty)
        self.vars[key] = var
        cell = tk.Frame(self, bg=self._bg)
        lab = tk.Label(cell, text=label, fg=T.MUTED, bg=self._bg, font=T.F_BODY, anchor="w",
                       bd=0, padx=0, pady=0)
        if wrap:
            val = WrapLabel(cell, fg=T.FG, bg=self._bg, font=(T.F_MONO if mono else T.F_BODY),
                            textvariable=var)
        else:
            val = ValueField(cell, var, mono=mono, bg=self._bg)
        self._finish(cell, lab, val)
        return var

    def add_widget(self, key, label, make):
        """make(parent) -> widget placed where the value would be. Returns the widget."""
        cell = tk.Frame(self, bg=self._bg)
        lab = tk.Label(cell, text=label, fg=T.MUTED, bg=self._bg, font=T.F_BODY, anchor="w",
                       bd=0, padx=0, pady=0)
        holder = tk.Frame(cell, bg=self._bg)
        w = make(holder)
        w.pack(side="left")
        self._finish(cell, lab, holder)
        return w

    def _finish(self, cell, lab, val):
        cell.columnconfigure(1, weight=1)
        cell.grid_columnconfigure(0, minsize=self._lw)
        lab.grid(row=0, column=0, sticky="nw", padx=(0, 12))
        val.grid(row=0, column=1, sticky="new")
        self._rows.append(cell)
        self._cols = None
        self.after_idle(self._regrid)

    def set(self, key, text):
        if key in self.vars:
            self.vars[key].set(text if (text not in (None, "")) else self._empty)

    def _on_configure(self, e):
        self._regrid(e.width)

    def _regrid(self, width=None):
        try:
            width = width or self.winfo_width()
        except Exception:
            return
        cols = 2 if width >= self.TWO_COL_MIN else 1
        if cols == self._cols:
            return
        self._cols = cols
        n = len(self._rows)
        per = (n + cols - 1) // cols
        for c in range(2):
            self.columnconfigure(c, weight=(1 if c < cols else 0), uniform=("p" if c < cols else ""))
        for i, cell in enumerate(self._rows):
            c, r = (i // per, i % per) if cols == 2 else (0, i)
            cell.grid(row=r, column=c, sticky="new", padx=((0, 24) if (cols == 2 and c == 0) else 0), pady=3)


class OptionRow(tk.Frame):
    """A title + one-line description on the left, a control on the right (the row's action)."""

    def __init__(self, parent, title, desc, bg=T.BG):
        super().__init__(parent, bg=bg, bd=0, highlightthickness=0)
        self.columnconfigure(0, weight=1)
        tk.Label(self, text=title, fg=T.FG, bg=bg, font=T.F_STRONG, anchor="w", bd=0, padx=0,
                 pady=0).grid(row=0, column=0, sticky="ew")
        self.desc = caption(self, desc, bg=bg)
        self.desc.grid(row=1, column=0, sticky="ew", pady=(1, 0))
        self.side = tk.Frame(self, bg=bg)
        self.side.grid(row=0, column=1, rowspan=2, sticky="e", padx=(16, 0))


# ---- inputs ---------------------------------------------------------------------------------
class Check(tk.Frame):
    """A compact check box: a small box and a label that wraps. Click anywhere on the row, or
    press Space when it has the keyboard focus.

    Bound to a BooleanVar (``variable``), or - with no variable - a tri-state group header
    driven by ``set_state(0 | 1 | 2)`` (none / all / some) whose click only calls ``command``."""

    def __init__(self, parent, text, variable=None, command=None, bg=T.BG, fg=T.FG2, font=T.F_BODY):
        super().__init__(parent, bg=bg, bd=0, highlightthickness=1, highlightbackground=bg,
                         highlightcolor=T.ACCENT, takefocus=1, cursor="hand2")
        self._bg, self._fg, self._var, self._cmd = bg, fg, variable, command
        self._state, self._hover = 0, False
        self._imgs = T.check_images(self)
        self.columnconfigure(1, weight=1)
        self._box = tk.Label(self, bg=bg, bd=0, padx=0, pady=0, highlightthickness=0)
        self._box.grid(row=0, column=0, sticky="n", padx=(2, 8), pady=3)
        self._text = WrapLabel(self, text=text, fg=fg, bg=bg, font=font)
        self._text.grid(row=0, column=1, sticky="ew", pady=1)
        self._note, self._tip = None, None
        for w in (self, self._box, self._text):
            w.bind("<Button-1>", self._click, add="+")
            w.bind("<Enter>", lambda e: self._set_hover(True), add="+")
            w.bind("<Leave>", lambda e: self._set_hover(False), add="+")
        self.bind("<Key-space>", self._click)
        self._trace = None
        if variable is not None:
            self._state = 1 if variable.get() else 0
            self._trace = variable.trace_add("write", self._on_var)
            self.bind("<Destroy>", self._on_destroy, add="+")
        self._paint()

    def set_note(self, text):
        """Muted text at the right end of the row (a count, say)."""
        if self._note is None:
            self._note = tk.Label(self, fg=T.FAINT, bg=self._bg, font=T.F_SMALL, bd=0, padx=0, pady=0)
            self._note.grid(row=0, column=2, sticky="ne", padx=(8, 4), pady=2)
            self._note.bind("<Button-1>", self._click, add="+")
            if self._tip is not None:
                self._tip.attach(self._note)
        self._note.configure(text=text)

    def set_tip(self, text, title=None):
        """Describe the row: a card (``title`` in bold over ``text``) that appears under the row
        while the pointer rests anywhere on it."""
        if text and self._tip is None:
            self._tip = Tooltip(self, text, delay=500, title=title, wrap=TIP_WRAP, side="below",
                                inset=26, also=tuple(w for w in (self._box, self._text, self._note) if w))

    def set_state(self, state):
        if state != self._state:
            self._state = state
            self._paint()

    def _on_var(self, *_):
        try:
            self.set_state(1 if self._var.get() else 0)
        except Exception:
            pass

    def _on_destroy(self, e):
        if e.widget is self and self._trace is not None:
            try:
                self._var.trace_remove("write", self._trace)
            except Exception:
                pass
            self._trace = None

    def _click(self, _e=None):
        if self._tip is not None:
            self._tip.dismiss()
        if self._var is not None:
            self._var.set(not self._var.get())
        if self._cmd:
            self._cmd()
        return "break"

    def _set_hover(self, on):
        if on != self._hover:
            self._hover = on
            self._paint()

    def _paint(self):
        name = ("on", "partial")[self._state - 1] if self._state else ("off_hover" if self._hover else "off")
        img = self._imgs.get(name)
        if img is not None:
            self._box.configure(image=img)
        else:                                    # no images: plain glyphs
            self._box.configure(text=("☐", "☑", "▣")[self._state], font=T.F_BODY,
                                fg=(T.ACCENT if self._state else T.MUTED))
        self._text.configure(fg=(T.FG if (self._hover or self._state) else self._fg))


def entry(parent, var, width=None, mono=False, **kw):
    e = ttk.Entry(parent, textvariable=var, font=(T.F_MONO if mono else T.F_BODY), **kw)
    if width:
        e.configure(width=width)
    return e


def show_tail(entry_widget, var):
    """Keep the end of a long value in view (a path's file name) while the field is not being
    edited, so a narrow window shows '...\\name.bin' rather than the drive and folders."""
    def tail(*_):
        try:
            if entry_widget.focus_get() is not entry_widget:
                entry_widget.xview_moveto(1.0)
        except Exception:
            pass
    var.trace_add("write", lambda *_: entry_widget.after_idle(tail))
    entry_widget.bind("<Configure>", tail, add="+")
    entry_widget.bind("<FocusOut>", tail, add="+")
    entry_widget.after_idle(tail)


def placeholder(entry_widget, var, text, field_bg="#292929"):
    """Grey hint text shown inside an empty, unfocused entry."""
    lab = tk.Label(entry_widget, text=text, fg=T.FAINT, bg=field_bg, font=T.F_BODY, bd=0, padx=0,
                   pady=0, cursor="xterm")

    def refresh(*_):
        try:
            if var.get() or entry_widget.focus_get() is entry_widget:
                lab.place_forget()
            else:
                lab.place(x=9, rely=0.5, anchor="w")
        except Exception:
            pass
    lab.bind("<Button-1>", lambda e: entry_widget.focus_set())
    entry_widget.bind("<FocusIn>", refresh, add="+")
    entry_widget.bind("<FocusOut>", refresh, add="+")
    var.trace_add("write", refresh)
    entry_widget.after_idle(refresh)
    return lab


TIP_WRAP = 340          # px: text width of a description card


def _screen_area(widget, x, y):
    """(left, top, right, bottom) of the usable area of the monitor that holds the point x, y."""
    try:
        import ctypes
        from ctypes import wintypes

        class _MonitorInfo(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                        ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

        user32 = ctypes.WinDLL("user32")
        user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
        user32.MonitorFromPoint.restype = wintypes.HANDLE
        user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MonitorInfo)]
        mon = user32.MonitorFromPoint(wintypes.POINT(int(x), int(y)), 2)     # 2 = the nearest monitor
        info = _MonitorInfo()
        info.cbSize = ctypes.sizeof(_MonitorInfo)
        if mon and user32.GetMonitorInfoW(mon, ctypes.byref(info)):
            r = info.rcWork
            if r.right > r.left and r.bottom > r.top:
                return r.left, r.top, r.right, r.bottom
    except Exception:
        pass
    left, top = widget.winfo_vrootx(), widget.winfo_vrooty()
    return left, top, left + widget.winfo_vrootwidth(), top + widget.winfo_vrootheight()


class Tooltip:
    """A hint shown after the pointer rests on a widget.

    Plain use is a one-line hint beside the widget. With ``title`` and/or ``wrap`` it is a
    description card - a bold title over text wrapped to ``wrap`` pixels - shown under the widget
    (``side="below"``, starting ``inset`` pixels in from its left edge). ``also`` lists child
    widgets that take the clicks and wheel turns meant for the widget.

    The whole widget counts as one area: moving between its parts neither hides the hint nor
    restarts the wait. The hint stays on the monitor it belongs to, is never placed under the
    pointer, and goes away on a click, a wheel turn, or when the pointer has left."""

    def __init__(self, widget, text, delay=450, title=None, wrap=0, side="right", inset=0, also=()):
        self.widget, self.text, self.delay = widget, text, delay
        self.title, self.wrap, self.side, self.inset = title, wrap, side, inset
        self._after, self._watch, self._tip, self._muted = None, None, None, False
        widget.bind("<Destroy>", self._on_destroy, add="+")
        for w in (widget,) + tuple(also):
            self.attach(w)

    def attach(self, w):
        """Make ``w`` (the widget itself, or a child that covers part of it) part of the area."""
        w.bind("<Enter>", self._enter, add="+")
        w.bind("<Leave>", self._leave, add="+")
        w.bind("<ButtonPress>", self._press, add="+")
        w.bind("<MouseWheel>", self._press, add="+")

    # -- pointer ---------------------------------------------------------------------------
    def _inside(self):
        """Is the pointer over the widget or one of its children, and nothing else?"""
        try:
            w = self.widget
            if not w.winfo_viewable():
                return False
            under = w.winfo_containing(*w.winfo_pointerxy())
            while under is not None:
                if under is w:
                    return True
                if isinstance(under, (tk.Toplevel, tk.Tk)):
                    break
                under = under.master
        except Exception:
            pass
        return False

    def _enter(self, _e=None):
        if self._tip is None and self._after is None and not self._muted:
            try:
                self._after = self.widget.after(self.delay, self._show)
            except Exception:
                self._after = None

    def _leave(self, _e=None):
        if not self._inside():                 # still inside = only moved onto another part of it
            self._muted = False
            self._hide()

    def _press(self, _e=None):
        self.dismiss()

    def dismiss(self):
        """Hide the hint and keep it away until the pointer has left the widget and come back.
        (A widget whose own click binding stops the event calls this itself.)"""
        self._muted = True
        self._hide()

    def _on_destroy(self, e):
        if e.widget is self.widget:
            self._hide()

    def _watch_pointer(self):
        """Safety net while the hint is up: a scroll or a window switch moves the widget out from
        under the pointer without any <Leave>."""
        self._watch = None
        if self._tip is None:
            return
        if not self._inside():
            self._muted = False
            self._hide()
            return
        try:
            self._watch = self.widget.after(120, self._watch_pointer)
        except Exception:
            self._hide()

    # -- the hint --------------------------------------------------------------------------
    def _hide(self):
        for name in ("_after", "_watch"):
            job = getattr(self, name)
            if job is not None:
                try:
                    self.widget.after_cancel(job)
                except Exception:
                    pass
                setattr(self, name, None)
        if self._tip is not None:
            try:
                self._tip.destroy()
            except Exception:
                pass
            self._tip = None

    def _show(self):
        self._after = None
        text = self.text() if callable(self.text) else self.text
        if not text or self._tip is not None or not self._inside():
            return
        tip = None
        try:
            tip = tk.Toplevel(self.widget.winfo_toplevel())
            tip.withdraw()
            tip.wm_overrideredirect(True)
            tip.configure(bg=T.POP_BORDER)
            try:
                tip.wm_attributes("-topmost", True)
            except Exception:
                pass
            card = bool(self.title or self.wrap)
            body = tk.Frame(tip, bg=T.RAISED, bd=0)
            body.pack(padx=1, pady=1)
            padx, pady = ((12, 10) if card else (8, 4))
            if self.title:
                tk.Label(body, text=self.title, fg=T.FG, bg=T.RAISED, font=T.F_STRONG, bd=0, padx=0,
                         pady=0, justify="left", anchor="w", wraplength=(self.wrap or 0)
                         ).pack(fill="x", padx=padx, pady=(pady, 0))
            tk.Label(body, text=text, fg=(T.FG2 if self.title else T.FG), bg=T.RAISED,
                     font=(T.F_BODY if card else T.F_SMALL), bd=0, padx=0, pady=0, justify="left",
                     anchor="w", wraplength=(self.wrap or 0)
                     ).pack(fill="x", padx=padx, pady=((4 if self.title else pady), pady))
            self._place(tip)
            tip.deiconify()
            self._tip = tip
            self._watch = self.widget.after(120, self._watch_pointer)
        except Exception:
            self._tip = None
            if tip is not None:
                try:
                    tip.destroy()
                except Exception:
                    pass

    def _place(self, tip):
        """Under the widget (or beside it), moved as needed to stay on its monitor - and, for a card,
        flipped above the widget rather than laid over it."""
        w = self.widget
        tip.update_idletasks()
        tw, th = tip.winfo_reqwidth(), tip.winfo_reqheight()
        wx, wy, ww, wh = w.winfo_rootx(), w.winfo_rooty(), w.winfo_width(), w.winfo_height()
        left, top, right, bottom = _screen_area(w, wx + ww // 2, wy + wh // 2)
        edge, gap = 8, 4
        if self.side == "below":
            x, y = wx + self.inset, wy + wh + gap
            if y + th > bottom - edge and wy - gap - th >= top + edge:
                y = wy - gap - th
        else:
            x, y = wx + ww + 8, wy + (wh - th) // 2
            if x + tw > right - edge and wx - 8 - tw >= left + edge:
                x = wx - 8 - tw
        x = max(left + edge, min(x, right - edge - tw))
        y = max(top + edge, min(y, bottom - edge - th))
        tip.wm_geometry("+%d+%d" % (x, y))


# ---- scrolling -------------------------------------------------------------------------------
class SlimScrollbar(tk.Canvas):
    """A thin, rounded scrollbar that draws nothing when everything fits. Drop-in for the
    yscrollcommand/command protocol."""

    def __init__(self, parent, command=None, bg=T.BACKDROP, width=12):
        super().__init__(parent, width=width, height=1, bg=bg, bd=0, highlightthickness=0, takefocus=0)
        self._cmd = command
        self._lo, self._hi = 0.0, 1.0
        self._hover, self._drag = False, None
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Enter>", lambda e: self._set_hover(True))
        self.bind("<Leave>", lambda e: self._set_hover(False))
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<B1-Motion>", self._motion)
        self.bind("<ButtonRelease-1>", self._release)

    def set(self, lo, hi):
        lo, hi = float(lo), float(hi)
        if (lo, hi) != (self._lo, self._hi):
            self._lo, self._hi = lo, hi
            self._draw()

    def _set_hover(self, on):
        self._hover = on
        self._draw()

    def _span(self):
        h = max(1, self.winfo_height())
        y1 = self._lo * h
        y2 = max(self._hi * h, y1 + 28)
        if y2 > h:
            y1, y2 = max(0, h - (y2 - y1)), h
        return y1, y2, h

    def _draw(self):
        self.delete("all")
        if self._lo <= 0.0 and self._hi >= 1.0:
            return
        y1, y2, _h = self._span()
        w = self.winfo_width()
        if w < 8:                                    # not laid out yet
            return
        active = self._hover or self._drag is not None
        thick = (w - 4) if active else (w - 7)
        r = thick / 2.0
        self.create_line(w / 2.0, y1 + r + 2, w / 2.0, max(y1 + r + 3, y2 - r - 2), width=thick,
                         capstyle="round", fill=("#6b6b6b" if active else "#444444"))

    def _press(self, e):
        y1, y2, _h = self._span()
        if y1 <= e.y <= y2:
            self._drag = (e.y, self._lo)
        elif self._cmd:
            self._cmd("scroll", -1 if e.y < y1 else 1, "pages")
        self._draw()

    def _motion(self, e):
        if self._drag is not None and self._cmd:
            y0, lo0 = self._drag
            self._cmd("moveto", lo0 + (e.y - y0) / float(max(1, self.winfo_height())))

    def _release(self, _e):
        self._drag = None
        self._draw()


class ScrollArea(tk.Frame):
    """A vertically scrolling region. Put content in ``.inner``; ``.canvas`` is the scroll target.
    The content is as wide as the area, up to ``max_width`` (wide windows keep readable lines)."""

    def __init__(self, parent, bg=T.BACKDROP, max_width=1080, pad=(20, 16)):
        super().__init__(parent, bg=bg, bd=0, highlightthickness=0)
        self.canvas = tk.Canvas(self, bg=bg, bd=0, highlightthickness=0, yscrollincrement=1,
                                width=1, height=1)       # takes the space it is given, asks for none
        self.bar = SlimScrollbar(self, command=self.canvas.yview, bg=bg)
        self.canvas.configure(yscrollcommand=self.bar.set)
        self.bar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.inner = tk.Frame(self.canvas, bg=bg, bd=0, highlightthickness=0)
        self._max_w, self._pad = max_width, pad
        self._win = self.canvas.create_window((pad[0], pad[1]), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda e: self._sync(), add="+")
        self.canvas.bind("<Configure>", self._on_canvas, add="+")

    def _on_canvas(self, e):
        w = max(120, min(e.width - 2 * self._pad[0], self._max_w))
        self.canvas.itemconfigure(self._win, width=w)
        self._sync()

    def _sync(self):
        try:
            bbox = self.canvas.bbox(self._win)
            if bbox:
                self.canvas.configure(scrollregion=(0, 0, bbox[2] + self._pad[0], bbox[3] + self._pad[1]))
        except Exception:
            pass

    def to_top(self):
        try:
            self.canvas.yview_moveto(0.0)
        except Exception:
            pass
        self.after_idle(self._sync)


def can_scroll(widget):
    """False when a scrollable widget already shows all of its content."""
    try:
        lo, hi = widget.yview()
        return not (lo <= 0.0 and hi >= 1.0)
    except Exception:
        return True


# ---- navigation rail -----------------------------------------------------------------------
class NavRail(tk.Frame):
    """The left-hand page switcher: icon + label rows with an accent bar on the selected one.
    Collapses to icons only (with tooltips) when the window is narrow."""

    WIDE, NARROW = 196, 52

    def __init__(self, parent, on_select, bg=T.BACKDROP):
        super().__init__(parent, bg=bg, bd=0, highlightthickness=0, width=self.WIDE)
        self.pack_propagate(False)
        self._bg, self._on_select = bg, on_select
        self._items, self._selected, self._collapsed = {}, None, False
        self._brand = None
        self.top = tk.Frame(self, bg=bg)
        self.top.pack(side="top", fill="x")
        self.bottom = tk.Frame(self, bg=bg)
        self.bottom.pack(side="bottom", fill="x", pady=(0, 8))

    def brand(self, title, subtitle, image=None):
        f = tk.Frame(self.top, bg=self._bg)
        f.pack(fill="x", padx=14, pady=(14, 14))
        icon = tk.Label(f, image=image, bg=self._bg, bd=0) if image is not None else None
        if icon is not None:
            icon.pack(side="left")
        text = tk.Frame(f, bg=self._bg)
        text.pack(side="left", padx=(10, 0))
        tk.Label(text, text=title, fg=T.FG, bg=self._bg, font=T.F_BRAND, bd=0, padx=0, pady=0,
                 anchor="w").pack(fill="x")
        tk.Label(text, text=subtitle, fg=T.MUTED, bg=self._bg, font=T.F_SMALL, bd=0, padx=0, pady=0,
                 anchor="w").pack(fill="x")
        self._brand = (f, text)

    def section(self, bottom=False):
        """A hairline between two groups of pages."""
        host = self.bottom if bottom else self.top
        tk.Frame(host, bg=T.BORDER, height=1).pack(fill="x", padx=14, pady=8)

    def add(self, key, label, icon, bottom=False, danger=False):
        host = self.bottom if bottom else self.top
        row = tk.Frame(host, bg=self._bg, height=38, cursor="hand2")
        row.pack(fill="x", padx=8, pady=1)
        row.pack_propagate(False)
        bar = tk.Frame(row, bg=self._bg, width=3)
        bar.pack(side="left", fill="y", pady=9)
        ic = icon_label(row, icon, fg=T.FG2, bg=self._bg)
        ic.pack(side="left", padx=(11, 0))
        tx = tk.Label(row, text=label, fg=T.FG2, bg=self._bg, font=T.F_BODY, bd=0, padx=0, pady=0,
                      anchor="w")
        tx.pack(side="left", padx=(12, 0), fill="x", expand=True)
        item = {"row": row, "bar": bar, "icon": ic, "text": tx, "label": label, "hover": False}
        self._items[key] = item
        for w in (row, ic, tx, bar):
            w.bind("<Button-1>", lambda e, k=key: self._on_select(k))
            w.bind("<Enter>", lambda e, k=key: self._hover(k, True))
            w.bind("<Leave>", lambda e, k=key: self._hover(k, False))
        Tooltip(row, lambda k=key: (self._items[k]["label"] if self._collapsed else ""))
        return row

    def _paint(self, key):
        it = self._items[key]
        sel = (key == self._selected)
        bg = T.SELECT if sel else (T.HOVER if it["hover"] else self._bg)
        fg = T.FG if (sel or it["hover"]) else T.FG2
        it["row"].configure(bg=bg)
        it["icon"].configure(bg=bg, fg=(T.ACCENT if sel else fg))
        it["text"].configure(bg=bg, fg=fg, font=(T.F_STRONG if sel else T.F_BODY))
        it["bar"].configure(bg=(T.ACCENT if sel else bg))

    def _hover(self, key, on):
        self._items[key]["hover"] = on
        self._paint(key)

    def select(self, key):
        prev, self._selected = self._selected, key
        for k in (prev, key):
            if k in self._items:
                self._paint(k)

    def set_collapsed(self, collapsed):
        if collapsed == self._collapsed:
            return
        self._collapsed = collapsed
        self.configure(width=(self.NARROW if collapsed else self.WIDE))
        for it in self._items.values():
            if collapsed:
                it["text"].pack_forget()
            else:
                it["text"].pack(side="left", padx=(12, 0), fill="x", expand=True)
        if self._brand:
            f, text = self._brand
            if collapsed:
                text.pack_forget()
                f.pack_configure(padx=10)
            else:
                text.pack(side="left", padx=(10, 0))
                f.pack_configure(padx=14)
