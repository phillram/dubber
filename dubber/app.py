"""The Dubber window: pick a picture or a video, add sound files, and make one
video per sound file, each as long as its sound."""

from __future__ import annotations

import ctypes
import json
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import av
from PIL import Image, ImageTk

from dubber import __version__, engine
from dubber.paths import DATA_DIR, ICON, SETTINGS_FILE, VOICEMAIL

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    BaseTk = TkinterDnD.Tk
except Exception:  # drag and drop is a nicety; everything else works without it
    DND_FILES, BaseTk = None, tk.Tk

BG, PANEL, FIELD, HOVER = "#1e1f22", "#2b2d31", "#383a40", "#4e5058"
FG, MUTED, ACCENT = "#e6e6e6", "#9a9ca3", "#5865f2"
GOOD, WARN, BAD = "#3ba55d", "#faa61a", "#ed4245"

BUILT_IN = "voicemail"          # settings value for the built-in voicemail picture

FORMATS = {"mp4": "MP4", "mkv": "MKV"}
SOUNDS = {"lossless": "Lossless (ALAC / FLAC)", "aac": "AAC (smaller)"}
PICTURES = {"high": "Very high quality", "lossless": "Lossless (4:4:4)"}
SIZES = {"original": "Original size", "4k": "Fit inside 4K", "1080p": "Fit inside 1080p"}

COLUMNS = (  # id, heading, width, anchor, stretch
    ("name", "Sound file", 260, "w", True),
    ("length", "Length", 70, "e", False),
    ("codec", "Sound", 80, "w", False),
    ("status", "Status", 420, "w", True),
)

SOUND_TYPES = [("Sound and video files", " ".join(
    f"*{e}" for e in sorted(engine.SOUND_EXTS | engine.VIDEO_EXTS))), ("All files", "*.*")]
PICTURE_TYPES = [("Pictures and videos", " ".join(
    f"*{e}" for e in sorted(engine.IMAGE_EXTS | engine.VIDEO_EXTS))),
    ("Pictures", " ".join(f"*{e}" for e in sorted(engine.IMAGE_EXTS))),
    ("Videos", " ".join(f"*{e}" for e in sorted(engine.VIDEO_EXTS))), ("All files", "*.*")]


@dataclass(eq=False)
class Row:
    path: Path
    duration: float | None = None
    codec: str = ""
    status: str = "Reading…"
    output: Path | None = None
    error: bool = False             # can't be read: can't be made
    failed: bool = False            # making it failed: tried again next time


def clock(seconds: float | None) -> str:
    if seconds is None:
        return ""
    s = int(round(seconds))
    h, m, s = s // 3600, s // 60 % 60, s % 60
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


# --- Small helpers, as in Leveler and Splicer -----------------------------------------

class Tooltip:
    """A short explanation that appears when the pointer rests on a widget."""

    def __init__(self, widget: tk.Misc, text: str):
        self.widget, self.text, self.tip, self.pending = widget, text, None, None
        widget.bind("<Enter>", self._schedule, add=True)
        widget.bind("<Leave>", self._hide, add=True)
        widget.bind("<ButtonPress>", self._hide, add=True)

    def _schedule(self, _):
        self.pending = self.widget.after(500, self._show)

    def _show(self):
        x = self.widget.winfo_rootx()
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
        self.tip = tk.Toplevel(self.widget, bg=HOVER)
        self.tip.wm_overrideredirect(True)
        self.tip.wm_geometry(f"+{x}+{y}")
        tk.Label(self.tip, text=self.text, bg="#111214", fg=FG, justify="left",
                 wraplength=380, padx=8, pady=5, font=("Segoe UI", 9)
                 ).pack(padx=1, pady=1)

    def _hide(self, _=None):
        if self.pending:
            self.widget.after_cancel(self.pending)
            self.pending = None
        if self.tip:
            self.tip.destroy()
            self.tip = None


def tip(widget, text):
    Tooltip(widget, text)
    return widget


def dark_title_bar(window: tk.Misc) -> None:
    """Ask Windows 10/11 for a dark title bar. Harmless anywhere else."""
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        on = ctypes.c_int(1)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE, and its pre-20H1 number
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(on), 4) == 0:
                break
        flags = 0x27  # SWP_NOSIZE | NOMOVE | NOZORDER | FRAMECHANGED | NOACTIVATE
        ctypes.windll.user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, flags)
    except Exception:
        pass


def on_screen(geometry: str) -> bool:
    try:
        size, x, y = geometry.replace("+-", "+").split("+")[:3]
        w, h = (int(v) for v in size.split("x"))
        return w > 200 and h > 200 and int(x) >= -50 and int(y) >= -50
    except ValueError:
        return False


def preview_of(path: Path, box: tuple[int, int]) -> tuple[Image.Image, str]:
    """A thumbnail of a picture, or of a video's first frame, and a line about it."""
    if engine.is_image(path):
        image = engine.load_picture(path)
        about = f"Picture, {image.width}×{image.height}"
    else:
        with av.open(str(path)) as c:
            if not c.streams.video:
                raise ValueError("This file has no picture")
            s = c.streams.video[0]
            image = next(c.decode(s)).to_image()
            length = c.duration / av.time_base if c.duration else None
            about = (f"Video, {engine.codec_name(s.codec_context.name)} "
                     f"{s.codec_context.width}×{s.codec_context.height}, {clock(length)}: "
                     "copied as it is, looped or cut to fit the sound")
    image = image.copy()
    image.thumbnail(box, Image.LANCZOS)
    return image, about


# --- The window -----------------------------------------------------------------------

class App(BaseTk):
    def __init__(self):
        super().__init__()
        self.title("Dubber")
        self.configure(bg=BG)
        if ICON.exists():
            try:
                self.iconbitmap(default=str(ICON))
            except tk.TclError:
                pass
        self.scale = self.winfo_fpixels("1i") / 96
        self.settings = self._load_settings()
        self.rows: dict[str, Row] = {}
        self.events: queue.Queue = queue.Queue()
        self.probe_jobs: queue.Queue = queue.Queue()
        self.cancel = threading.Event()
        self.busy = False
        self.picture: Path | None = None
        self.picture_token = ""        # what's saved: a path, or BUILT_IN
        self.thumb = None
        self.last_output: Path | None = None

        self._style()
        self._build()
        threading.Thread(target=self._prober, daemon=True).start()
        self._restore_picture()
        self._sync()

        width, height = int(980 * self.scale), int(680 * self.scale)
        self.minsize(int(760 * self.scale), int(520 * self.scale))
        geometry = self.settings.get("geometry", "")
        self.geometry(geometry if on_screen(geometry) else f"{width}x{height}")
        self.bind("<Map>", lambda e: e.widget is self and dark_title_bar(self), add=True)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind("<Delete>", lambda e: self.remove_selected())
        self.bind("<Control-a>", lambda e: self.tree.selection_set(self.tree.get_children()))
        self.after(50, self._pump)

    # --- Settings ---

    def _load_settings(self) -> dict:
        try:
            return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save_settings(self):
        self.settings.update(
            geometry=self.geometry(), picture=self.picture_token,
            container=self._key(FORMATS, self.format_var), sound=self._key(SOUNDS, self.sound_var),
            quality=self._key(PICTURES, self.quality_var), size=self._key(SIZES, self.size_var),
            save_here=self.here_var.get(), folder=self.folder_var.get())
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            tmp = SETTINGS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.settings, indent=2), encoding="utf-8")
            os.replace(tmp, SETTINGS_FILE)
        except OSError:
            pass

    @staticmethod
    def _key(choices: dict, var: tk.StringVar) -> str:
        return next((k for k, v in choices.items() if v == var.get()), next(iter(choices)))

    def _on_close(self):
        if self.busy and not messagebox.askyesno(
                "Dubber", "A video is still being made. Stop and close?", parent=self):
            return
        self.cancel.set()
        self._save_settings()
        self.destroy()

    # --- Building ---

    def _style(self):
        st = ttk.Style(self)
        st.theme_use("clam")
        st.configure(".", background=BG, foreground=FG, fieldbackground=FIELD,
                     bordercolor=FIELD, lightcolor=FIELD, darkcolor=FIELD,
                     troughcolor=PANEL, arrowcolor=FG, selectbackground=ACCENT,
                     selectforeground="white", insertcolor=FG, font=("Segoe UI", 9))
        st.map(".", foreground=[("disabled", "#62646b")])
        st.configure("TButton", background=FIELD, padding=(10, 3), borderwidth=0, width=-4)
        st.map("TButton", background=[("pressed", ACCENT), ("active", HOVER)])
        st.configure("Accent.TButton", background=ACCENT, foreground="white",
                     padding=(16, 5), font=("Segoe UI", 10, "bold"))
        st.map("Accent.TButton", background=[("active", "#4752c4"), ("disabled", FIELD)])
        st.configure("Muted.TLabel", foreground=MUTED)
        st.configure("Section.TLabel", foreground=FG, font=("Segoe UI", 10, "bold"))
        st.configure("Panel.TFrame", background=PANEL)
        st.configure("Panel.TLabel", background=PANEL, foreground=FG)
        st.configure("PanelMuted.TLabel", background=PANEL, foreground=MUTED)
        st.configure("Path.TLabel", background=FIELD, foreground=FG, padding=(6, 3))
        st.configure("TRadiobutton", background=BG, indicatorbackground=FIELD,
                     indicatorforeground="white", indicatormargin=(0, 0, 4, 0))
        st.map("TRadiobutton", background=[("active", BG)],
               indicatorbackground=[("selected", ACCENT)])
        st.configure("TCombobox", padding=(4, 2), arrowsize=12)
        st.map("TCombobox", fieldbackground=[("readonly", FIELD), ("disabled", PANEL)],
               foreground=[("readonly", FG)], background=[("active", HOVER)],
               selectbackground=[("readonly", FIELD)], selectforeground=[("readonly", FG)])
        self.option_add("*TCombobox*Listbox.background", PANEL)
        self.option_add("*TCombobox*Listbox.foreground", FG)
        self.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        self.option_add("*TCombobox*Listbox.selectForeground", "white")
        st.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor=FIELD,
                     bordercolor=FIELD, lightcolor=ACCENT, darkcolor=ACCENT)
        st.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=FG,
                     rowheight=int(24 * self.scale), borderwidth=0)
        st.map("Treeview", background=[("selected", ACCENT)],
               foreground=[("selected", "white")])
        st.configure("Treeview.Heading", background=FIELD, foreground=MUTED,
                     borderwidth=0, padding=(6, 3))
        st.map("Treeview.Heading", background=[("active", HOVER)])
        st.configure("Vertical.TScrollbar", background=FIELD, troughcolor=PANEL,
                     bordercolor=PANEL, lightcolor=FIELD, darkcolor=FIELD, borderwidth=0,
                     arrowcolor=MUTED, gripcount=0)
        st.map("Vertical.TScrollbar", background=[("active", HOVER)])

    def _build(self):
        pad = int(14 * self.scale)
        root = ttk.Frame(self, padding=pad)
        root.pack(fill="both", expand=True)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(3, weight=1)

        # The picture
        top = ttk.Frame(root, style="Panel.TFrame", padding=int(10 * self.scale))
        top.grid(row=0, column=0, sticky="ew")
        top.columnconfigure(0, weight=1)
        ttk.Label(top, text="Picture or video", style="Panel.TLabel",
                  font=("Segoe UI", 10, "bold")).grid(row=0, column=0, sticky="w")
        self.picture_label = ttk.Label(top, text="", style="Path.TLabel", anchor="w")
        self.picture_label.grid(row=1, column=0, sticky="ew", pady=(6, 4))
        self.picture_about = ttk.Label(top, text="", style="PanelMuted.TLabel",
                                       wraplength=int(560 * self.scale), justify="left")
        self.picture_about.grid(row=2, column=0, sticky="w")
        buttons = ttk.Frame(top, style="Panel.TFrame")
        buttons.grid(row=3, column=0, sticky="w", pady=(8, 0))
        tip(ttk.Button(buttons, text="Choose…", command=self.choose_picture),
            "A picture to show for the whole sound, or a video to put the sound on. "
            "You can also drop one here.").pack(side="left")
        tip(ttk.Button(buttons, text="Voicemail picture", command=self.use_voicemail),
            "Use the built-in voicemail picture (1920×1080).").pack(side="left", padx=(6, 0))
        self.thumb_box = (int(240 * self.scale), int(135 * self.scale))
        holder = tk.Frame(top, bg=FIELD, width=self.thumb_box[0], height=self.thumb_box[1])
        holder.grid(row=0, column=1, rowspan=4, sticky="ne", padx=(pad, 0))
        holder.grid_propagate(False)
        holder.pack_propagate(False)
        self.preview = tk.Label(holder, bg=FIELD, fg=MUTED, bd=0, font=("Segoe UI", 9),
                                text="Drop a picture\nor video here")
        self.preview.pack(fill="both", expand=True)
        self.picture_area = (top, holder, self.preview, self.picture_label)

        # The sound files
        head = ttk.Frame(root)
        head.grid(row=2, column=0, sticky="ew", pady=(pad, 6))
        ttk.Label(head, text="Sound files", style="Section.TLabel").pack(side="left")
        ttk.Label(head, text="  one video each, as long as its sound. Drop files or folders "
                  "on the list.", style="Muted.TLabel").pack(side="left")
        for text, command in (("Clear", self.clear), ("Remove", self.remove_selected),
                              ("Add folder…", self.add_folder), ("Add files…", self.add_files)):
            ttk.Button(head, text=text, command=command).pack(side="right", padx=(6, 0))

        frame = ttk.Frame(root, style="Panel.TFrame")
        frame.grid(row=3, column=0, sticky="nsew")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(frame, columns=[c[0] for c in COLUMNS], show="headings",
                                 selectmode="extended")
        for cid, heading, width, anchor, stretch in COLUMNS:
            self.tree.heading(cid, text=heading, anchor=anchor)
            self.tree.column(cid, width=int(width * self.scale), anchor=anchor,
                             stretch=stretch)
        self.tree.tag_configure("done", foreground=GOOD)
        self.tree.tag_configure("error", foreground=BAD)
        self.tree.tag_configure("working", foreground=WARN)
        bar = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=bar.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        bar.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<Double-1>", self._open_row)
        self.tree.bind("<<TreeviewSelect>>", self._selected)

        # Options
        opts = ttk.Frame(root)
        opts.grid(row=4, column=0, sticky="ew", pady=(pad, 0))
        s = self.settings
        self.format_var = tk.StringVar(value=FORMATS.get(s.get("container"), "MP4"))
        self.sound_var = tk.StringVar(value=SOUNDS.get(s.get("sound"), SOUNDS["lossless"]))
        self.quality_var = tk.StringVar(value=PICTURES.get(s.get("quality"), PICTURES["high"]))
        self.size_var = tk.StringVar(value=SIZES.get(s.get("size"), SIZES["original"]))
        self.combos = {}
        for i, (label, var, choices, width, text) in enumerate((
                ("Format", self.format_var, FORMATS, 6,
                 "MP4 plays everywhere. MKV can hold any sound or video exactly as it is. "
                 "A video MP4 can't hold is saved as MKV."),
                ("Sound it can't copy", self.sound_var, SOUNDS, 20,
                 "Sound is copied exactly whenever the format can hold it. When it can't "
                 "(AMR voicemails, WAV in MP4…) it's re-encoded: losslessly, as ALAC in "
                 "MP4 or FLAC in MKV, or as AAC, which is smaller and plays on anything."),
                ("Picture", self.quality_var, PICTURES, 16,
                 "For a still picture. Very high quality looks the same as the original "
                 "and plays everywhere. Lossless keeps every pixel, but some phones and "
                 "TVs can't play it. A video's picture is always copied exactly."),
                ("Size", self.size_var, SIZES, 14,
                 "For a still picture. Keep its own size, or shrink a bigger one to fit. "
                 "Pictures are never enlarged."))):
            ttk.Label(opts, text=label, style="Muted.TLabel").grid(
                row=0, column=2 * i, sticky="w", padx=(0 if i == 0 else pad, 6))
            combo = tip(ttk.Combobox(opts, textvariable=var, values=list(choices.values()),
                                     state="readonly", width=width), text)
            combo.grid(row=0, column=2 * i + 1, sticky="w")
            combo.bind("<<ComboboxSelected>>", lambda e: (self.focus_set(), self._sync()))
            self.combos[label] = combo

        dest = ttk.Frame(root)
        dest.grid(row=5, column=0, sticky="ew", pady=(10, 0))
        dest.columnconfigure(3, weight=1)
        ttk.Label(dest, text="Save to", style="Muted.TLabel").grid(row=0, column=0,
                                                                   padx=(0, 6))
        self.here_var = tk.BooleanVar(value=s.get("save_here", True))
        self.folder_var = tk.StringVar(value=s.get("folder", ""))
        ttk.Radiobutton(dest, text="Next to each sound file", variable=self.here_var,
                        value=True, command=self._sync).grid(row=0, column=1)
        ttk.Radiobutton(dest, text="This folder:", variable=self.here_var, value=False,
                        command=self._sync).grid(row=0, column=2, padx=(pad, 4))
        self.folder_label = ttk.Label(dest, textvariable=self.folder_var, style="Path.TLabel",
                                      anchor="w")
        self.folder_label.grid(row=0, column=3, sticky="ew")
        ttk.Button(dest, text="Choose…", command=self.choose_folder).grid(row=0, column=4,
                                                                         padx=(6, 0))

        # Doing it
        bottom = ttk.Frame(root)
        bottom.grid(row=6, column=0, sticky="ew", pady=(pad, 0))
        bottom.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(bottom, mode="determinate", maximum=1.0)
        self.progress.grid(row=0, column=0, sticky="ew")
        self.status = ttk.Label(bottom, text="", style="Muted.TLabel")
        self.status.grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.open_button = ttk.Button(bottom, text="Show file", command=self.show_output)
        self.open_button.grid(row=0, column=1, rowspan=2, padx=(pad, 6))
        self.go = ttk.Button(bottom, text="Make videos", style="Accent.TButton",
                             command=self.start_or_stop)
        self.go.grid(row=0, column=2, rowspan=2)
        ttk.Label(bottom, text=f"v{__version__}", style="Muted.TLabel").grid(
            row=0, column=3, rowspan=2, padx=(pad, 0))

        if DND_FILES:
            for widget in (self, self.tree, *self.picture_area):
                widget.drop_target_register(DND_FILES)
                widget.dnd_bind("<<Drop>>", self._dropped)

    # --- The picture ---

    def _restore_picture(self):
        token = self.settings.get("picture", "")
        if token == BUILT_IN:
            self.use_voicemail()
        elif token and Path(token).is_file():
            self.set_picture(Path(token))
        else:
            self._show_picture(None, "", "Choose a picture or a video, or use the "
                               "voicemail picture.")

    def choose_picture(self):
        start = self.picture.parent if self.picture and self.picture_token != BUILT_IN \
            else self.settings.get("last_dir", "")
        name = filedialog.askopenfilename(parent=self, title="Picture or video",
                                          initialdir=start or None, filetypes=PICTURE_TYPES)
        if name:
            self.set_picture(Path(name))

    def use_voicemail(self):
        self.set_picture(VOICEMAIL, BUILT_IN)

    def set_picture(self, path: Path, token: str | None = None):
        try:
            image, about = preview_of(path, self.thumb_box)
        except Exception as e:
            messagebox.showerror("Dubber", f"Can't use {path.name}:\n{e}", parent=self)
            return
        self.picture, self.picture_token = path, token or str(path)
        shown = "Voicemail (built in)" if token == BUILT_IN else str(path)
        self._show_picture(image, shown, about)
        self._sync()

    def _show_picture(self, image, shown: str, about: str):
        self.picture_label.configure(text=shown or "Nothing chosen")
        self.picture_about.configure(text=about)
        if image is None:
            self.thumb = None
            self.preview.configure(image="", text="Drop a picture\nor video here")
        else:
            self.thumb = ImageTk.PhotoImage(image)
            self.preview.configure(image=self.thumb, text="")

    # --- The sound files ---

    def add_files(self):
        names = filedialog.askopenfilenames(parent=self, title="Sound files",
                                            initialdir=self.settings.get("last_dir") or None,
                                            filetypes=SOUND_TYPES)
        if names:
            self.add_sounds([Path(n) for n in names])

    def add_folder(self):
        name = filedialog.askdirectory(parent=self, title="Folder of sound files",
                                       initialdir=self.settings.get("last_dir") or None)
        if name:
            self.add_sounds([Path(name)])

    def add_sounds(self, paths: list[Path]):
        files: list[Path] = []
        for path in paths:
            if path.is_dir():
                files += sorted((p for p in path.rglob("*")
                                 if p.is_file() and p.suffix.lower() in engine.SOUND_EXTS),
                                key=lambda p: str(p).lower())
            elif path.is_file():
                files.append(path)
        have = {row.path for row in self.rows.values()}
        added = 0
        for path in files:
            if path in have:
                continue
            have.add(path)
            iid = self.tree.insert("", "end")
            self.rows[iid] = Row(path)
            self._show_row(iid)
            self.probe_jobs.put((iid, path))
            added += 1
        if files:
            self.settings["last_dir"] = str(files[0].parent)
        if paths and not added and not files:
            self.status.configure(text="No sound files there.")
        self._sync()

    def remove_selected(self):
        if self.busy:
            return
        for iid in self.tree.selection():
            self.tree.delete(iid)
            self.rows.pop(iid, None)
        self._sync()

    def clear(self):
        if self.busy:
            return
        self.tree.delete(*self.tree.get_children())
        self.rows.clear()
        self.progress.configure(value=0)
        self.status.configure(text="")
        self._sync()

    def _show_row(self, iid: str):
        row = self.rows[iid]
        tag = ("error",) if row.error or row.failed else ("done",) if row.output else \
            ("working",) if row.status.startswith("Making") else ()
        self.tree.item(iid, values=(row.path.name, clock(row.duration), row.codec, row.status),
                       tags=tag)

    def _prober(self):
        """Reads each sound file's length, off the window's thread."""
        while True:
            iid, path = self.probe_jobs.get()
            try:
                self.events.put(("probed", iid, engine.probe_sound(path)))
            except Exception as e:
                self.events.put(("unreadable", iid, str(e) or type(e).__name__))

    # --- Where they go ---

    def choose_folder(self):
        name = filedialog.askdirectory(parent=self, title="Save the videos in",
                                       initialdir=self.folder_var.get() or None)
        if name:
            self.folder_var.set(str(Path(name)))
            self.here_var.set(False)
            self._sync()

    def _destination(self, sound: Path) -> Path:
        folder = sound.parent if self.here_var.get() or not self.folder_var.get() \
            else Path(self.folder_var.get())
        return folder / sound.stem

    # --- Dropping files ---

    def _dropped(self, event):
        paths = [Path(p) for p in self.tk.splitlist(event.data)]
        on_picture = any(str(event.widget) == str(w) or str(event.widget).startswith(str(w) + ".")
                         for w in self.picture_area)
        if on_picture:
            if paths and paths[0].is_file():
                self.set_picture(paths[0])
            return event.action
        pictures = [p for p in paths if p.is_file() and engine.is_image(p)]
        if pictures:
            self.set_picture(pictures[-1])
        self.add_sounds([p for p in paths if p not in pictures])
        return event.action

    # --- Making ---

    def _make_options(self) -> engine.Options:
        return engine.Options(container=self._key(FORMATS, self.format_var),
                              sound=self._key(SOUNDS, self.sound_var),
                              picture=self._key(PICTURES, self.quality_var),
                              size=self._key(SIZES, self.size_var))

    def start_or_stop(self):
        if self.busy:
            self.cancel.set()
            self.go.configure(state="disabled")
            self.status.configure(text="Stopping…")
            return
        if not self.picture:
            messagebox.showinfo("Dubber", "Choose a picture or a video first.", parent=self)
            return
        if not self.here_var.get() and not Path(self.folder_var.get() or "?").is_dir():
            messagebox.showinfo("Dubber", "Choose the folder to save in.", parent=self)
            return
        ready = [iid for iid, r in self.rows.items() if r.duration is not None and not r.error]
        todo = [iid for iid in ready if not self.rows[iid].output] or ready
        if not todo:
            messagebox.showinfo("Dubber", "Add some sound files first.", parent=self)
            return
        jobs = [(iid, self.rows[iid].path, self._destination(self.rows[iid].path))
                for iid in todo]
        for iid in todo:
            self.rows[iid].output = None
            self.rows[iid].failed = False
            self.rows[iid].status = "Waiting"
            self._show_row(iid)
        self.cancel.clear()
        self.busy = True
        self._save_settings()
        self._sync()
        threading.Thread(target=self._work, args=(jobs, self.picture, self._make_options()),
                         daemon=True).start()

    def _work(self, jobs, picture: Path, options: engine.Options):
        made = failed = 0
        for n, (iid, sound, out) in enumerate(jobs):
            if self.cancel.is_set():
                break
            self.events.put(("start", iid, (n, len(jobs))))
            try:
                result = engine.make(sound, picture, out, options,
                                     progress=lambda f, n=n: self.events.put(
                                         ("progress", iid, (n + f) / len(jobs))),
                                     cancel=self.cancel)
                made += 1
                self.events.put(("made", iid, result))
            except engine.Cancelled:
                self.events.put(("stopped", iid, None))
                break
            except Exception as e:
                failed += 1
                self.events.put(("failed", iid, str(e) or type(e).__name__))
        self.events.put(("finished", None, (made, failed, self.cancel.is_set())))

    def _pump(self):
        try:
            while True:
                kind, iid, data = self.events.get_nowait()
                self._handle(kind, iid, data)
        except queue.Empty:
            pass
        self.after(50, self._pump)

    def _handle(self, kind, iid, data):
        row = self.rows.get(iid) if iid else None
        if kind == "probed" and row:
            row.duration, row.codec, row.status = data.duration, data.codec, "Ready"
        elif kind == "unreadable" and row:
            row.status, row.error = f"Can't read: {data}", True
        elif kind == "start" and row:
            n, total = data
            row.status = "Making…"
            self.status.configure(text=f"Making {n + 1} of {total}: {row.path.name}")
            self.tree.see(iid)
        elif kind == "progress":
            self.progress.configure(value=data)
            return
        elif kind == "made" and row:
            row.output, self.last_output = data.path, data.path
            renamed = data.path.stem != row.path.stem  # " (2)": one was already there
            row.status = " · ".join(
                ["Done" + (f", as {data.path.name}" if renamed else ""), data.sound,
                 data.picture] + ([data.note] if data.note else []))
        elif kind == "failed" and row:
            row.status, row.failed = f"Failed: {data}", True
        elif kind == "stopped" and row:
            row.status = "Stopped"
        elif kind == "finished":
            made, failed, stopped = data
            self.busy = False
            for r in self.rows.values():
                if r.status == "Waiting":
                    r.status = "Ready"
            for i in self.rows:
                self._show_row(i)
            words = [f"Made {made} video{'s' * (made != 1)}"]
            if failed:
                words.append(f"{failed} failed")
            if stopped:
                words.append("stopped")
            self.status.configure(text=", ".join(words) + ".")
            if not stopped:
                self.progress.configure(value=1.0 if made else 0)
            self._sync()
            return
        if row:
            self._show_row(iid)
        self._sync()

    def _selected(self, _=None):
        """The whole status of the row picked, which may not fit its column."""
        rows = [self.rows[i] for i in self.tree.selection() if i in self.rows]
        if len(rows) == 1 and not self.busy:
            self.status.configure(text=f"{rows[0].path.name}: {rows[0].status}")

    def _open_row(self, event):
        iid = self.tree.identify_row(event.y)
        row = self.rows.get(iid)
        if row and row.output and row.output.exists():
            os.startfile(row.output)

    def show_output(self):
        chosen = [self.rows[i].output for i in self.tree.selection()
                  if i in self.rows and self.rows[i].output]
        target = chosen[0] if chosen else self.last_output
        if target and target.exists():
            subprocess.Popen(["explorer", "/select,", str(target)])

    def _sync(self):
        """Buttons and options enabled to match what can be done now."""
        still = self.picture is not None and engine.is_image(self.picture)
        for label in ("Picture", "Size"):
            self.combos[label].configure(state="readonly" if still and not self.busy
                                         else "disabled")
        for label in ("Format", "Sound it can't copy"):
            self.combos[label].configure(state="disabled" if self.busy else "readonly")
        self.folder_label.configure(foreground=MUTED if self.here_var.get() else FG)
        ready = any(r.duration is not None and not r.error for r in self.rows.values())
        if self.busy:
            self.go.configure(text="Stop", state="disabled" if self.cancel.is_set() else "normal")
        else:
            self.go.configure(text="Make videos",
                              state="normal" if ready and self.picture else "disabled")
        self.open_button.configure(state="normal" if self.last_output else "disabled")


def main() -> int:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # crisp text on scaled displays
    except Exception:
        pass
    app = App()
    # Files dropped on Dubber.exe, or opened with it: pictures set the picture,
    # everything else is added as sound
    paths = [Path(arg).resolve() for arg in sys.argv[1:] if Path(arg).exists()]
    pictures = [p for p in paths if p.is_file() and engine.is_image(p)]
    if pictures:
        app.after(100, lambda: app.set_picture(pictures[-1]))
    if sounds := [p for p in paths if p not in pictures]:
        app.after(150, lambda: app.add_sounds(sounds))
    app.mainloop()
    return 0
