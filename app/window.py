"""window.py - VQ_Flasher's window.

Six pages, one job each:

    ECU        identity, trouble codes, diagnostics
    Logger     live data, with the pop-out dashboard
    Read       save the ECU's flash to a file
    Write      write a calibration or a full image (armed, and gated by Supported Calibrations)
    Patch      apply a VQ_Patch file to an image on disk
    Settings   adapter and file locations

The window never talks to the ECU itself. Every button runs one of the do_*(dll) actions of the
core module (gui.py) on a worker thread and shows what it prints, so the window and the command
line always do exactly the same thing. All write safety lives in those actions; what the window
adds on top is only convenience (it greys the write buttons until a write could succeed).
"""

import ctypes
import os
import queue
import re
import sys
import threading

import tkinter as tk
from tkinter import ttk

import ui_theme as T
import ui_kit as K

PAGES = ("ecu", "logger", "read", "write", "patch", "settings")     # Ctrl+1 .. Ctrl+6


def build(core, root=None):
    """Create the themed root window and the app object (no mainloop). Returns (root, app)."""
    if root is None:
        T.set_app_id()
        try:                                   # crisp text on scaled displays (before the first window)
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except Exception:
                ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
        root = tk.Tk()
    root.withdraw()                            # build hidden, show once laid out (no first-paint flicker)
    T.apply_theme(root)
    T.set_app_icon(root)
    app = FlasherGUI(root, core)
    T.dark_titlebar(root)
    return root, app


def run(core):
    try:
        root, _app = build(core)
    except Exception as e:                     # a window that cannot open should say why
        try:
            from tkinter import messagebox
            messagebox.showerror("Could not open the window", "%s: %s" % (type(e).__name__, e))
        except Exception:
            pass
        raise
    root.deiconify()
    root.mainloop()
    return 0


class FlasherGUI:
    _PCT = re.compile(r"(\d{1,3}(?:\.\d)?)%")
    _FRAC = re.compile(r"(?:CAL|block)\s+(\d+)\s*/\s*(\d+)", re.I)

    def __init__(self, root, core):
        self.root, self.core = root, core
        root.title(core.APP_TITLE)

        self.q = queue.Queue()
        self.worker = None
        self.fw = None                         # the image loaded on the Write page
        self._fw_block = "Choose an image."    # why a write cannot start yet ('' = image is fine)
        self.action_btns = []                  # disabled while a job runs
        self._abort_evt = threading.Event()
        self._t_index = None                   # start of the current transient (\r) output line
        self._job = None                       # label of the running job
        self._live_running = False

        self._cfg = core._load_cfg()
        ck = self._cfg.get("common_live")
        self._common_keys = ck if (isinstance(ck, list) and ck) else list(core.LIVE_DEFAULT)
        self._supported, self._supported_err, self._supported_path = [], None, ""

        self.dll_var = tk.StringVar()
        self.fw_var = tk.StringVar()
        self.patch_base_var = tk.StringVar()
        self.patch_file_var = tk.StringVar()
        self.patch_force_var = tk.BooleanVar(value=False)
        self.ref_var = tk.StringVar()
        self.out_var = tk.StringVar()
        self.read_mode_var = tk.StringVar(value="full")       # full | cal
        self.compare_var = tk.BooleanVar(value=True)
        self.precond_var = tk.BooleanVar(value=False)
        self.arm_var = tk.StringVar()
        self.csv_on_var = tk.BooleanVar(value=False)          # Logger: save a CSV log (off by default)
        self.watch_var = tk.StringVar()
        self.search_var = tk.StringVar()
        self._view = str(self._cfg.get("logger_view") or core.TYPICAL_LIST)   # which short list the Logger shows
        self.view_var = tk.StringVar()
        self.log_dir_var = tk.StringVar(value=(self._cfg.get("log_dir") or core._default_logs_dir()))
        self.addr_dir_var = tk.StringVar(value=core.addresses_dir())
        self._ecu_id = str(self._cfg.get("last_ecu_id") or "")      # the last ECU seen: picks the Logger's list
        self._catalog_cal = self._catalog_path = None
        self.supported_csv_var = tk.StringVar(value=core.supported_csv_path())
        self.batt_min_var = tk.StringVar(value="%g" % core.battery_min())

        self._live_catalog, self._catalog_src, self._catalog_err = [], "builtin", None
        self.live_vars = {}
        self._dash_win = self._dash_specs = self.dash_frame = None
        self.dash_tiles = {}

        self._reload_supported(announce=False)
        self._load_catalog()
        self._build()
        self.arm_var.trace_add("write", lambda *_: self._refresh_write())
        self.precond_var.trace_add("write", lambda *_: self._refresh_write())
        self._detect(initial=True)
        self._refresh_write()
        self._fit_to_screen()
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.report_callback_exception = self._callback_error
        root.after(60, self._poll)

    def _callback_error(self, exc, val, tb):
        """A bug in the window itself: show it in Output (the program may have no console)."""
        import traceback
        text = "".join(traceback.format_exception(exc, val, tb)).rstrip()
        try:
            for line in text.splitlines():
                self._append("error", line)
            self._set_status("Internal error - see Output.", "error")
            self._show_output()
        except Exception:
            pass
        if sys.__stderr__ is not None:
            try:
                print(text, file=sys.__stderr__)
            except Exception:
                pass

    # ======================================================================================
    # shell
    # ======================================================================================
    def _fit_to_screen(self):
        """Open at the last size (or a comfortable default), always fully on the display."""
        r = self.root
        r.update_idletasks()
        sw, sh = r.winfo_screenwidth(), r.winfo_screenheight()
        w, h = min(1180, sw - 80), min(760, sh - 96)
        m = re.match(r"^(\d+)x(\d+)$", str(self._cfg.get("window") or ""))
        if m:
            w, h = min(int(m.group(1)), sw - 40), min(int(m.group(2)), sh - 80)
        w, h = max(w, 860), max(h, 540)
        r.geometry("%dx%d+%d+%d" % (w, h, max((sw - w) // 2, 0), max((sh - h) // 3, 0)))
        r.minsize(860, 540)

    def _build(self):
        root = self.root
        root.configure(bg=T.BACKDROP)
        root.columnconfigure(2, weight=1)
        root.rowconfigure(0, weight=1)

        # ---- navigation rail ----
        rail = K.NavRail(root, self._select_page)
        rail.grid(row=0, column=0, sticky="ns")
        self.rail = rail
        icons = getattr(root, "_vq_icons", None) or []
        brand_img = next((i for i in icons if i.width() == 32), None)
        rail.brand(self.core.APP_NAME, "Nissan SH7058", brand_img)
        rail.add("ecu", "ECU", "ecu")
        rail.add("logger", "Logger", "logger")
        rail.section()
        rail.add("read", "Read", "read")
        rail.add("write", "Write", "write")
        rail.add("patch", "Patch", "patch")
        rail.add("settings", "Settings", "settings", bottom=True)
        K.hairline(root, vertical=True).grid(row=0, column=1, sticky="ns")

        # ---- main column: page (command bar + scrolling body) over the output panel ----
        pw = ttk.PanedWindow(root, orient="vertical")
        pw.grid(row=0, column=2, sticky="nsew")
        self._pw = pw
        upper = tk.Frame(pw, bg=T.BACKDROP)
        self.head_host = tk.Frame(upper, bg=T.BG)
        self.head_host.pack(fill="x")
        K.hairline(upper).pack(fill="x")
        self.scroll = K.ScrollArea(upper)
        self.scroll.pack(fill="both", expand=True)
        self._scroll_targets = [self.scroll.canvas]
        pw.add(upper, weight=1)

        self.pages = {}
        self._page_ecu()
        self._page_logger()
        self._page_read()
        self._page_write()
        self._page_patch()
        self._page_settings()

        # ---- output panel ----
        out = tk.Frame(pw, bg=T.LOG_BG)
        self._out = out
        bar = tk.Frame(out, bg=T.BG)
        bar.pack(fill="x")
        tk.Label(bar, text="Output", fg=T.FG2, bg=T.BG, font=T.F_STRONG, bd=0).pack(side="left", padx=(20, 0), pady=5)
        ttk.Button(bar, text="Hide", style="Small.TButton", command=self._toggle_output).pack(side="right", padx=(4, 12), pady=4)
        ttk.Button(bar, text="Save…", style="Small.TButton", command=self._save_log).pack(side="right", padx=4, pady=4)
        ttk.Button(bar, text="Clear", style="Small.TButton", command=self._clear_log).pack(side="right", padx=4, pady=4)
        K.hairline(out).pack(fill="x")
        self.log = tk.Text(out, height=7, wrap="word", undo=False)
        T.style_log(self.log)
        logbar = K.SlimScrollbar(out, command=self.log.yview, bg=T.LOG_BG)
        self.log.configure(yscrollcommand=logbar.set)
        logbar.pack(side="right", fill="y")
        self.log.pack(side="left", fill="both", expand=True)
        self.log.bind("<Key>", self._log_key)                  # read-only, but still selectable
        self._scroll_targets.append(self.log)
        self._output_shown = False
        if self._cfg.get("output_shown", False):
            self._toggle_output(save=False)

        # ---- status bar ----
        K.hairline(root).grid(row=1, column=0, columnspan=3, sticky="ew")
        sb = tk.Frame(root, bg=T.BG)
        sb.grid(row=2, column=0, columnspan=3, sticky="ew")
        sb.columnconfigure(2, weight=1)
        chip = tk.Frame(sb, bg=T.BG, cursor="hand2")
        chip.grid(row=0, column=0, sticky="w", padx=(14, 0), pady=4)
        self.conn_dot = tk.Label(chip, text="●", fg=T.FAINT, bg=T.BG, font=T.F_SMALL, bd=0)
        self.conn_dot.pack(side="left")
        self.conn_chip = tk.Label(chip, text="No adapter", fg=T.FG2, bg=T.BG, font=T.F_SMALL, bd=0)
        self.conn_chip.pack(side="left", padx=(6, 0))
        for w in (chip, self.conn_dot, self.conn_chip):
            w.bind("<Button-1>", lambda e: self._select_page("settings"))
        K.Tooltip(chip, "J2534 adapter - click to change it in Settings")
        K.hairline(sb, vertical=True).grid(row=0, column=1, sticky="ns", padx=12, pady=6)
        self.status_var = tk.StringVar(value="Ready")
        self.status_lbl = tk.Label(sb, textvariable=self.status_var, fg=T.MUTED, bg=T.BG, font=T.F_SMALL,
                                   bd=0, anchor="w")
        self.status_lbl.grid(row=0, column=2, sticky="ew")
        self.prog = ttk.Progressbar(sb, maximum=1.0, length=180)
        self.prog.grid(row=0, column=3, padx=(12, 8))
        self.abort_btn = ttk.Button(sb, text="Stop", style="Small.TButton", command=self._abort)
        self.abort_btn.grid(row=0, column=4, padx=(0, 6), pady=3)
        self.prog.grid_remove()                                # both appear only while a job runs
        self.abort_btn.grid_remove()
        self._prog_waiting = False
        self.out_toggle = ttk.Button(sb, text="Output", style="Small.TButton", command=self._toggle_output)
        self.out_toggle.grid(row=0, column=5, padx=(0, 12), pady=3)
        K.Tooltip(self.abort_btn, "Stop the running job (Esc)")
        self._sync_output_toggle()

        # ---- behaviour ----
        self._wheel_accum = 0.0
        self._bind_wheel_fallback()
        self._install_wheel_hook()
        self._bind_drag_scroll()
        self._bind_shortcuts()
        root.bind("<Configure>", self._on_root_configure, add="+")
        self._select_page("ecu")

    def _on_root_configure(self, e):
        if e.widget is self.root:
            self.rail.set_collapsed(e.width < 1020)

    # -- page plumbing -------------------------------------------------------------------
    def _page(self, key, title, subtitle):
        """Create a page: a command bar (title, subtitle, actions) and a scrolling body."""
        head = tk.Frame(self.head_host, bg=T.BG)
        top = tk.Frame(head, bg=T.BG)
        top.pack(fill="x", padx=20, pady=(11, 11))
        top.columnconfigure(0, weight=1)
        left = tk.Frame(top, bg=T.BG)
        left.grid(row=0, column=0, sticky="ew")
        tk.Label(left, text=title, fg=T.FG, bg=T.BG, font=T.F_TITLE, bd=0, padx=0, pady=0,
                 anchor="w").pack(fill="x")
        K.caption(left, subtitle).pack(fill="x")
        actions = tk.Frame(top, bg=T.BG)
        actions.grid(row=0, column=1, sticky="e", padx=(16, 0))
        body = tk.Frame(self.scroll.inner, bg=T.BACKDROP)
        self.pages[key] = {"head": head, "body": body}
        return head, body, actions

    def _card(self, body, title=None, note=None):
        c = K.Card(body, title, note)
        c.pack(fill="x", pady=(0, 12))
        return c

    def _btn(self, parent, text, command, style="TButton", lock=True):
        b = ttk.Button(parent, text=text, command=command, style=style)
        if lock:
            self.action_btns.append(b)
        return b

    def _form(self, parent):
        f = tk.Frame(parent, bg=T.BG)
        f._n = 0
        return f

    def _form_path(self, form, label, var, browse, note=None, extra=()):
        """A labelled path field: the label, then '[entry] [Browse…] [extra buttons]', then an
        optional caption. The entry takes all the width there is. Returns (entry, caption)."""
        box = tk.Frame(form, bg=T.BG)
        box.pack(fill="x", pady=((14 if form._n else 0), 0))
        form._n += 1
        tk.Label(box, text=label, fg=T.FG2, bg=T.BG, font=T.F_BODY, bd=0, padx=0, pady=0,
                 anchor="w").pack(fill="x")
        row = tk.Frame(box, bg=T.BG)
        row.pack(fill="x", pady=(4, 0))
        row.columnconfigure(0, weight=1)
        e = K.entry(row, var)
        e.grid(row=0, column=0, sticky="ew")
        K.show_tail(e, var)
        if browse is not None:
            self._btn(row, "Browse…", browse).grid(row=0, column=1, padx=(8, 0))
        for i, (text, cmd) in enumerate(extra):
            self._btn(row, text, cmd).grid(row=0, column=2 + i, padx=(6, 0))
        lab = None
        if note is not None:
            lab = K.caption(box, note)
            lab.pack(fill="x", pady=(4, 0))
        return e, lab

    def _select_page(self, key):
        if key not in self.pages:
            return
        cur = getattr(self, "_active_key", None)
        if cur == key:
            return
        if cur in self.pages:
            self.pages[cur]["head"].pack_forget()
            self.pages[cur]["body"].pack_forget()
        self.pages[key]["head"].pack(fill="x")
        self.pages[key]["body"].pack(fill="both", expand=True)
        self._active_key = key
        self.rail.select(key)
        self.scroll.to_top()

    # -- output panel ----------------------------------------------------------------------
    def _toggle_output(self, save=True):
        if self._output_shown:
            self._pw.forget(self._out)
        else:
            self._pw.add(self._out, weight=0)
        self._output_shown = not self._output_shown
        if hasattr(self, "out_toggle"):
            self._sync_output_toggle()
        if save and self._cfg.get("output_shown", False) != self._output_shown:
            self._cfg["output_shown"] = self._output_shown
            self.core._save_cfg(self._cfg)

    def _sync_output_toggle(self):
        self.out_toggle.configure(text=("Hide output" if self._output_shown else "Show output"))

    def _show_output(self):
        if not self._output_shown:
            self._toggle_output(save=False)

    def _log_key(self, e):
        if (e.state & 0x4) and e.keysym.lower() in ("c", "a"):          # allow Ctrl+C / Ctrl+A
            return None
        if e.keysym in ("Left", "Right", "Up", "Down", "Prior", "Next", "Home", "End"):
            return None
        return "break"

    def _append(self, level, text, transient=False):
        if transient:
            if self._t_index is not None:
                # up to the final newline, not through it: deleting to "end" makes Tk swallow the
                # newline *before* the range instead, gluing this line onto the previous one
                self.log.delete(self._t_index, "end-1c")
            self._t_index = self.log.index("end-1c")
        else:
            self._t_index = None
        self.log.insert("end", text + "\n", level)
        self.log.see("end")

    def _note(self, level, text):
        """A message from the window itself (not from a job): into the output panel and the status bar."""
        self._append(level, text)
        self._set_status(text, level)

    def _set_status(self, text, level="info"):
        self.status_var.set(text)
        self.status_lbl.configure(fg={"error": T.DANGER, "warn": T.WARN, "ok": T.OK}.get(level, T.MUTED))

    def _clear_log(self):
        self.log.delete("1.0", "end")
        self._t_index = None

    def _save_log(self):
        from tkinter import filedialog, messagebox
        out = filedialog.asksaveasfilename(title="Save output", defaultextension=".txt",
                                           filetypes=[("Text", "*.txt"), ("All files", "*.*")])
        if not out:
            return
        try:
            with open(out, "w", encoding="utf-8") as fh:
                fh.write(self.log.get("1.0", "end"))
            self._note("ok", "Output saved: %s" % out)
        except Exception as e:
            messagebox.showerror("Save failed", str(e))

    # -- keyboard --------------------------------------------------------------------------
    def _bind_shortcuts(self):
        r = self.root
        for i, key in enumerate(PAGES, start=1):
            r.bind("<Control-Key-%d>" % i, lambda e, k=key: self._select_page(k))
        r.bind("<Escape>", lambda e: self._abort() if self._busy() else None)

        def save(e):
            self._save_log(); return "break"

        def clear(e):
            self._clear_log(); return "break"
        r.bind("<Control-s>", save)
        r.bind("<Control-l>", clear)
        r.bind("<F5>", lambda e: self._toggle_live())

    # -- scrolling: wheel, precision touchpad, touch drag -------------------------------------
    def _scroll_target_at(self, x, y):
        """The registered scrollable (page canvas, output text, dashboard canvas) under a screen point."""
        try:
            w = self.root.winfo_containing(x, y)
        except Exception:
            return None
        self._scroll_targets = [t for t in self._scroll_targets if self._alive(t)]
        while w is not None:
            if w in self._scroll_targets:
                return w
            w = getattr(w, "master", None)
        return None

    @staticmethod
    def _alive(w):
        try:
            return bool(w.winfo_exists())
        except Exception:
            return False

    def _wheel_scroll(self, delta, x, y):
        """Apply a wheel delta where the pointer is. A wheel notch is 120; a precision touchpad sends
        many small deltas, so the remainder is carried over - pages move by the pixel, text by the line."""
        target = self._scroll_target_at(x, y)
        if target is None or not K.can_scroll(target):
            self._wheel_accum = 0.0
            return
        is_text = isinstance(target, tk.Text)
        if is_text and not getattr(self, "_ll_hook", None):
            return                                   # no hook: the Text widget's own binding scrolls it
        self._wheel_accum += delta
        per = 40.0 if is_text else (120.0 / 80.0)    # delta per line / per pixel (80 px a notch)
        steps = int(self._wheel_accum / per)
        if steps:
            self._wheel_accum -= steps * per
            try:
                target.yview_scroll(-steps, "units")
            except Exception:
                pass

    def _bind_wheel_fallback(self):
        """Plain Tk wheel bindings - used when the low-level hook is unavailable; removed once the
        hook is live so one wheel notch is never applied twice."""
        r = self.root
        r.bind_all("<MouseWheel>", lambda e: self._wheel_scroll(e.delta, e.x_root, e.y_root), add="+")
        r.bind_all("<Button-4>", lambda e: self._wheel_scroll(120, e.x_root, e.y_root), add="+")
        r.bind_all("<Button-5>", lambda e: self._wheel_scroll(-120, e.x_root, e.y_root), add="+")

    def _bind_drag_scroll(self):
        """Touchscreen panning: a finger drag is Button-1 press + motion on Windows. Pan the page under
        the finger by the distance moved. A plain click still reaches the widget underneath."""
        st = {"y": None, "target": None, "moved": False}

        def press(e):
            st["y"] = st["target"] = None
            if isinstance(e.widget, str):      # Tk-internal widget (e.g. a combobox drop-down list)
                return
            if isinstance(e.widget, (K.SlimScrollbar, ttk.Scrollbar, ttk.Entry, tk.Entry, tk.Text,
                                     ttk.Combobox)) or str(e.widget.winfo_class()) == "Sash":
                return
            if isinstance(e.widget, ttk.PanedWindow):
                return
            t = self._scroll_target_at(e.x_root, e.y_root)
            if t is not None and not isinstance(t, tk.Text):
                st["y"], st["target"] = e.y_root, t

        def motion(e):
            if st["y"] is None:
                return
            dy = e.y_root - st["y"]
            if abs(dy) >= 4 and K.can_scroll(st["target"]):
                try:
                    st["target"].yview_scroll(-dy, "units")
                except Exception:
                    pass
                st["y"] = e.y_root

        def release(_e):
            st["y"] = st["target"] = None
        r = self.root
        r.bind_all("<ButtonPress-1>", press, add="+")
        r.bind_all("<B1-Motion>", motion, add="+")
        r.bind_all("<ButtonRelease-1>", release, add="+")

    def _install_wheel_hook(self):
        """Some Windows precision touchpads deliver two-finger scrolling only as a synthesized
        WM_MOUSEWHEEL that never reaches a Tk window. A WH_MOUSE_LL hook sees it system-wide and we
        route it to whatever of ours the pointer is over.

        The hook MUST run on its own thread with its own message pump - not the Tk thread: a
        low-level hook fires on the thread that installed it, and re-entering Python from inside
        Tk's C main loop crashes. The hook thread only queues (delta, x, y); the Tk loop drains the
        queue. Best-effort: on any failure the plain Tk bindings stay as the fallback."""
        self._ll_hook = None
        if not sys.platform.startswith("win"):
            return
        try:
            from ctypes import wintypes
            WH_MOUSE_LL, WM_MOUSEWHEEL, WM_QUIT = 14, 0x020A, 0x0012
            LRESULT = ctypes.c_ssize_t

            class POINT(ctypes.Structure):
                _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

            class MSLLHOOKSTRUCT(ctypes.Structure):
                _fields_ = [("pt", POINT), ("mouseData", wintypes.DWORD), ("flags", wintypes.DWORD),
                            ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_void_p)]

            class MSG(ctypes.Structure):
                _fields_ = [("hwnd", wintypes.HWND), ("message", wintypes.UINT), ("wParam", wintypes.WPARAM),
                            ("lParam", wintypes.LPARAM), ("time", wintypes.DWORD), ("pt", POINT)]

            HOOKPROC = ctypes.CFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            user32.CallNextHookEx.restype = LRESULT
            user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
            user32.SetWindowsHookExW.restype = wintypes.HHOOK
            user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HMODULE, wintypes.DWORD]
            user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
            user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
            user32.GetMessageW.restype = ctypes.c_int
            user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            kernel32.GetModuleHandleW.restype = wintypes.HMODULE
            kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            kernel32.GetCurrentThreadId.restype = wintypes.DWORD

            self._wheel_q = queue.Queue()
            self._hook_tid = None
            ready = threading.Event()

            def _ll(nCode, wParam, lParam):
                if nCode == 0 and wParam == WM_MOUSEWHEEL:       # hook thread: queue it, never touch Tk
                    ms = ctypes.cast(lParam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                    delta = ctypes.c_short((ms.mouseData >> 16) & 0xFFFF).value
                    try:
                        self._wheel_q.put_nowait((delta, ms.pt.x, ms.pt.y))
                    except Exception:
                        pass
                return user32.CallNextHookEx(None, nCode, wParam, lParam)
            self._ll_hookproc = HOOKPROC(_ll)                    # keep a reference (else it is collected)

            def _hook_thread():
                self._hook_tid = kernel32.GetCurrentThreadId()
                self._ll_hook = user32.SetWindowsHookExW(WH_MOUSE_LL, self._ll_hookproc,
                                                         kernel32.GetModuleHandleW(None), 0)
                ready.set()
                if not self._ll_hook:
                    return
                msg = MSG()
                while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                    pass                                         # WM_QUIT (posted on close) ends the pump
                user32.UnhookWindowsHookEx(self._ll_hook)
                self._ll_hook = None

            threading.Thread(target=_hook_thread, name="wheel-hook", daemon=True).start()
            ready.wait(1.0)
            if not self._ll_hook:
                return
            for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):   # hook is live: drop the Tk bindings
                try:
                    self.root.unbind_all(seq)
                except Exception:
                    pass
            self.log.bind("<MouseWheel>", lambda e: "break")           # ...and the Text's own, for the log

            def _drain():
                try:
                    while True:
                        self._wheel_scroll(*self._wheel_q.get_nowait())
                except queue.Empty:
                    pass
                self.root.after(12, _drain)
            self.root.after(12, _drain)

            def _unhook(e=None):
                if e is not None and getattr(e, "widget", None) is not self.root:
                    return
                try:
                    if self._hook_tid:
                        user32.PostThreadMessageW(self._hook_tid, WM_QUIT, 0, 0)
                        self._hook_tid = None
                except Exception:
                    pass
            self.root.bind("<Destroy>", _unhook, add="+")
        except Exception:
            self._ll_hook = None

    # ======================================================================================
    # ECU page: identity, trouble codes, diagnostics
    # ======================================================================================
    def _page_ecu(self):
        c = self.core
        _head, body, actions = self._page("ecu", "ECU", "Identity, trouble codes and diagnostics.")
        self._btn(actions, "ECU Info", lambda: self._run("ECU info", c.do_read_all),
                  style="Accent.TButton").pack(side="left")

        card = self._card(body, "Identity")
        self._btn(card.actions, "Refresh", lambda: self._run("Read identity", c.do_identity)).pack()
        p = K.PropertyList(card.body)
        p.pack(fill="x")
        p.add("vin", "VIN", mono=True)
        p.add("ecu_name", "ECU name", wrap=True)
        p.add("cal_id", "Cal ID", mono=True)
        p.add("cvn", "CVN", mono=True)
        p.add("ecu_id", "ECU ID", mono=True)
        p.add("chip", "Chip", mono=True)
        self.gate_badge = p.add_widget("gate", "Writing", lambda parent: K.Badge(parent, "Not read", "muted"))
        self.batt_badge = p.add_widget("battery", "Battery", lambda parent: K.Badge(parent, "Not read", "muted"))
        p.add("tune", "Current tune", wrap=True)
        p.add("vq_patch", "VQ_Patch", wrap=True)
        self.id_props = p
        self.id_note = K.caption(card.body, "Not read yet. Key on, then ECU Info.")
        self.id_note.pack(fill="x", pady=(8, 0))

        card = self._card(body, "Trouble codes")
        self._btn(card.actions, "Read codes", lambda: self._run("Read codes", c.do_dtc)).pack(side="left")
        self._btn(card.actions, "Clear codes…", self._clear_codes).pack(side="left", padx=(6, 0))
        self.dtc_rows = {}
        grid = tk.Frame(card.body, bg=T.BG)
        grid.pack(fill="x")
        grid.columnconfigure(1, weight=1)
        for r, (key, label) in enumerate((("stored", "Stored"), ("pending", "Pending"), ("permanent", "Permanent"))):
            tk.Label(grid, text=label, fg=T.MUTED, bg=T.BG, font=T.F_BODY, bd=0, anchor="w").grid(
                row=r, column=0, sticky="nw", padx=(0, 12), pady=4)
            grid.grid_columnconfigure(0, minsize=96)
            flow = K.Flow(grid, gap=6, rowgap=4)
            flow.grid(row=r, column=1, sticky="ew", pady=3)
            self.dtc_rows[key] = flow
        self._set_dtcs(None)
        K.caption(card.body, "Clearing also resets freeze-frame data and the readiness monitors.").pack(
            fill="x", pady=(6, 0))

        card = self._card(body, "Diagnostics", "Read-only checks. Results appear in Output.")
        row = K.OptionRow(card.body, "Link test", "Opens the adapter, connects, and pings the ECU.")
        row.pack(fill="x")
        self._btn(row.side, "Run", lambda: self._run("Link test", c.do_probe, show_output=True)).pack()
        card.divider()
        row = K.OptionRow(card.body, "Loader check",
                          "Confirms the recovery loader is intact. Run it before a first write.")
        row.pack(fill="x")
        self._btn(row.side, "Run", lambda: self._run("Loader check", c.do_loader_probe, show_output=True)).pack()

    def _clear_codes(self):
        from tkinter import messagebox
        if not messagebox.askokcancel(
                "Clear trouble codes",
                "Clear all trouble codes on the ECU?\n\nFreeze-frame data and the readiness "
                "monitors are reset too.", icon="warning", default="cancel"):
            return
        self._run("Clear codes", self.core.do_clear_dtc)

    def _set_identity(self, data):
        for key in ("vin", "ecu_name", "cal_id", "cvn", "tune", "vq_patch"):
            if key in data:
                self.id_props.set(key, data[key])
        if "ecu_id" in data:
            eid = data["ecu_id"]
            self.id_props.set("ecu_id", "could not read" if eid is None else (eid or "blank"))
        if "chip" in data:
            flash = data.get("flash") or ("size unknown" if data["chip"] else "")
            self.id_props.set("chip", ("%s  ·  %s" % (data["chip"], flash)) if data["chip"] else "not found")
        if data.get("size_note"):
            self._note("warn", "ECU size: %s." % data["size_note"])
        if "ecu_id" in data or "cal_id" in data:
            eid = data.get("ecu_id")
            self._set_ecu_id(eid if (eid and "/" not in eid) else data.get("cal_id"))
        if "supported" in data:
            if data["supported"]:
                self.gate_badge.set("Supported calibration", "ok")
            elif not self._supported:
                self.gate_badge.set("No calibration list", "warn")
            else:
                self.gate_badge.set("Not in Supported Calibrations", "danger")
        if "battery" in data:
            self._set_battery(data["battery"], data.get("battery_min"), data.get("battery_why"))
        import time
        self.id_note.configure(text="Read at %s." % time.strftime("%H:%M:%S"))

    def _set_battery(self, volts, minimum, why=None):
        """The Battery row: the ECU's own reading, green at or above the write minimum, red below."""
        if volts is None:
            why = why or "not reported by the ECU"
            self.batt_badge.set(why[:1].upper() + why[1:], "muted")
            return
        minimum = minimum or self.core.battery_min()
        if volts < minimum:
            self.batt_badge.set("%.2f V  ·  below the %g V write minimum" % (volts, minimum), "danger")
        else:
            self.batt_badge.set("%.2f V" % volts, "ok")

    def _set_dtcs(self, data):
        """data: None (not read) or {'stored': [...]|None, 'pending': ..., 'permanent': ...}."""
        for key, flow in self.dtc_rows.items():
            flow.clear()
            codes = None if data is None else data.get(key)
            if data is None:
                flow.add(tk.Label(flow, text="Not read", fg=T.FAINT, bg=T.BG, font=T.F_BODY, bd=0))
            elif codes is None:
                flow.add(tk.Label(flow, text="No answer", fg=T.FAINT, bg=T.BG, font=T.F_BODY, bd=0))
            elif not codes:
                flow.add(tk.Label(flow, text="None", fg=T.OK, bg=T.BG, font=T.F_BODY, bd=0))
            else:
                for code in codes:
                    flow.add(K.Chip(flow, code, fg=T.WARN))

    # ======================================================================================
    # Logger page
    # ======================================================================================
    def _page_logger(self):
        head, body, actions = self._page("logger", "Logger", "Live data from ECU memory. Read-only.")
        ttk.Button(actions, text="Dashboard", command=self._reopen_dash_window).pack(side="left", padx=(0, 8))
        self.live_btn = ttk.Button(actions, text="Start logging", style="Accent.TButton", command=self._toggle_live)
        self.live_btn.pack(side="left")
        K.Tooltip(self.live_btn, "Start / stop (F5)")

        bar = K.Flow(head, gap=6)
        bar.pack(fill="x", padx=20, pady=(0, 10))
        bar.add(K.Check(bar, "Save CSV log", variable=self.csv_on_var, fg=T.FG))
        self.sel_lbl = ttk.Label(bar, text="", style="Muted.TLabel")
        bar.add(self.sel_lbl, gap_before=14)

        card = self._card(body, "Parameters")
        tools = K.Flow(card.body, gap=6)
        tools.pack(fill="x", pady=(0, 10))
        tools.add(ttk.Label(tools, text="Show", style="Field.TLabel"))
        self.view_combo = ttk.Combobox(tools, textvariable=self.view_var, state="readonly", width=22,
                                       font=T.F_BODY)
        self.view_combo.bind("<<ComboboxSelected>>", lambda e: self._pick_view())
        tools.add(self.view_combo)
        se = K.entry(tools, self.search_var, width=24)
        K.placeholder(se, self.search_var, "Search all parameters")
        tools.add(se, gap_before=8)
        tools.add(ttk.Button(tools, text="Common", command=lambda: self._live_select(self._common_selection())),
                  gap_before=8)
        tools.add(ttk.Button(tools, text="All", command=lambda: self._live_select(self._visible_keys())))
        tools.add(ttk.Button(tools, text="None", command=lambda: self._live_select([])))
        tools.add(ttk.Button(tools, text="Save as Common", command=self._set_common), gap_before=8)
        self.live_list = tk.Frame(card.body, bg=T.BG)
        self.live_list.pack(fill="x")
        self._live_cols = None
        self.live_list.bind("<Configure>", lambda e: self._layout_live_list(e.width), add="+")
        self.search_var.trace_add("write", lambda *_: self._layout_live_list(force=True))
        self.catalog_note = K.caption(card.body, "")
        self.catalog_note.pack(fill="x", pady=(10, 0))

        card = self._card(body, "Custom addresses")
        e = K.entry(card.body, self.watch_var, mono=True)
        e.pack(fill="x")
        K.placeholder(e, self.watch_var, "0xFFFF2838:1, 0xFFFF24A4&0x04")
        K.caption(card.body, "Hex, comma-separated. Add :N to read N bytes, or &MASK to read "
                             "individual bits.").pack(fill="x", pady=(6, 0))

        self.log_note = K.caption(body, "", bg=T.BACKDROP)
        self.log_note.pack(fill="x", padx=2)
        self.log_dir_var.trace_add("write", lambda *_: self._update_log_note())
        self.csv_on_var.trace_add("write", lambda *_: self._update_log_note())
        self._make_live_vars(first=True)
        self._update_catalog_note()
        self._update_log_note()

    def _update_log_note(self):
        if self.csv_on_var.get():
            self.log_note.configure(text="CSV logs are saved to %s  (change it in Settings)." %
                                    (self.log_dir_var.get().strip() or self.core._default_logs_dir()))
        else:
            self.log_note.configure(text="Viewing only - tick Save CSV log to keep a file.")

    # -- parameter catalog (external CSV; built-in list as the fallback) ------------------------
    def _load_catalog(self):
        """The Logger's parameters: the address list of the ECU's calibration (the last ECU this window saw), from
        the Addresses folder. Before any ECU is seen: the built-in calibration's list, else the first list there.
        With no list for the ECU's calibration the list is empty (custom addresses can still be logged)."""
        c = self.core
        lists = c.address_lists()
        eid = self._ecu_id
        if eid:
            cal, path = c.address_list_for(eid, lists)
            if cal is None and c.cal_matches(eid, c.BUILTIN_CAL_ID):
                cal = c.BUILTIN_CAL_ID
        else:
            cal = c.BUILTIN_CAL_ID if (c.BUILTIN_CAL_ID in lists or not lists) else sorted(lists)[0]
            path = lists.get(cal)
        self._catalog_cal, self._catalog_path = cal, path
        cat, err = (c.load_ram_csv(path) if path else ([], None))
        if cat:
            if cal == c.BUILTIN_CAL_ID:
                # the gear is worked out from engine and road speed, not read from one address, so it is not a row
                # of the list: it joins the Drivetrain group (its inputs are calibration 19BE2A's addresses)
                cat = cat + [{"key": "gear", "label": "Gear", "category": "Drivetrain", "lists": (c.TYPICAL_LIST,),
                              "spec": c._spec_from_key("gear"), "desc": c.LIVE_DESC.get("gear", "")}]
            self._live_catalog, self._catalog_src, self._catalog_err = cat, "csv", None
        elif cal == c.BUILTIN_CAL_ID:
            self._live_catalog = [{"key": p[0], "label": p[1], "category": p[2], "spec": c._spec_from_key(p[0]),
                                   "desc": c.LIVE_DESC.get(p[0], "")}
                                  for p in c.LIVE_ALL]
            self._catalog_src, self._catalog_err = "builtin", err
        else:
            self._live_catalog, self._catalog_src, self._catalog_err = [], "none", err

    def _catalog_cal_for(self, eid):
        c = self.core
        cal = c.address_list_for(eid)[0]
        return cal or (c.BUILTIN_CAL_ID if c.cal_matches(eid, c.BUILTIN_CAL_ID) else None)

    def _set_ecu_id(self, eid):
        """An ECU ID was just read: remember it, and switch the Logger to that calibration's list."""
        eid = "".join(str(eid or "").split()).upper()
        if not eid or eid == self._ecu_id:
            return
        self._ecu_id = eid
        self._cfg["last_ecu_id"] = eid
        self.core._save_cfg(self._cfg)
        if self._catalog_cal_for(eid) == self._catalog_cal and self._catalog_src != "none":
            return
        self._reload_catalog(announce=False)
        if self._catalog_src == "none":
            self._note("warn", "No parameter list for calibration %s. Add one to the Addresses folder." % eid[:6])
        else:
            self._note("ok", "Logger: showing the parameter list for calibration %s." % self._catalog_cal)

    def _common_selection(self):
        """The saved Common set as keys of the current catalog. Keys saved from the built-in list are
        matched to the CSV's entries by address + bit mask."""
        c = self.core
        keys = set(e["key"] for e in self._live_catalog)
        out = [k for k in self._common_keys if k in keys]
        want = set()
        for k in self._common_keys:
            if k in keys:
                continue
            sp = c._spec_from_key(k)
            if sp and sp.get("addr") is not None:
                want.add((sp["addr"], sp.get("mask")))
        if want:
            out += [e["key"] for e in self._live_catalog
                    if e.get("spec") and (e["spec"].get("addr"), e["spec"].get("mask")) in want]
        return out

    def _make_live_vars(self, first=False):
        """One BooleanVar per catalog entry (kept across filtering and re-layout)."""
        prev = {k for k, v in self.live_vars.items() if v.get()}
        chosen = set(self._common_selection()) if first else prev
        self.live_vars = {}
        for e in self._live_catalog:
            v = tk.BooleanVar(value=(e["key"] in chosen))
            v.trace_add("write", lambda *_: self._update_sel_count())
            self.live_vars[e["key"]] = v
        self._refresh_views()
        self._update_sel_count()
        self._layout_live_list(force=True)

    def _update_sel_count(self):
        """A selection changed: refresh the count and the category headers (once per burst)."""
        if hasattr(self, "sel_lbl") and not getattr(self, "_heads_pending", False):
            self._heads_pending = True
            self.root.after_idle(self._sync_selection)

    def _sync_selection(self):
        on = {k for k, v in self.live_vars.items() if v.get()}
        hidden = len(on - set(self._visible_keys()))
        self.sel_lbl.configure(text="%d selected%s" % (len(on), ("  ·  %d not shown" % hidden) if hidden else ""))
        self._refresh_live_heads()

    # -- which parameters are shown: a short list from the file's List column, or all; a search covers all ------
    def _views(self):
        """The short lists the catalog names, in file order with Typical first."""
        names = []
        for e in self._live_catalog:
            for n in e.get("lists", ()):
                if n not in names:
                    names.append(n)
        t = self.core.TYPICAL_LIST
        return ([t] if t in names else []) + [n for n in names if n != t]

    def _active_view(self):
        """The short list being shown, or None for all parameters (also when the file names no short lists)."""
        views = self._views()
        return self._view if self._view in views else (views[0] if views and self._view != "" else None)

    def _refresh_views(self):
        if not hasattr(self, "view_combo"):
            return
        views = self._views()
        self._view_labels = [(v, "%s (%d)" % (v, sum(1 for e in self._live_catalog if v in e.get("lists", ()))))
                             for v in views] + [("", "All parameters (%d)" % len(self._live_catalog))]
        self.view_combo.configure(values=[lab for _v, lab in self._view_labels])
        cur = self._active_view() or ""
        self.view_var.set(next(lab for v, lab in self._view_labels if v == cur))

    def _pick_view(self):
        lab = self.view_var.get()
        self._view = next((v for v, l in self._view_labels if l == lab), "")
        if self._cfg.get("logger_view") != self._view:
            self._cfg["logger_view"] = self._view
            self.core._save_cfg(self._cfg)
        self.view_combo.selection_clear()
        self._layout_live_list(force=True)
        self._update_sel_count()
        self._update_catalog_note()

    def _visible_entries(self):
        q = self.search_var.get().strip().lower()
        if q:                                           # a search always covers every parameter
            return [e for e in self._live_catalog if q in e["label"].lower() or q in e["category"].lower()]
        view = self._active_view()
        if view is None:
            return list(self._live_catalog)
        return [e for e in self._live_catalog if view in e.get("lists", ())]

    def _visible_keys(self):
        return [e["key"] for e in self._visible_entries()]

    def _layout_live_list(self, width=None, force=False):
        """Lay the parameter checklist out in as many columns as fit without cutting a name off;
        each category stays whole and goes to the shortest column. Rebuilt only when the column
        count or the filter changes."""
        box = getattr(self, "live_list", None)
        if box is None:
            return
        try:
            width = width or box.winfo_width()
        except Exception:
            return
        entries = self._visible_entries()
        from tkinter import font as tkfont
        f = tkfont.nametofont(T.F_BODY)
        longest = max([f.measure(e["label"]) for e in entries] or [120])
        col_w = min(max(longest + 64, 210), 360)
        ncols = max(1, min(5, width // col_w)) if width > 1 else 3
        state = (ncols, self.search_var.get().strip().lower(), len(self._live_catalog), id(self.live_vars),
                 self._active_view())
        if not force and state == self._live_cols:
            return
        self._live_cols = state
        for w in box.winfo_children():
            w.destroy()
        self._live_heads = []
        if not entries:
            ttk.Label(box, style="Muted.TLabel",
                      text=("Nothing matches the filter." if self._live_catalog else "No parameters loaded.")
                      ).pack(anchor="w")
            return
        groups, order = {}, []
        for e in entries:
            if e["category"] not in groups:
                order.append(e["category"])
            groups.setdefault(e["category"], []).append(e)
        cols, loads = [], [0] * ncols
        for i in range(ncols):
            box.columnconfigure(i, weight=1, uniform="live")
            cf = tk.Frame(box, bg=T.BG)
            cf.grid(row=0, column=i, sticky="new", padx=(0, 12))
            cols.append(cf)
        for i in range(ncols, 5):
            box.columnconfigure(i, weight=0, uniform="")
        for cat in order:
            i = loads.index(min(loads))
            loads[i] += len(groups[cat]) + 2
            block = tk.Frame(cols[i], bg=T.BG)
            block.pack(fill="x", pady=(0, 10))
            keys = [e["key"] for e in groups[cat]]
            head = K.Check(block, cat, command=lambda keys=keys: self._live_toggle_group(keys),
                           fg=T.FG, font=T.F_STRONG)
            head.pack(fill="x", pady=(0, 2))
            for e in groups[cat]:
                row = K.Check(block, e["label"], variable=self.live_vars[e["key"]])
                row.pack(fill="x", padx=(24, 0))
                row.set_tip(e.get("desc"), title=e["label"])       # what the parameter is, on hover
            self._live_heads.append((head, keys))
        self._refresh_live_heads()

    def _refresh_live_heads(self):
        """Category headers: ticked when the whole category is, a dash when only part of it is."""
        self._heads_pending = False
        for head, keys in getattr(self, "_live_heads", ()):
            n = sum(1 for k in keys if self.live_vars[k].get())
            try:
                head.set_state(0 if n == 0 else (1 if n == len(keys) else 2))
                head.set_note("%d/%d" % (n, len(keys)) if n else "%d" % len(keys))
            except Exception:
                pass

    def _live_toggle_group(self, keys):
        """Click on a category: select all of it, or clear it if it is already all selected."""
        on = not all(self.live_vars[k].get() for k in keys)
        for k in keys:
            self.live_vars[k].set(on)

    def _live_select(self, keys):
        ks = set(keys)
        for k, v in self.live_vars.items():
            v.set(k in ks)

    def _set_common(self):
        keys = [e["key"] for e in self._live_catalog if self.live_vars[e["key"]].get()]
        if not keys:
            self._note("error", "Tick the parameters you want in the Common set first.")
            return
        self._common_keys = keys
        self._cfg["common_live"] = keys
        self.core._save_cfg(self._cfg)
        self._note("ok", "Saved %d parameters as the Common set." % len(keys))

    def _update_catalog_note(self):
        if not hasattr(self, "catalog_note"):
            return
        tips = (" Rest the pointer on a parameter for its description."
                if any(e.get("desc") for e in self._live_catalog) else "")
        if self._catalog_src == "csv":
            ncat = len({e["category"] for e in self._live_catalog})
            view = self._active_view()
            if view:
                n = sum(1 for e in self._live_catalog if view in e.get("lists", ()))
                text = ("Calibration %s · %s list: %d of %d parameters. Search finds any of the others."
                        % (self._catalog_cal, view, n, len(self._live_catalog)))
            else:
                text = ("Calibration %s: %d parameters in %d categories. Click a category to select all of it."
                        % (self._catalog_cal, len(self._live_catalog), ncat))
            self.catalog_note.configure(fg=T.MUTED, text=text + tips)
        elif self._catalog_src == "builtin":
            why = (" The list in the Addresses folder could not be used (%s)." % self._catalog_err
                   if self._catalog_err else "")
            self.catalog_note.configure(fg=(T.WARN if why else T.MUTED),
                                        text="Calibration %s: built-in parameter list.%s%s" %
                                        (self.core.BUILTIN_CAL_ID, why, tips))
        else:
            self.catalog_note.configure(fg=T.WARN, text=(
                "No parameter list for calibration %s.%s Add one to the Addresses folder, named "
                "<Cal ID>_RAM_addresses.csv. Custom addresses can still be logged." %
                ((self._ecu_id or "?")[:6],
                 (" Its list could not be used (%s)." % self._catalog_err) if self._catalog_err else "")))

    def _reload_catalog(self, announce=True):
        self._load_catalog()
        self._make_live_vars()
        self._update_catalog_note()
        self._update_files_status()
        if announce:
            if self._catalog_src == "csv":
                self._note("ok", "Parameter list loaded: calibration %s, %d parameters." %
                           (self._catalog_cal, len(self._live_catalog)))
            elif self._catalog_src == "builtin":
                self._note("warn", "Using the built-in parameter list (%s)." % (self._catalog_err or "no file"))
            else:
                self._note("warn", "No parameter list for calibration %s." % (self._ecu_id or "?")[:6])

    # -- live session ----------------------------------------------------------------------------
    def _toggle_live(self):
        if self._busy():
            if self._live_running:
                self._abort()
            return "break"
        self._start_live()
        return "break"

    def _start_live(self):
        c = self.core
        if not self._current_dll():
            return
        specs = [dict(e["spec"]) for e in self._live_catalog
                 if self.live_vars[e["key"]].get() and e.get("spec")]
        custom = self.watch_var.get().strip()
        if custom:
            try:
                specs += c._parse_watch_specs(custom)
            except Exception as e:
                self._select_page("logger")
                self._note("error", "Custom address not understood (%s). Example: 0xFFFF2838:1 or 0xFFFF24A4&0x04" % e)
                return
        if not specs:
            self._select_page("logger")
            self._note("error", "Tick at least one parameter, or enter a custom address.")
            return
        self._open_dash_window(specs)
        csv_path = self._new_csv_path() if self.csv_on_var.get() else None
        cb = lambda el, rows, hz=0.0: self.q.put(("sample", el, rows, hz))
        self._run("Logging",
                  lambda d: c.do_monitor(d, specs, hz=c.LOG_HZ_MAX, abort=self._abort_evt.is_set,
                                         csv_path=csv_path, sample_cb=cb),
                  allow_abort=True, live=True)

    def _new_csv_path(self):
        import datetime as _dt
        name = "VQ40DE_live_%s.csv" % _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        folder = self.log_dir_var.get().strip() or self.core._default_logs_dir()
        try:
            os.makedirs(folder, exist_ok=True)
        except Exception:
            folder = self.core._default_logs_dir()
            try:
                os.makedirs(folder, exist_ok=True)
            except Exception:
                pass
        return os.path.join(folder, name)

    # -- dashboard window --------------------------------------------------------------------------
    def _open_dash_window(self, specs):
        """(Re)create the pop-out dashboard and its tiles; resets the session min/max."""
        self._dash_specs = list(specs)
        win = self._dash_win
        if win is not None and self._alive(win):
            for w in win.winfo_children():
                w.destroy()
        else:
            win = tk.Toplevel(self.root)
            self._dash_win = win
            win.withdraw()
            win.title("Dashboard - %s" % self.core.APP_NAME)
            sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
            win.geometry("%dx%d" % (min(1100, sw - 80), min(700, sh - 120)))
            win.minsize(420, 300)
            win.configure(bg=T.BACKDROP)
            win.protocol("WM_DELETE_WINDOW", self._close_dash_window)
            T.dark_titlebar(win)
        head = tk.Frame(win, bg=T.BG)
        head.pack(fill="x")
        self.dash_hdr = tk.Label(head, text="Starting…", fg=T.FG, bg=T.BG, font=T.F_STRONG, bd=0, anchor="w")
        self.dash_hdr.pack(side="left", padx=(20, 0), pady=10, fill="x", expand=True)
        ttk.Button(head, text="Stop", command=self._abort).pack(side="right", padx=(8, 16), pady=7)
        K.hairline(win).pack(fill="x")
        area = K.ScrollArea(win, max_width=4000, pad=(14, 12))
        area.pack(fill="both", expand=True)
        self.dash_frame = area.inner
        self._dash_canvas = area.canvas
        self._scroll_targets.append(area.canvas)
        self._dash_cols = None
        self._dash_n = 0
        self._build_dashboard(specs)
        area.inner.bind("<Configure>", lambda e: self._layout_dashboard(e.width), add="+")
        self.dash_hdr.configure(text="Waiting for the first sample…")
        win.deiconify()
        win.lift()

    def _reopen_dash_window(self):
        if self._dash_win is not None and self._alive(self._dash_win):
            self._dash_win.deiconify(); self._dash_win.lift()
        elif self._dash_specs:
            self._open_dash_window(self._dash_specs)
        else:
            self._note("warn", "The dashboard opens when logging starts. Choose parameters, then Start logging.")

    def _close_dash_window(self):
        """Closing the dashboard stops the live session."""
        if self._live_running:
            self._abort()
        w = self._dash_win
        if w is not None:
            try:
                w.destroy()
            except Exception:
                pass
        self._dash_win = self.dash_frame = None
        self.dash_tiles = {}

    def _build_dashboard(self, specs):
        for w in self.dash_frame.winfo_children():
            w.destroy()
        self.dash_tiles, self._dash_order = {}, []
        for sp in specs:
            label = sp["label"]
            tile = tk.Frame(self.dash_frame, bg=T.BORDER)
            inner = tk.Frame(tile, bg=T.BG)
            inner.pack(fill="both", expand=True, padx=1, pady=1)
            K.WrapLabel(inner, text=label, fg=T.MUTED, font=T.F_SMALL).pack(fill="x", padx=12, pady=(9, 0))
            val = tk.Label(inner, text="—", fg=T.FG, bg=T.BG, font=T.F_VALUE, bd=0, anchor="w")
            val.pack(fill="x", padx=12)
            mm = tk.Label(inner, text=" ", fg=T.FAINT, bg=T.BG, font=T.F_SMALL, bd=0, anchor="w")
            mm.pack(fill="x", padx=12, pady=(0, 9))
            self.dash_tiles[label] = {"value": val, "minmax": mm, "min": None, "max": None}
            self._dash_order.append(tile)
        self._layout_dashboard(self.dash_frame.winfo_width(), force=True)

    def _layout_dashboard(self, width, force=False):
        cols = max(1, min(8, (width if width > 1 else 900) // 176))
        if not force and cols == self._dash_cols:
            return
        self._dash_cols = cols
        for c in range(8):
            self.dash_frame.columnconfigure(c, weight=(1 if c < cols else 0), uniform=("d" if c < cols else ""))
        for i, tile in enumerate(self._dash_order):
            tile.grid(row=i // cols, column=i % cols, sticky="nsew", padx=5, pady=5)

    @staticmethod
    def _fmt_mm(num):
        if isinstance(num, float):
            return ("%.1f" % num) if abs(num) < 1000 else ("%.0f" % num)
        return str(num)

    def _update_dashboard(self, elapsed, rows, eff_hz=0.0):
        if not (self._dash_win is not None and self._alive(self._dash_win) and self.dash_tiles):
            return
        for label, num, disp in rows:
            tile = self.dash_tiles.get(label)
            if not tile:
                continue
            tile["value"].configure(text=(disp.split("=", 1)[1] if "=" in disp else disp))
            if num is None or isinstance(num, str):
                continue
            tile["min"] = num if tile["min"] is None else min(tile["min"], num)
            tile["max"] = num if tile["max"] is None else max(tile["max"], num)
            tile["minmax"].configure(text="%s – %s" % (self._fmt_mm(tile["min"]), self._fmt_mm(tile["max"])))
        self._dash_n += 1
        hz = ("  ·  %.1f Hz" % eff_hz) if eff_hz else ""
        self.dash_hdr.configure(text="Live  ·  %d:%02d  ·  %d samples%s" %
                                (int(elapsed) // 60, int(elapsed) % 60, self._dash_n, hz))

    def _dash_session_ended(self):
        try:
            if self._dash_win is not None and self._alive(self._dash_win):
                self.dash_hdr.configure(text=self.dash_hdr.cget("text").replace("Live", "Stopped", 1))
        except Exception:
            pass

    # ======================================================================================
    # Read page
    # ======================================================================================
    def _page_read(self):
        _head, body, actions = self._page("read", "Read", "Save the ECU's flash to a file. Read-only.")
        self._btn(actions, "Read ECU", self._do_read, style="Accent.TButton").pack(side="left")

        card = self._card(body, "What to read")
        ttk.Radiobutton(card.body, text="Full flash", value="full", variable=self.read_mode_var).pack(anchor="w")
        K.caption(card.body, "Every byte: loader, calibration and program. The size comes from the ECU's chip "
                             "(1 MB on 19BE2A). Takes a few minutes per MB.").pack(fill="x", padx=(26, 0))
        ttk.Radiobutton(card.body, text="Calibration only", value="cal", variable=self.read_mode_var).pack(
            anchor="w", pady=(8, 0))
        K.caption(card.body, "Much faster, 1 MB ECUs only. The loader and program are copied from the "
                             "reference image, which is checked against this ECU first.").pack(fill="x", padx=(26, 0))

        card = self._card(body, "Files")
        form = self._form(card.body)
        form.pack(fill="x")
        self._form_path(form, "Save to", self.out_var, self._browse_save,
                        note="A file or a folder. Leave blank for the backups folder, named "
                             "<ECU ID>_backup_<date>_<time>.bin.")
        self._form_path(form, "Reference image", self.ref_var, lambda: self._browse_bin(self.ref_var, "Select a reference image"),
                        note="Optional for a full read. Required for a calibration-only read.")
        K.Check(card.body, "Compare the read with the reference image", variable=self.compare_var,
                fg=T.FG).pack(fill="x", pady=(12, 0))
        self.read_note = K.caption(body, "", bg=T.BACKDROP)
        self.read_note.pack(fill="x", padx=2)

    def _browse_bin(self, var, title):
        from tkinter import filedialog
        p = filedialog.askopenfilename(title=title, filetypes=[("ROM image", "*.bin"), ("All files", "*.*")])
        if p:
            var.set(p)
        return p

    def _browse_save(self):
        from tkinter import filedialog
        p = filedialog.asksaveasfilename(title="Save the read as", defaultextension=".bin",
                                         filetypes=[("ROM image", "*.bin"), ("All files", "*.*")])
        if p:
            self.out_var.set(p)

    def _do_read(self):
        c = self.core
        out = self.out_var.get().strip() or None
        if out and not os.path.isdir(out) and not os.path.isdir(os.path.dirname(out) or "."):
            self._note("error", "The Save to folder does not exist: %s" % (os.path.dirname(out) or out))
            return
        ref = self.ref_var.get().strip() or None
        fast = (self.read_mode_var.get() == "cal")
        if ref and not os.path.isfile(ref):
            self._note("error", "Reference image not found: %s" % ref)
            return
        if fast and not ref:
            self._note("error", "A calibration-only read needs a reference image. Choose one, or read the full flash.")
            return
        diff = bool(ref) and self.compare_var.get()
        self._run("Read ECU",
                  lambda d: c.do_backup(d, out_path=out, verify_path=ref, fast=fast, do_diff=diff,
                                        abort=self._abort_evt.is_set),
                  allow_abort=True, show_output=True)

    # ======================================================================================
    # Write page
    # ======================================================================================
    def _page_write(self):
        phrase = self.core.FLASH_CONFIRM_PHRASE
        _head, body, _actions = self._page("write", "Write", "Write a calibration or a full image to the ECU.")

        card = self._card(body, "Image")
        form = self._form(card.body)
        form.pack(fill="x")
        e, _ = self._form_path(form, "Image file", self.fw_var, self._browse_fw,
                               note="A 1 MB .bin whose Cal ID is marked writable in Supported Calibrations.")
        e.bind("<Return>", lambda ev: self._load_fw(self.fw_var.get().strip()))
        e.bind("<FocusOut>", lambda ev: self._load_fw_if_changed(), add="+")
        self.fw_details = tk.Frame(card.body, bg=T.BG)         # shown once a file is chosen
        K.hairline(self.fw_details).pack(fill="x", pady=(14, 10))
        p = K.PropertyList(self.fw_details, label_width=96)
        p.pack(fill="x")
        p.add("cal", "Calibration", wrap=True)
        p.add("ecu_id", "ECU ID", mono=True)
        self.fw_badge = p.add_widget("gate", "Writing", lambda parent: K.Badge(parent, "No image", "muted"))
        p.add("tune", "Tune name", wrap=True)
        p.add("sums", "Checksums", wrap=True)
        p.add("file", "File", wrap=True)
        p.add("vq_patch", "VQ_Patch", wrap=True)
        self.fw_props = p
        self.fw_callout = K.Callout(self.fw_details, "danger", "")
        self._fw_callout_shown = self._fw_details_shown = False

        card = self._card(body, "Before you write")
        K.bullets(card.body, ["Engine off, key on.",
                              "Battery charger connected.",
                              "Vehicle stationary, nothing else using the OBD port.",
                              "Off-road or competition use, at your own risk (see Legal in Settings)."]).pack(fill="x")
        self.batt_rule = K.caption(card.body, "")
        self.batt_rule.pack(fill="x", pady=(6, 0))
        self._update_batt_rule()
        K.Check(card.body, "All of the above are true", variable=self.precond_var, fg=T.FG).pack(
            fill="x", pady=(8, 0))
        arm = K.Flow(card.body, gap=8)
        arm.pack(fill="x", pady=(10, 0))
        arm.add(ttk.Label(arm, text="Type %s to arm" % phrase, style="Field.TLabel"))
        self.arm_entry = K.entry(arm, self.arm_var, width=10, mono=True)
        arm.add(self.arm_entry)
        self.arm_badge = K.Badge(arm, "Not armed", "muted")
        arm.add(self.arm_badge, gap_before=4)

        card = self._card(body, "Write")
        row = K.OptionRow(card.body, "Calibration",
                          "The calibration block only. The ECU keeps its program, which must match the image.")
        row.pack(fill="x")
        self.restore_btn = ttk.Button(row.side, text="Write calibration", style="Danger.TButton", width=16,
                                      command=lambda: self._do_write("cal"))
        self.restore_btn.pack()
        card.divider()
        row = K.OptionRow(card.body, "Full",
                          "Calibration and program. Needed for VQ_Patch code, and to recover an interrupted write.")
        row.pack(fill="x")
        self.full_btn = ttk.Button(row.side, text="Write full", style="Danger.TButton", width=16,
                                   command=lambda: self._do_write("full"))
        self.full_btn.pack()
        self.write_hint = K.caption(card.body, "")
        self.write_hint.pack(fill="x", pady=(12, 0))

        card = self._card(body, "What happens")
        K.bullets(card.body, [
            "The battery voltage is measured, and the image and the ECU are checked against Supported "
            "Calibrations. Nothing is sent if any check fails.",
            "The file name is stamped into the image, the checksums are corrected, and the file is saved.",
            "The image is written. On success the file is set read-only.",
            "WAIT FOR COOLING FAN OFF. The fan runs during the write and for about 5 seconds after it.",
            "When Output says so, switch the key off for 15 seconds, then on.",
        ], numbered=True).pack(fill="x")
        K.caption(card.body, "A file that is already read-only is written exactly as it is.").pack(
            fill="x", pady=(6, 0))
        K.Callout(body, "info", "The ECU waits in its loader. Run Write full again to recover it.",
                  title="If a write is interrupted").pack(fill="x", pady=(0, 12))

    def _update_batt_rule(self):
        if hasattr(self, "batt_rule"):
            self.batt_rule.configure(text="The ECU must read the battery at %g V or more when the write starts. "
                                          "Change the minimum in Settings." % self.core.battery_min())

    def _browse_fw(self):
        p = self._browse_bin(self.fw_var, "Select the image to write")
        if p:
            self._load_fw(p)

    def _load_fw_if_changed(self):
        p = self.fw_var.get().strip()
        if p != (self.fw.path if self.fw is not None else getattr(self, "_fw_tried", "")):
            self._load_fw(p)

    def _load_fw(self, path):
        """Read the image and show what a write would make of it. Sets self._fw_block to the reason
        a write cannot start ('' when the image is fine). The same rules are enforced again, for
        real, by the write action itself."""
        c = self.core
        ep = c.ecu_profile
        self._fw_tried = path
        self.fw, block, kind = None, "", "danger"
        props = {k: "" for k in ("cal", "ecu_id", "tune", "sums", "file", "vq_patch")}
        badge = ("No image", "muted")
        if not path:
            block = "Choose an image."
            kind = None
        elif not os.path.isfile(path):
            block = "File not found: %s" % path
        else:
            try:
                fw = c.Firmware.load(path)
            except Exception as e:
                fw, block = None, "Could not read the file (%s)." % e
            if fw is not None:
                self.fw = fw
                ro = ep.is_read_only(path)
                props["file"] = "%s  (%s)" % (os.path.basename(path), "read-only" if ro else "writable")
                if not fw.size_ok():
                    block = ("This file is %s bytes. VQ_Flasher writes %s ECUs, so an image is exactly %s bytes."
                             % (format(fw.size, ","), ep.format_size(ep.ROM_SIZE), format(ep.ROM_SIZE, ",")))
                    badge = ("Not an image", "danger")
                else:
                    eid = fw.ecu_id()
                    props["ecu_id"] = eid or "not readable"
                    ti = fw.tuneinfo()
                    want = ep.tune_name_from_path(path)
                    props["tune"] = want                  # the file's own name: what the ECU will carry
                    props["vq_patch"] = ep.format_vq_header(fw.data).split(":", 1)[1].strip()
                    row = ep.match_supported(eid, self._supported)
                    layout = row["layout"] if row else ep.layout_for(fw.data)[0]
                    if layout and ep.layout_problem(layout, fw.data):
                        layout = None
                    rows = ep.all_checksum_rows(fw.data, layout) if layout else []
                    bad = sum(1 for r in rows if not r["ok"])
                    if row:
                        props["cal"] = row["cal_id"] + (("  ·  " + row["description"]) if row["description"] else "")
                    else:
                        props["cal"] = "Not in the list" if (eid and self._supported) else "Unknown"
                    if not self._supported:
                        block = "Supported Calibrations marks nothing writable (%s). See Settings." % (
                            self._supported_err or "no file")
                        badge = ("Nothing writable", "warn")
                    elif not eid:
                        block = "This image has no readable Cal ID, so it cannot be matched to a supported calibration."
                        badge = ("No Cal ID", "danger")
                    elif row is None:
                        det, marked, _e = ep.catalog_details(self._supported_path)
                        cid, d = ep.catalog_row_for(eid, det)
                        why = ep.write_row_problem(dict(d, cal_id=cid)) if (cid and marked and cid in marked) else ""
                        block = ("Calibration %s is not marked writable in Supported Calibrations (writable: %s)." %
                                 (eid, ", ".join(sorted(r["cal_id"] for r in self._supported))) +
                                 ((" Its row is marked Yes, but %s." % why) if why else ""))
                        badge = ("Not writable", "danger")
                    elif ep.image_chip_id(fw.data) != ep.row_write_chip(row):
                        block = ("This image's loader is %s, but Supported Calibrations gives %s the processor %s." %
                                 (ep.image_chip_id(fw.data) or "unidentified", row["cal_id"], ep.row_write_chip(row)))
                        badge = ("Other loader", "danger")
                    elif fw.size != ep.row_write_size(row):
                        block = ("This file is %s; Supported Calibrations gives %s ECUs %s." %
                                 (ep.format_size(fw.size), row["cal_id"], ep.format_size(ep.row_write_size(row))))
                        badge = ("Size mismatch", "danger")
                    elif ep.layout_problem(row["layout"], fw.data):
                        block = ("The Cal ID is listed, but this image does not fit its %s checksum layout (%s), "
                                 "so its checksums cannot be made right." %
                                 (row["layout"]["name"], ep.layout_problem(row["layout"], fw.data)))
                        badge = ("Other layout", "danger")
                    else:
                        badge = ("Supported calibration", "ok")
                    if ro:
                        stamp_ok = ti is not None and ti["name"] == want
                        props["sums"] = "All %d valid" % len(rows) if not bad else "%d of %d wrong" % (bad, len(rows))
                        if not block and (bad or not stamp_ok):
                            block = ("This file is read-only, and %s. A read-only file is never edited: clear its "
                                     "read-only flag (file Properties) to let VQ_Flasher stamp and correct it." %
                                     ("its checksums are not all valid" if bad else
                                      "its tune-name stamp does not match its file name"))
                            kind = "warn"
                    else:
                        props["sums"] = ("All %d valid" % len(rows)) if not bad else (
                            "%d of %d will be corrected on write" % (bad, len(rows)))
                    if not rows:
                        props["sums"] = "Not checked: no checksum layout in Supported Calibrations fits this file"
        for k, v in props.items():
            self.fw_props.set(k, v)
        self.fw_badge.set(*badge)
        self._fw_block = block
        show = bool(block) and kind is not None
        if show:
            self.fw_callout.set(kind=kind, text=block)
        if show != self._fw_callout_shown:
            if show:
                self.fw_callout.pack(fill="x", pady=(12, 0))
            else:
                self.fw_callout.pack_forget()
            self._fw_callout_shown = show
        details = bool(path)
        if details != self._fw_details_shown:
            if details:
                self.fw_details.pack(fill="x")
            else:
                self.fw_details.pack_forget()
            self._fw_details_shown = details
        self._refresh_write()

    def _refresh_write(self, *_):
        """Enable the two write buttons only when a write could start: a usable image, the checklist
        ticked, and the arm phrase typed. (The write action re-checks everything itself.)"""
        if not hasattr(self, "restore_btn"):
            return
        armed = (self.arm_var.get() == self.core.FLASH_CONFIRM_PHRASE)
        need = []
        if self._fw_block:
            need.append("choose an image" if not self.fw_var.get().strip() else "choose a supported image")
        if not self.precond_var.get():
            need.append("confirm the checklist")
        if not armed:
            need.append("type %s" % self.core.FLASH_CONFIRM_PHRASE)
        busy = getattr(self, "_ui_busy", False) or self._busy()
        ready = not need and not busy
        st = "normal" if ready else "disabled"
        self.restore_btn.configure(state=st)
        self.full_btn.configure(state=st)
        self.arm_badge.set("Armed" if armed else "Not armed", "warn" if armed else "muted")
        if busy:
            self.write_hint.configure(text="Busy - wait for the running job to finish.", fg=T.MUTED)
        elif need:
            self.write_hint.configure(text="To enable writing: %s." % ", ".join(need), fg=T.MUTED)
        else:
            self.write_hint.configure(text="Armed. The ECU is checked against the image before anything is written.",
                                      fg=T.WARN)

    def _do_write(self, mode):
        c = self.core
        if not self._current_dll():
            return
        fw = self.fw_var.get().strip()
        if (self._fw_block or not self.precond_var.get()
                or self.arm_var.get() != c.FLASH_CONFIRM_PHRASE or not os.path.isfile(fw)):
            self._refresh_write()
            return
        if mode == "full" and not self._confirm_full_write():
            self._set_status("Write full cancelled. Nothing was sent.", "info")
            return
        label = "Write full" if mode == "full" else "Write calibration"
        self._run(label, lambda d: c.do_recover(d, fw, mode=mode), show_output=True, write=True)

    def _full_write_dialog(self):
        """The confirmation shown before a Write full (calibration + program)."""
        return K.ConfirmDialog(
            self.root, "Write full", "Write calibration and program?",
            text="Write full rewrites the whole image: the calibration and the program.",
            bullets_=("It takes about 10 minutes.",
                      "The cooling fan runs the whole time."),
            callout=("A battery charger must be connected",
                     "The fan and the ECU run from the battery for the whole write. If the battery sags, the "
                     "write can stop partway and the truck will not start until it is written again."),
            kind="warn", confirm="Write full", confirm_style="Danger.TButton")

    def _confirm_full_write(self):
        return self._full_write_dialog().show()

    # ======================================================================================
    # Patch page
    # ======================================================================================
    def _page_patch(self):
        _head, body, actions = self._page("patch", "Patch", "Apply a VQ_Patch file to an image on disk. No hardware needed.")
        self.patch_btn = self._btn(actions, "Apply patch", self._do_patch, style="Accent.TButton")
        self.patch_btn.pack(side="left")

        card = self._card(body, "Files")
        form = self._form(card.body)
        form.pack(fill="x")
        self._form_path(form, "Base image", self.patch_base_var,
                        lambda: self._browse_bin(self.patch_base_var, "Select the base image (your current tune)"),
                        note="Your current tune. It is never changed.")
        self._form_path(form, "Patch file", self.patch_file_var, self._browse_patch_file,
                        note="The result is saved beside the base image as <name>_Patched.bin, checksums corrected.")
        K.Check(card.body, "Force: the base already carries this patch", variable=self.patch_force_var,
                fg=T.FG).pack(fill="x", pady=(14, 0))
        K.caption(card.body, "Only if the patcher refuses a base that you know already has this patch.").pack(
            fill="x", padx=(28, 0))

        K.Callout(body, "info", "A patch installs its default settings; tune them afterwards. "
                                "A patch that changes program code must be written with Write full."
                  ).pack(fill="x", pady=(0, 12))

        self.patch_card = K.Card(body, "Result")               # shown once there is a result
        self.patch_info = tk.Text(self.patch_card.body, height=4, wrap="word", state="disabled")
        T.style_readonly_text(self.patch_info)
        self.patch_info.pack(fill="x")

    def _browse_patch_file(self):
        from tkinter import filedialog
        p = filedialog.askopenfilename(title="Select a VQ_Patch file",
                                       filetypes=[("VQ_Patch", "*.vqpatch"), ("JSON", "*.json"), ("All files", "*.*")])
        if p:
            self.patch_file_var.set(p)

    def _patch_show(self, text):
        """Show the patch report in the Result card (which appears with the first result)."""
        if not self.patch_card.winfo_manager():
            self.patch_card.pack(fill="x", pady=(0, 12))
        t = self.patch_info
        t.configure(state="normal")
        t.delete("1.0", "end")
        t.insert("end", text)
        t.configure(state="disabled", height=max(2, min(22, text.count("\n") + 2)))

    def _do_patch(self):
        import binpatch
        base = self.patch_base_var.get().strip()
        patch = self.patch_file_var.get().strip()
        if not base or not os.path.isfile(base):
            self._note("error", "Choose a base image first.")
            return
        if not patch or not os.path.isfile(patch):
            self._note("error", "Choose a patch file first.")
            return
        out = binpatch.patched_path(base)
        if os.path.exists(out):
            from tkinter import messagebox
            if not messagebox.askyesno("Replace the file?", "%s already exists.\n\nReplace it?" % os.path.basename(out)):
                return
        try:
            rep = binpatch.apply_patch_file(base, patch, overwrite=True, force=self.patch_force_var.get())
        except Exception as e:
            self._patch_show("Patch failed - no file was written.\n\n%s" % e)
            self._note("error", "Patch failed: %s (no file written)" % e)
            return
        text = binpatch.format_report(rep)
        try:
            ep = self.core.ecu_profile
            text += "\n\n" + ep.format_vq_patch_info(ep.vq_patch_info(open(rep["out_path"], "rb").read()))
        except Exception:
            pass
        self._patch_show(text)
        self._note("ok", "Patched image saved: %s" % rep["out_path"])

    # ======================================================================================
    # Settings page
    # ======================================================================================
    def _page_settings(self):
        c = self.core
        _head, body, _actions = self._page("settings", "Settings", "Adapter, write safety, file locations and the legal notice.")

        card = self._card(body, "Adapter", "The J2534 pass-thru adapter on the OBD-II port.")
        row = tk.Frame(card.body, bg=T.BG)
        row.pack(fill="x")
        row.columnconfigure(0, weight=1)
        self.dll_combo = ttk.Combobox(row, textvariable=self.dll_var, font=T.F_BODY)
        self.dll_combo.grid(row=0, column=0, sticky="ew")
        self.dll_var.trace_add("write", lambda *_: self._update_bits())
        self._btn(row, "Detect", self._detect).grid(row=0, column=1, padx=(8, 0))
        self.bit_lbl = K.caption(card.body, "")
        self.bit_lbl.pack(fill="x", pady=(6, 0))
        btns = K.Flow(card.body, gap=8)
        btns.pack(fill="x", pady=(10, 0))
        btns.add(self._btn(btns, "Link test", lambda: self._run("Link test", c.do_probe, show_output=True)))
        btns.add(self._btn(btns, "Save as default", self._set_default_dll))

        card = self._card(body, "Write safety")
        tk.Label(card.body, text="Minimum battery voltage", fg=T.FG2, bg=T.BG, font=T.F_BODY, bd=0, padx=0,
                 pady=0, anchor="w").pack(fill="x")
        row = K.Flow(card.body, gap=8)
        row.pack(fill="x", pady=(4, 0))
        self.batt_entry = K.entry(row, self.batt_min_var, width=7)
        row.add(self.batt_entry)
        row.add(tk.Label(row, text="V", fg=T.FG2, bg=T.BG, font=T.F_BODY, bd=0))
        row.add(self._btn(row, "Default (%g V)" % c.BATT_MIN_DEFAULT, self._reset_batt_min, lock=False),
                gap_before=4)
        self.batt_entry.bind("<Return>", lambda e: self._save_batt_min(), add="+")
        self.batt_entry.bind("<FocusOut>", lambda e: self._save_batt_min(), add="+")
        self.batt_note = K.caption(card.body, "")
        self.batt_note.pack(fill="x", pady=(4, 0))
        self._show_batt_note()

        card = self._card(body, "Files")
        form = self._form(card.body)
        form.pack(fill="x")
        _e, self.cal_status = self._form_path(
            form, "Supported calibrations", self.supported_csv_var, self._browse_supported_csv, note="",
            extra=(("Reload", lambda: self._reload_supported(save=True)),))
        e, self.ram_status = self._form_path(
            form, "Address lists", self.addr_dir_var, None, note="",
            extra=(("Open folder", self._open_addresses), ("Reload", self._reload_catalog)))
        e.configure(state="readonly")
        self._form_path(form, "Log folder", self.log_dir_var, self._browse_log_dir,
                        note="Logger CSV files are saved here.")

        card = self._card(body, "Checksum layouts")
        self.find_sums_btn = self._btn(card.actions, "Find in a file…", self._find_checksums, lock=False)
        self.find_sums_btn.pack()
        self.layout_status = K.caption(card.body, "")
        self.layout_status.pack(fill="x")
        K.caption(card.body, "Find in a file searches a .bin for its checksums and puts a Checksum Layout cell in "
                  "Output, ready to paste into a new row. No hardware needed.").pack(fill="x", pady=(6, 0))
        self._update_files_status()

        card = self._card(body, "Taskbar shortcut")
        self.shortcut_btn = self._btn(card.actions, "Make shortcut", self._make_shortcut, lock=False)
        self.shortcut_btn.pack()
        K.caption(card.body, "Makes VQ_Flasher.lnk beside the launcher, with the VQ_Flasher icon. Right-click it, "
                  "then Pin to taskbar. Make it again after moving or renaming the folder.").pack(fill="x")

        card = self._card(body, "Keyboard")
        keys = tk.Frame(card.body, bg=T.BG)
        keys.pack(fill="x")
        keys.columnconfigure(1, weight=1)
        for r, (k, what) in enumerate((("Ctrl+1 … Ctrl+6", "Switch page"), ("F5", "Start or stop logging"),
                                       ("Esc", "Stop the running job"), ("Ctrl+L", "Clear the output"),
                                       ("Ctrl+S", "Save the output"))):
            tk.Label(keys, text=k, fg=T.FG, bg=T.BG, font=T.F_MONO, bd=0, anchor="w").grid(
                row=r, column=0, sticky="w", padx=(0, 20), pady=2)
            tk.Label(keys, text=what, fg=T.FG2, bg=T.BG, font=T.F_BODY, bd=0, anchor="w").grid(
                row=r, column=1, sticky="w", pady=2)

        card = self._card(body, "Legal")
        for i, (head, text) in enumerate(c.ecu_profile.LEGAL_POINTS):
            K.WrapLabel(card.body, text=head, fg=T.FG, bg=T.BG, font=T.F_STRONG).pack(
                fill="x", pady=((12 if i else 0), 2))
            K.WrapLabel(card.body, text=text, fg=T.FG2, bg=T.BG, font=T.F_BODY).pack(fill="x")

        K.caption(body, "%s %s  ·  settings are stored in %s" % (c.APP_TITLE, c.APP_VERSION, c._cfg_path()),
                  bg=T.BACKDROP).pack(fill="x", padx=2)

    # -- write safety ----------------------------------------------------------------------------
    def _show_batt_note(self, error=None):
        if error:
            self.batt_note.configure(fg=T.DANGER, text=error)
        else:
            self.batt_note.configure(fg=T.MUTED, text="A write is refused when the ECU reads the battery lower "
                                     "than this. If the ECU does not report it, Output shows a warning.")
        self._update_batt_rule()

    def _save_batt_min(self):
        c = self.core
        v = c.parse_batt_min(self.batt_min_var.get())
        if v is None:
            self._show_batt_note("Enter a voltage from %g to %g V. The minimum stays at %g V." %
                                 (c.BATT_MIN_RANGE + (c.battery_min(),)))
            return
        if v == c.BATT_MIN_DEFAULT:
            changed = self._cfg.pop("battery_min_v", None) is not None
        else:
            changed = self._cfg.get("battery_min_v") != v
            self._cfg["battery_min_v"] = v
        if changed:
            c._save_cfg(self._cfg)
            self._note("ok", "Minimum battery voltage for a write: %g V." % v)
        self.batt_min_var.set("%g" % v)
        self._show_batt_note()

    def _reset_batt_min(self):
        self.batt_min_var.set("%g" % self.core.BATT_MIN_DEFAULT)
        self._save_batt_min()

    def _waiting_for_layout(self):
        """The Yes Cal IDs held back only because no checksum layout row lists them yet (a normal state: each
        program needs a read before it gets a layout), or None when the note says anything else."""
        import re
        err, why = self._supported_err, self.core.ecu_profile.NO_LAYOUT_WHY
        if not (self._supported and err) or not all(p.endswith(why) for p in err.split("; ")):
            return None
        return ", ".join(i for m in re.findall(r"\(([^)]*)\) is marked Yes", err) for i in m.split(", "))

    def _update_files_status(self):
        if hasattr(self, "cal_status"):
            ids = ", ".join(sorted(r["cal_id"] for r in self._supported))
            waiting = self._waiting_for_layout()
            if waiting:
                self.cal_status.configure(fg=T.MUTED, text="Writable: %s. No checksum layout row lists %s yet, so "
                                          "they are not written. This file decides what may be written: rows marked "
                                          "Yes, with their ECU Size, Processor and a checksum layout." % (ids, waiting))
            elif self._supported_err:
                self.cal_status.configure(fg=T.WARN, text="Writable: %s. Note: %s." %
                                          (ids or "none", self._supported_err))
            else:
                self.cal_status.configure(fg=T.MUTED, text="Writable: %s. This file decides what may be written: "
                                          "rows marked Yes, with their ECU Size, Processor and a checksum layout."
                                          % (ids or "none"))
        if hasattr(self, "layout_status"):
            lays = self.core.ecu_profile.checksum_layouts()
            if lays:
                self.layout_status.configure(fg=T.MUTED, text=(
                    "From Supported Calibrations: %s. Each says where one ECU program keeps its checksums. A write "
                    "needs one marked Yes that lists its Cal ID." % ", ".join(
                        "%s (%s)" % (l["name"], "wrong: see the note above" if l["error"] else
                                     "marked Yes" if l["proven"] else "not marked Yes") for l in lays)))
            else:
                self.layout_status.configure(fg=T.WARN, text="Supported Calibrations lists no checksum layout, so "
                                             "checksums are not checked and nothing can be written.")
        if hasattr(self, "ram_status"):
            lists = sorted(self.core.address_lists())
            self.ram_status.configure(
                fg=(T.MUTED if lists else T.WARN),
                text=("One list per calibration, named <Cal ID>_RAM_addresses.csv. Found: %s." % ", ".join(lists))
                if lists else "No lists found. The Logger shows the built-in list for calibration %s." %
                self.core.BUILTIN_CAL_ID)

    def _reload_supported(self, save=False, announce=True):
        """(Re)load the Supported Calibrations list. With save=True the path in Settings is stored first
        (blank = the default file next to the launcher)."""
        c = self.core
        if save:
            p = self.supported_csv_var.get().strip()
            default = os.path.join(c._root_dir(), c.ecu_profile.SUPPORTED_CSV_NAME)
            store = "" if (not p or os.path.normcase(os.path.abspath(p)) == os.path.normcase(default)) else p
            if store != (self._cfg.get("supported_csv") or ""):
                self._cfg["supported_csv"] = store
                c._save_cfg(self._cfg)
            if not p:
                self.supported_csv_var.set(default)
        self._supported, self._supported_err, self._supported_path = c.load_supported()
        self._update_files_status()
        if hasattr(self, "fw_props") and getattr(self, "_fw_tried", ""):
            self._load_fw(self._fw_tried)
        if announce:
            waiting = self._waiting_for_layout()
            if waiting:
                self._note("ok", "Supported Calibrations loaded. Writable: %s. No checksum layout yet: %s." %
                           (", ".join(sorted(r["cal_id"] for r in self._supported)), waiting))
            elif self._supported_err:
                full = "Supported Calibrations: %s." % self._supported_err
                self._note("warn", full if len(full) <= 90 else       # the status bar is one line: point to the rest
                           "Supported Calibrations needs attention: see the note under it in Settings.")
            else:
                self._note("ok", "Supported Calibrations loaded. Writable: %s." %
                           ", ".join(sorted(r["cal_id"] for r in self._supported)))

    def _browse_supported_csv(self):
        from tkinter import filedialog
        p = filedialog.askopenfilename(title="Select the Supported Calibrations list",
                                       filetypes=[("CSV", "*.csv"), ("All files", "*.*")])
        if p:
            self.supported_csv_var.set(p)
            self._reload_supported(save=True)

    def _make_shortcut(self):
        """Make the taskbar shortcut on a thread (PowerShell takes a few seconds); its lines go to Output."""
        import threading
        self.shortcut_btn.state(["disabled"])
        self._set_status("Making the shortcut…")
        lines, result = [], []

        def work():                                  # no Tk calls here: the main thread picks up the result
            try:
                result.append(self.core.do_shortcut(log=lines.append))
            except Exception as e:
                lines[:] = ["  Could not make the shortcut (%s)." % e]
                result.append(1)

        def check():
            if result:
                self._shortcut_done(result[0], lines)
            else:
                self.root.after(100, check)
        threading.Thread(target=work, daemon=True).start()
        self.root.after(100, check)

    def _shortcut_done(self, rc, lines):
        self.shortcut_btn.state(["!disabled"])
        for ln in lines:
            self._append("info" if rc == 0 else "error", ln.strip())
        if rc == 0:
            self._set_status("Shortcut made: VQ_Flasher.lnk beside the launcher. Right-click it, then Pin to taskbar.", "ok")
        else:
            self._set_status("Could not make the shortcut - see Output.", "error")
            self._show_output()

    def _find_checksums(self):
        """Search a .bin for its checksum layout on a thread (a few seconds); its lines go to Output."""
        import threading
        from tkinter import filedialog
        p = filedialog.askopenfilename(title="Select a .bin to search for its checksums",
                                       filetypes=[("ROM image", "*.bin"), ("All files", "*.*")])
        if not p:
            return
        self.find_sums_btn.state(["disabled"])
        self._set_status("Searching %s for its checksums…" % os.path.basename(p))
        lines, result = [], []

        def work():                                  # no Tk calls here: the main thread picks up the result
            try:
                result.append(self.core.do_find_checksums(p, log=lines.append))
            except Exception as e:
                lines.append("Could not search the file (%s)." % e)
                result.append(1)

        def check():
            if not result:
                self.root.after(100, check)
                return
            self.find_sums_btn.state(["!disabled"])
            self._show_output()
            self._append("phase", "── Find checksums")
            for ln in lines:
                self._append("info", ln)
            self._update_files_status()
            if result[0] == 0:
                self._set_status("Checksum layout found: the cell to paste is in Output.", "ok")
            else:
                self._set_status("No usable checksum layout found in %s - see Output." % os.path.basename(p), "warn")
        threading.Thread(target=work, daemon=True).start()
        self.root.after(100, check)

    def _open_addresses(self):
        d = self.core.addresses_dir()
        try:
            os.makedirs(d, exist_ok=True)
            os.startfile(d)
        except Exception as e:
            self._note("error", "Could not open the Addresses folder (%s)." % e)

    def _browse_log_dir(self):
        from tkinter import filedialog
        d = filedialog.askdirectory(title="Folder for Logger CSV files")
        if d:
            self.log_dir_var.set(d)
            # Only a custom choice is stored: the default (logs beside the launcher) is left unsaved so
            # the program keeps writing beside itself after the folder is renamed, moved or copied.
            if d != self.core._default_logs_dir() and d != self._cfg.get("log_dir"):
                self._cfg["log_dir"] = d
                self.core._save_cfg(self._cfg)

    # -- adapter ---------------------------------------------------------------------------------
    def _detect(self, initial=False):
        c = self.core
        ads = c.discover_adapters()
        vals = [d for (_n, d) in ads]
        saved = (self._cfg.get("dll") or "").strip()
        if saved and saved not in vals:
            vals = vals + [saved]
        self.dll_combo["values"] = vals
        if not self.dll_var.get():
            if saved:
                self.dll_var.set(saved)
            elif vals:
                self.dll_var.set(vals[0])
        self._update_bits()
        if not initial:
            self._note("ok" if ads else "warn",
                       ("%d adapter%s found." % (len(ads), "" if len(ads) == 1 else "s")) if ads
                       else "No J2534 adapters found in the registry.")

    def _set_default_dll(self):
        dll = self.dll_var.get().strip()
        if not dll:
            self._note("error", "Choose an adapter first.")
            return
        self._cfg["dll"] = dll
        self.core._save_cfg(self._cfg)
        self._note("ok", "Default adapter saved: %s" % dll)

    def _update_bits(self, *_):
        c = self.core
        p = self.dll_var.get().strip()
        pybits = ctypes.sizeof(ctypes.c_void_p) * 8
        b = c.dll_bits(p) if p else None
        if not p:
            text, col, dot, chip = "No adapter selected. Detect lists the installed ones.", T.MUTED, T.FAINT, "No adapter"
        elif not b:
            text, col, dot = "This file was not found.", T.DANGER, T.DANGER
            chip = "%s (missing)" % (os.path.basename(p) or p)
        elif b != pybits:
            text = "This adapter is %d-bit but the program is running as %d-bit. Use a %d-bit adapter DLL." % (b, pybits, pybits)
            col, dot, chip = T.WARN, T.WARN, "%s (%d-bit)" % (os.path.basename(p), b)
        else:
            text, col, dot, chip = "%d-bit adapter, matches this program." % b, T.MUTED, T.OK, os.path.basename(p)
        if hasattr(self, "bit_lbl"):
            self.bit_lbl.configure(text=text, fg=col)
        if hasattr(self, "conn_chip"):
            self.conn_chip.configure(text=chip)
            self.conn_dot.configure(fg=dot)

    def _current_dll(self):
        dll = self.dll_var.get().strip()
        if not dll:
            self._select_page("settings")
            self._note("error", "Choose a J2534 adapter first.")
            return None
        return dll

    # ======================================================================================
    # running jobs
    # ======================================================================================
    def _busy(self):
        return bool(self.worker and self.worker.is_alive())

    def _run(self, label, fn, allow_abort=False, show_output=False, live=False, write=False):
        """Run fn(dll) on a worker thread; its printed output streams into the output panel."""
        if self._busy():
            return
        dll = self._current_dll()
        if not dll:
            return
        if dll != self._cfg.get("dll"):               # remember the adapter actually used
            self._cfg["dll"] = dll
            self.core._save_cfg(self._cfg)
        if show_output:
            self._show_output()
        self._abort_evt.clear()
        self._job, self._live_running, self._job_write = label, live, write
        self._set_busy(True, allow_abort)
        self._set_status("%s…" % label)
        self._append("phase", "── %s" % label)
        core, q = self.core, self.q

        class _Writer:
            def __init__(self):
                self.buf = ""

            def write(self, s):
                self.buf += s
                while True:
                    i_n, i_r = self.buf.find("\n"), self.buf.find("\r")
                    if i_n < 0 and i_r < 0:
                        break
                    if i_r < 0 or (0 <= i_n < i_r):
                        idx, transient = i_n, False
                    else:
                        idx, transient = i_r, True
                    line, self.buf = self.buf[:idx], self.buf[idx + 1:]
                    q.put(("line", line, transient))

            def flush(self):
                pass

        def work():
            w, old, rc = _Writer(), sys.stdout, None
            sys.stdout = w
            core._PROGRESS_HOOK[0] = lambda frac, text: q.put(("progress", frac, text))
            core._PROGRESS_LAST[0] = 0.0
            core._RESULT_HOOK[0] = lambda kind, data: q.put(("result", kind, data))
            try:
                rc = fn(dll)
            except Exception as e:
                q.put(("line", "%s: %s" % (type(e).__name__, e), False))
                rc = 1
            finally:
                core._PROGRESS_HOOK[0] = None
                core._RESULT_HOOK[0] = None
                if w.buf:
                    q.put(("line", w.buf, False))
                sys.stdout = old
                q.put(("done", label, rc))

        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def _set_progress(self, frac):
        if self._prog_waiting:                       # first real figure: stop the "working" animation
            self.prog.stop()
            self.prog.configure(mode="determinate")
            self._prog_waiting = False
        self.prog["value"] = frac

    def _abort(self):
        if not self._busy():
            return
        self._abort_evt.set()
        self._set_status("Stopping…", "warn")

    def _set_busy(self, busy, allow_abort=False):
        self._ui_busy = busy                         # set before the worker exists, cleared after it ends
        for b in self.action_btns:
            try:
                b.configure(state=("disabled" if busy else "normal"))
            except Exception:
                pass
        if busy:                                     # "working" until the job reports a figure
            self.prog.configure(mode="indeterminate", value=0)
            self.prog.grid()
            self.prog.start(16)
            self._prog_waiting = True
            if allow_abort:
                self.abort_btn.grid()
        else:
            self.prog.stop()
            self.prog.configure(mode="determinate", value=0)
            self.prog.grid_remove()
            self.abort_btn.grid_remove()
            self._prog_waiting = False
        if busy and self._live_running:
            self.live_btn.configure(text="Stop logging", style="TButton", state="normal")
        else:
            self.live_btn.configure(text="Start logging", style="Accent.TButton",
                                    state=("disabled" if busy else "normal"))
        self._refresh_write()

    def _poll(self):
        try:
            while True:
                item = self.q.get_nowait()
                kind = item[0]
                if kind == "line":
                    _, text, transient = item
                    if sys.__stdout__ is not None:
                        try:
                            sys.__stdout__.write(text + ("\r" if transient else "\n"))
                            sys.__stdout__.flush()
                        except Exception:
                            pass
                    self._append(self._classify(text), text, transient)
                    frac = self._progress_of(text)
                    if frac is not None:
                        self._set_progress(frac)
                elif kind == "progress":
                    self._set_progress(item[1])
                    self._set_status(item[2], "warn" if str(item[2]).startswith(self.core.FAN_NOTE) else "info")
                elif kind == "sample":
                    self._update_dashboard(item[1], item[2], item[3] if len(item) > 3 else 0.0)
                elif kind == "result":
                    self._on_result(item[1], item[2])
                elif kind == "done":
                    self._on_done(item[1], item[2])
        except queue.Empty:
            pass
        self.root.after(50, self._poll)

    def _on_result(self, kind, data):
        if kind == "identity":
            self._set_identity(data)
        elif kind == "dtc":
            self._set_dtcs(data if data.get("responded") else {})
        elif kind == "read":
            size = self.core.ecu_profile.format_size(data["size"]) if data.get("size") else ""
            self.read_note.configure(text="Last read: %s  (ECU ID %s%s)" % (
                data.get("path"), data.get("ecu_id") or "not readable", (", " + size) if size else ""))
            self._job_warn = data.get("warn") or ""
            self._set_ecu_id(data.get("ecu_id"))
        elif kind == "ecu_id":
            self._set_ecu_id(data.get("ecu_id"))

    def _on_done(self, label, rc):
        was_live, was_write = self._live_running, getattr(self, "_job_write", False)
        job_warn, self._job_warn = getattr(self, "_job_warn", ""), ""
        self._job, self._live_running = None, False
        self.worker = None
        self._set_busy(False)
        if was_live:
            self._dash_session_ended()
        if was_write:                                # the write may have stamped, saved and locked the file
            p = self.fw_var.get().strip()
            if p and os.path.isfile(p):
                self._load_fw(p)
            self.arm_var.set("")                     # one arming per write
        if rc in (0, None) and was_write:            # the write is in: what the user does next
            self._set_status("%s finished. %s, then key off 15 s, key on." % (label, self.core.FAN_NOTE), "ok")
        elif rc in (0, None) and job_warn:
            self._set_status("%s finished, but %s. See Output." % (label, job_warn), "warn")
            self._show_output()
        elif rc in (0, None):
            self._set_status("%s finished." % label, "ok")
        elif rc == 2 or (self._abort_evt.is_set() and not was_write):
            self._set_status("%s stopped." % label, "warn")
        else:
            self._set_status("%s failed - see Output." % label, "error")
            self._show_output()

    @staticmethod
    def _classify(line):
        low = line.lower()
        if any(k in low for k in ("fail", "error", "mismatch", "aborted", "refus", "<<<")):
            return "error"
        if low.lstrip().startswith("=>") or "power-cycle" in low:
            return "phase"
        if "cooling fan" in low:
            return "warn"
        if any(k in low for k in (" ok", "ok:", "intact", "armed", "done", "identical", "restored",
                                  "unlocked", "granted", "success", "saved", "match -", "cleared")):
            return "ok"
        if any(k in low for k in ("precondition", "note", "warn")):
            return "warn"
        return "info"

    def _progress_of(self, line):
        m = self._FRAC.search(line)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            return (a / b) if b else None
        m = self._PCT.search(line)
        if m:
            try:
                return min(1.0, float(m.group(1)) / 100.0)
            except ValueError:
                return None
        return None

    # -- closing -----------------------------------------------------------------------------------
    def _on_close(self):
        if self._busy():
            from tkinter import messagebox
            msg = ("A write is in progress. Closing now interrupts it and leaves the ECU in its loader "
                   "until it is written again.\n\nClose anyway?") if getattr(self, "_job_write", False) else (
                   "%s is still running.\n\nClose anyway?" % (self._job or "A job"))
            if not messagebox.askokcancel("Still working", msg, icon="warning", default="cancel"):
                return
            self._abort_evt.set()
        try:
            if self.root.state() == "normal":
                size = "%dx%d" % (self.root.winfo_width(), self.root.winfo_height())
                if size != self._cfg.get("window"):
                    self._cfg["window"] = size
                    self.core._save_cfg(self._cfg)
        except Exception:
            pass
        self.root.destroy()
