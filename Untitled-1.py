"""
OfflineTube – lokale Videothek mit integriertem Downloader (Schulprojekt Informatik)

Voraussetzungen (Windows):
    py -m pip install -U "yt-dlp[default]"      # Downloader-Bibliothek + JS-Komponente (yt-dlp-ejs)
    winget install --id DenoLand.Deno           # JavaScript-Runtime, von yt-dlp für YouTube benötigt
    winget install --id Gyan.FFmpeg             # nötig für >720p (Video+Audio zusammenführen) und MP3
    optional: VLC Media Player (https://www.videolan.org/vlc/) zum Fortsetzen an gespeicherter Position

Start:
    py offline_tube.py

Architektur (Kurzfassung):
    GUI-Thread (tkinter)  --DownloadJob-->  DownloadManager (Job-Queue + 1..4 Worker-Threads)
    Worker-Threads        --Events------->  queue.Queue  --(alle 100 ms gepollt)-->  GUI-Thread
    Nur der GUI-Thread fasst Widgets und die SQLite-Verbindung an (tkinter und sqlite3 sind nicht
    thread-sicher). Fertige Dateien werden automatisch in die Bibliothek übernommen.
"""

import os
import re
import sys
import time
import queue
import shutil
import sqlite3
import threading
import subprocess
import tkinter as tk
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import ttk, filedialog, messagebox
from tkinter.scrolledtext import ScrolledText

try:
    import yt_dlp
    from yt_dlp.utils import DownloadCancelled, DownloadError
    YTDLP_VERSION = yt_dlp.version.__version__
except ImportError:  # GUI bleibt nutzbar, Download-Tab zeigt einen Hinweis
    yt_dlp = None
    YTDLP_VERSION = None

    class DownloadCancelled(Exception):
        pass

    class DownloadError(Exception):
        pass


APP_DIR = Path.home() / "OfflineTube"
DB_PATH = APP_DIR / "offline_tube.db"
DEFAULT_DOWNLOAD_DIR = Path.home() / "Videos" / "OfflineTube"

VIDEO_EXT = {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".webm", ".m4v"}
AUDIO_EXT = {".mp3", ".m4a", ".opus", ".ogg", ".aac", ".flac", ".wav"}
SUPPORTED = VIDEO_EXT                      # was "Ordner scannen" / Import aufnimmt
DOWNLOAD_IMPORT_EXT = VIDEO_EXT | AUDIO_EXT  # was nach dem Download übernommen wird

# Bezeichnung -> (Formatauswahl mit FFmpeg, Formatauswahl ohne FFmpeg, Audio-Codec oder None)
# "bv*+ba" = bester Videostream + bester Audiostream (getrennt geladen, dann gemuxt -> braucht FFmpeg).
# "b"      = bestes Format, das Video+Audio bereits in einer Datei enthält (ohne FFmpeg, meist <= 720p).
FORMAT_PRESETS = {
    "Video – beste Qualität": ("bv*+ba/b", "b", None),
    "Video – max. 1080p": ("bv*[height<=1080]+ba/b[height<=1080]/b", "b[height<=1080]/b", None),
    "Video – max. 720p": ("bv*[height<=720]+ba/b[height<=720]/b", "b[height<=720]/b", None),
    "Video – max. 480p": ("bv*[height<=480]+ba/b[height<=480]/b", "b[height<=480]/b", None),
    "Audio – MP3 192 kbit/s": ("ba/b", "ba/b", "mp3"),
    "Audio – Originalformat": ("ba[ext=m4a]/ba/b", "ba[ext=m4a]/ba/b", None),
}
DEFAULT_PRESET = "Video – max. 1080p"

# Playlist-Videos landen in einem Unterordner mit fortlaufender Nummer, Einzelvideos direkt im Zielordner.
#   Playlist:   <Zielordner>/<Playlistname>/03 - <Titel> [<ID>].mp4
#   Einzeln:    <Zielordner>/<Titel> [<ID>].mp4
OUTPUT_TEMPLATE = ("%(playlist_title|.)s/%(playlist_index|)s%(playlist_index& - |)s"
                   "%(title).150B [%(id)s].%(ext)s")

FINAL_STATES = {"Fertig", "Fehler", "Abgebrochen", "Übersprungen"}

APP_DIR.mkdir(parents=True, exist_ok=True)


# ----------------------------------------------------------------------------------------------
# Hilfsfunktionen
# ----------------------------------------------------------------------------------------------
def fmt_bytes(num):
    if not num:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024:
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} TB"


def fmt_eta(seconds):
    if seconds is None:
        return ""
    seconds = int(seconds)
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def text_bar(percent, width=10):
    if percent is None:
        return "…"
    percent = max(0.0, min(100.0, percent))
    filled = int(round(percent / 100 * width))
    return "█" * filled + "░" * (width - filled) + f" {percent:5.1f} %"


def open_in_file_manager(path):
    path = str(path)
    if sys.platform.startswith("win"):
        os.startfile(path)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def clean_title(stem):
    """'Titel [dQw4w9WgXcQ]' -> 'Titel' (die ID steht nur zur Eindeutigkeit im Dateinamen)."""
    return re.sub(r"\s\[[^\[\]]+\]$", "", stem)


def archive_path(preset):
    """Ein Archiv pro Format: Wer ein Video als MP4 hat, kann es trotzdem noch als MP3 laden."""
    slug = re.sub(r"[^a-z0-9]+", "_", preset.lower()).strip("_")
    return APP_DIR / f"archive_{slug}.txt"


def detect_js_runtime():
    """yt-dlp braucht für YouTube eine JS-Runtime. Deno ist Standard, Node/QuickJS gehen auch."""
    for name, exe in (("deno", "deno"), ("node", "node"), ("quickjs", "qjs")):
        path = shutil.which(exe)
        if path:
            return name, path
    return None, None


# ----------------------------------------------------------------------------------------------
# Download-Logik (läuft komplett in Worker-Threads, kommuniziert nur über die Event-Queue)
# ----------------------------------------------------------------------------------------------
@dataclass
class DownloadJob:
    job_id: int
    url: str
    preset: str
    target_dir: str
    playlist: bool
    use_archive: bool
    add_to_library: bool
    category: str
    cancel: threading.Event = field(default_factory=threading.Event)
    status: str = "Wartet"
    percent: float = 0.0
    files: list = field(default_factory=list)       # nur vom Worker-Thread beschrieben
    skipped_by_archive: bool = False
    last_error: str = ""


class _YDLLogger:
    """Leitet die Meldungen von yt-dlp gefiltert in das GUI-Protokoll um."""

    KEEP = ("[Merger]", "[ExtractAudio]", "has already been downloaded", "Downloading playlist",
            "Finished downloading playlist")

    def __init__(self, job, emit):
        self.job = job
        self.emit = emit

    def debug(self, msg):
        # yt-dlp schickt im quiet-Modus auch normale Infos über debug()
        if msg.startswith("[debug] "):
            return
        self.info(msg)

    def info(self, msg):
        if "has already been recorded in the archive" in msg:
            self.job.skipped_by_archive = True
            self.emit("log", self.job, text=f"Übersprungen (schon im Archiv): {msg}")
        elif any(k in msg for k in self.KEEP):
            self.emit("log", self.job, text=msg)

    def warning(self, msg):
        self.emit("log", self.job, text=f"Warnung: {msg}")

    def error(self, msg):
        msg = re.sub(r"^ERROR:\s*", "", msg)
        self.job.last_error = msg
        self.emit("log", self.job, text=f"Fehler: {msg}")


class DownloadManager:
    """Job-Warteschlange mit dynamischer Anzahl Worker-Threads.

    Worker starten bei Bedarf und beenden sich, wenn die Warteschlange leer ist. Die Anzahl
    paralleler Downloads lässt sich zur Laufzeit ändern. Pro Download lädt yt-dlp zusätzlich
    bis zu 4 Fragmente parallel (DASH/HLS), das bringt bei YouTube den größten Geschwindigkeitsgewinn.
    """

    def __init__(self, events, ffmpeg=None, js_runtime=(None, None), max_workers=2):
        self.events = events
        self.ffmpeg = ffmpeg
        self.js_runtime = js_runtime
        self.max_workers = max_workers
        self._jobs = queue.Queue()
        self._workers = []
        self._lock = threading.Lock()

    # --- Steuerung (aus dem GUI-Thread) ---
    def submit(self, job):
        self._jobs.put(job)
        self._ensure_workers()

    def set_max_workers(self, n):
        self.max_workers = max(1, int(n))
        self._ensure_workers()

    def _ensure_workers(self):
        with self._lock:
            self._workers = [w for w in self._workers if w.is_alive()]
            while len(self._workers) < self.max_workers and not self._jobs.empty():
                worker = threading.Thread(target=self._worker_loop, daemon=True)
                self._workers.append(worker)
                worker.start()

    # --- Worker ---
    def _worker_loop(self):
        me = threading.current_thread()
        while True:
            try:
                job = self._jobs.get(timeout=1.5)
            except queue.Empty:
                with self._lock:
                    # Unter Lock prüfen, sonst könnte ein gerade eingereihter Job liegen bleiben
                    if self._jobs.empty():
                        self._workers.remove(me)
                        return
                continue
            try:
                self._run(job)
            finally:
                self._jobs.task_done()
            with self._lock:
                if len(self._workers) > self.max_workers:   # Parallelität wurde reduziert
                    self._workers.remove(me)
                    return

    def _emit(self, kind, job, **data):
        self.events.put((kind, job.job_id, data))

    def _build_options(self, job):
        fmt_ffmpeg, fmt_plain, audio_codec = FORMAT_PRESETS[job.preset]
        last_emit = [0.0]

        def progress_hook(d):
            if job.cancel.is_set():
                raise DownloadCancelled()
            status = d.get("status")
            info = d.get("info_dict") or {}
            if status == "downloading":
                now = time.monotonic()
                if now - last_emit[0] < 0.25:          # GUI nicht mit Events fluten
                    return
                last_emit[0] = now
                total = d.get("total_bytes") or d.get("total_bytes_estimate")
                done = d.get("downloaded_bytes") or 0
                if total:
                    percent = done / total * 100
                elif d.get("fragment_count"):
                    percent = (d.get("fragment_index") or 0) / d["fragment_count"] * 100
                else:
                    percent = None
                part = "Audio" if info.get("vcodec") == "none" else "Video"
                if info.get("acodec") not in (None, "none") and info.get("vcodec") not in (None, "none"):
                    part = "Video+Audio"
                index = info.get("playlist_index")
                count = info.get("n_entries") or info.get("playlist_count")
                prefix = f"{index}/{count} · " if index and count else ""
                self._emit("progress", job, percent=percent, total=total, speed=d.get("speed"),
                           eta=d.get("eta"), title=info.get("title"), status=f"{prefix}Lädt {part}")
            elif status == "finished":
                self._emit("progress", job, percent=100.0, total=d.get("total_bytes"), speed=None,
                           eta=None, title=info.get("title"), status="Verarbeitet …")

        def postprocessor_hook(d):
            if job.cancel.is_set():
                raise DownloadCancelled()
            if d.get("status") == "started":
                names = {"Merger": "Führt Video+Audio zusammen", "ExtractAudio": "Konvertiert Audio",
                         "MoveFiles": "Verschiebt Datei"}
                label = names.get(d.get("postprocessor"))
                if label:
                    self._emit("status", job, status=label)

        def match_filter(info, *, incomplete=False):
            # Wird vor jedem (Playlist-)Eintrag aufgerufen: Abbruch greift auch zwischen Videos
            if job.cancel.is_set():
                raise DownloadCancelled()
            return None

        # Audio in eigenen Unterordner: Sonst könnte die Audio-Konvertierung eine bereits geladene
        # Videodatei gleichen Namens für ihre Zwischendatei halten und danach löschen.
        home = Path(job.target_dir) / "Audio" if job.preset.startswith("Audio") else Path(job.target_dir)
        opts = {
            "format": fmt_ffmpeg if self.ffmpeg else fmt_plain,
            "outtmpl": {"default": OUTPUT_TEMPLATE},
            "paths": {"home": str(home)},
            "noplaylist": not job.playlist,
            # In Playlists ein defektes Video überspringen statt alles abzubrechen
            "ignoreerrors": "only_download" if job.playlist else False,
            "progress_hooks": [progress_hook],
            "postprocessor_hooks": [postprocessor_hook],
            "post_hooks": [job.files.append],   # finaler Dateipfad nach allen Nachbearbeitungen
            "match_filter": match_filter,
            "logger": _YDLLogger(job, self._emit),
            "quiet": True,
            "noprogress": True,
            "no_color": True,
            "concurrent_fragment_downloads": 4,
            "retries": 10,
            "fragment_retries": 10,
            "file_access_retries": 3,
            "socket_timeout": 20,
            "continuedl": True,                  # .part-Dateien werden fortgesetzt
            "overwrites": False,
            "windowsfilenames": True,
        }
        if job.use_archive:
            opts["download_archive"] = str(archive_path(job.preset))
        if self.ffmpeg:
            opts["ffmpeg_location"] = self.ffmpeg
            if audio_codec:
                opts["postprocessors"] = [{"key": "FFmpegExtractAudio",
                                           "preferredcodec": audio_codec,
                                           "preferredquality": "192"}]
            elif job.preset.startswith("Video"):
                opts["merge_output_format"] = "mp4"
        runtime, path = self.js_runtime
        if runtime:
            opts["js_runtimes"] = {runtime: {"path": path}}
        return opts

    def _run(self, job):
        if job.cancel.is_set():
            self._emit("finished", job, status="Abgebrochen", files=[])
            return
        self._emit("status", job, status="Analysiert Link …")
        try:
            Path(job.target_dir).mkdir(parents=True, exist_ok=True)
            with yt_dlp.YoutubeDL(self._build_options(job)) as ydl:
                ydl.download([job.url])
        except DownloadCancelled:
            self._emit("finished", job, status="Abgebrochen", files=list(job.files))
            return
        except DownloadError as exc:
            if job.cancel.is_set():
                self._emit("finished", job, status="Abgebrochen", files=list(job.files))
            else:
                # Meldungen von yt-dlp stehen schon über den Logger im Protokoll
                error = "" if job.last_error else str(exc)
                self._emit("finished", job, status="Fehler", error=error, files=list(job.files))
            return
        except Exception as exc:     # z. B. Schreibrechte, volle Platte
            self._emit("finished", job, status="Fehler", error=f"{type(exc).__name__}: {exc}",
                       files=list(job.files))
            return

        if job.cancel.is_set():
            status = "Abgebrochen"
        elif job.files:
            status = "Fertig"
        elif job.skipped_by_archive:
            status = "Übersprungen"
        else:
            status = "Fehler"
        no_file = status == "Fehler" and not job.last_error
        self._emit("finished", job, status=status, files=list(job.files),
                   error="Keine Datei erzeugt" if no_file else "")


# ----------------------------------------------------------------------------------------------
# GUI
# ----------------------------------------------------------------------------------------------
class OfflineTube:
    def __init__(self, root):
        self.root = root
        self.root.title("OfflineTube – Deine Videothek")
        self.root.geometry("1220x780")
        self.root.minsize(940, 600)
        self.conn = sqlite3.connect(DB_PATH)
        self.conn.row_factory = sqlite3.Row
        self.create_database()
        self.current_video_id = None
        self.current_video_path = None

        # Download-Zustand
        self.events = queue.Queue()
        self.ffmpeg = shutil.which("ffmpeg")
        self.js_runtime = detect_js_runtime()
        self.jobs = {}
        self.next_job_id = 1
        self.manager = DownloadManager(self.events, self.ffmpeg, self.js_runtime,
                                       max_workers=int(self.get_setting("workers", "2")))

        self.setup_style()
        self.build_ui()
        self.refresh_videos()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.after(100, self.poll_events)

    # ------------------------------------------------------------------ Datenbank
    def create_database(self):
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS videos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                path TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'Ohne Kategorie',
                favorite INTEGER NOT NULL DEFAULT 0,
                last_position REAL NOT NULL DEFAULT 0,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        self.conn.commit()

    def get_setting(self, key, default):
        row = self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key, value):
        self.conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value))
        )

    # ------------------------------------------------------------------ Layout
    def setup_style(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Treeview", rowheight=30, font=("Segoe UI", 10))
        style.configure("Treeview.Heading", font=("Segoe UI", 10, "bold"))
        style.configure("TButton", padding=7)
        style.configure("Accent.TButton", padding=7, font=("Segoe UI", 10, "bold"),
                        foreground="white", background="#d93025")
        style.map("Accent.TButton", background=[("active", "#b3261e"), ("disabled", "#e8a39d")])
        style.configure("Title.TLabel", font=("Segoe UI", 19, "bold"))
        style.configure("Section.TLabel", font=("Segoe UI", 11, "bold"))
        style.configure("TNotebook.Tab", padding=(16, 7), font=("Segoe UI", 10))
        style.configure("Green.Horizontal.TProgressbar", background="#2e7d32")

    def build_ui(self):
        header = ttk.Frame(self.root, padding=(18, 14))
        header.pack(fill="x")
        ttk.Label(header, text="OfflineTube", style="Title.TLabel").pack(side="left")
        ttk.Label(header, text="Deine lokale Videothek", foreground="#777").pack(
            side="left", padx=14, pady=(8, 0)
        )
        ttk.Button(header, text="＋ Videos importieren", command=self.import_files).pack(
            side="right", padx=(8, 0)
        )
        ttk.Button(header, text="Ordner scannen", command=self.scan_folder).pack(side="right")

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=18, pady=(0, 8))
        library_tab = ttk.Frame(self.notebook, padding=(0, 10, 0, 0))
        download_tab = ttk.Frame(self.notebook, padding=(0, 10, 0, 0))
        self.notebook.add(library_tab, text="📚  Bibliothek")
        self.notebook.add(download_tab, text="⬇  Download")

        self.build_library_tab(library_tab)
        self.build_download_tab(download_tab)

        footer = ttk.Frame(self.root, padding=(18, 0, 18, 12))
        footer.pack(fill="x")
        self.status_var = tk.StringVar(value="Bereit.")
        ttk.Label(footer, textvariable=self.status_var, foreground="#666").pack(side="left")
        ttk.Label(footer, text=f"Datenbank: {DB_PATH}", foreground="#888").pack(side="right")

    def build_library_tab(self, parent):
        controls = ttk.Frame(parent, padding=(0, 0, 0, 10))
        controls.pack(fill="x")

        ttk.Label(controls, text="Suche:").pack(side="left")
        self.search_var = tk.StringVar()
        ttk.Entry(controls, textvariable=self.search_var, width=30).pack(side="left", padx=(7, 18))
        self.search_var.trace_add("write", lambda *_: self.refresh_videos())

        ttk.Label(controls, text="Kategorie:").pack(side="left")
        self.category_var = tk.StringVar(value="Alle")
        self.category_box = ttk.Combobox(
            controls, textvariable=self.category_var, state="readonly", width=22
        )
        self.category_box.pack(side="left", padx=7)
        self.category_box.bind("<<ComboboxSelected>>", lambda _: self.refresh_videos())

        self.favorites_only = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            controls, text="Nur Favoriten", variable=self.favorites_only,
            command=self.refresh_videos
        ).pack(side="left", padx=12)

        main = ttk.Panedwindow(parent, orient="horizontal")
        main.pack(fill="both", expand=True)

        left = ttk.Frame(main, padding=4)
        right = ttk.Frame(main, padding=16)
        main.add(left, weight=3)
        main.add(right, weight=2)

        columns = ("title", "category", "favorite")
        self.tree = ttk.Treeview(left, columns=columns, show="headings", selectmode="browse")
        self.tree.heading("title", text="Video")
        self.tree.heading("category", text="Kategorie")
        self.tree.heading("favorite", text="★")
        self.tree.column("title", width=310)
        self.tree.column("category", width=150)
        self.tree.column("favorite", width=45, anchor="center")
        scrollbar = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self.on_select)
        self.tree.bind("<Double-1>", lambda _: self.play_selected())

        ttk.Label(right, text="Videodetails", style="Title.TLabel").pack(anchor="w")
        self.detail_title = ttk.Label(right, text="Wähle ein Video aus.", wraplength=330)
        self.detail_title.pack(anchor="w", pady=(16, 8))
        self.detail_path = ttk.Label(right, text="", wraplength=330, foreground="#777")
        self.detail_path.pack(anchor="w", pady=4)

        ttk.Label(right, text="Kategorie").pack(anchor="w", pady=(18, 4))
        self.edit_category = tk.StringVar()
        self.category_entry = ttk.Entry(right, textvariable=self.edit_category)
        self.category_entry.pack(fill="x")

        ttk.Label(right, text="Gespeicherte Position").pack(anchor="w", pady=(14, 4))
        self.position_label = ttk.Label(right, text="Noch keine Position gespeichert")
        self.position_label.pack(anchor="w")
        self.position_entry_var = tk.StringVar()
        position_row = ttk.Frame(right)
        position_row.pack(fill="x", pady=(5, 0))
        ttk.Entry(position_row, textvariable=self.position_entry_var, width=12).pack(side="left")
        ttk.Label(position_row, text="Sekunden").pack(side="left", padx=6)
        ttk.Button(position_row, text="Position speichern",
                   command=self.save_position).pack(side="right")

        actions = ttk.Frame(right)
        actions.pack(fill="x", pady=(20, 8))
        ttk.Button(actions, text="▶ Abspielen", command=self.play_selected).pack(
            side="left", padx=(0, 7)
        )
        ttk.Button(actions, text="★ Favorit", command=self.toggle_favorite).pack(side="left")

        ttk.Button(right, text="Kategorie speichern", command=self.save_category).pack(
            fill="x", pady=5
        )
        ttk.Button(right, text="Datei im Explorer zeigen", command=self.show_in_folder).pack(
            fill="x", pady=5
        )
        ttk.Button(right, text="Aus Bibliothek entfernen", command=self.remove_video).pack(
            fill="x", pady=5
        )

    def build_download_tab(self, parent):
        # --- Umgebung (yt-dlp / FFmpeg / JS-Runtime) ---
        env = ttk.Frame(parent)
        env.pack(fill="x", pady=(0, 8))
        runtime, _ = self.js_runtime
        checks = [
            (f"yt-dlp {YTDLP_VERSION}" if YTDLP_VERSION else "yt-dlp fehlt", bool(YTDLP_VERSION)),
            ("FFmpeg" if self.ffmpeg else "FFmpeg fehlt (max. ~720p, kein MP3)", bool(self.ffmpeg)),
            (f"JS-Runtime: {runtime}" if runtime else "Deno fehlt (YouTube evtl. eingeschränkt)",
             bool(runtime)),
        ]
        for text, ok in checks:
            ttk.Label(env, text=("✔ " if ok else "✖ ") + text,
                      foreground="#2e7d32" if ok else "#c62828").pack(side="left", padx=(0, 18))

        # --- Link-Eingabe ---
        input_row = ttk.Frame(parent)
        input_row.pack(fill="x")
        left = ttk.Frame(input_row)
        left.pack(side="left", fill="both", expand=True)
        ttk.Label(left, text="Links (ein Link pro Zeile, Video oder Playlist)",
                  style="Section.TLabel").pack(anchor="w", pady=(0, 4))
        self.url_text = tk.Text(left, height=4, font=("Consolas", 10), wrap="none",
                                relief="solid", borderwidth=1, undo=True)
        self.url_text.pack(fill="both", expand=True)
        self.url_text.bind("<Control-Return>", lambda _: (self.enqueue_urls(), "break")[1])

        buttons = ttk.Frame(input_row, padding=(10, 22, 0, 0))
        buttons.pack(side="right", fill="y")
        self.add_button = ttk.Button(buttons, text="⬇  Herunterladen", style="Accent.TButton",
                                     command=self.enqueue_urls)
        self.add_button.pack(fill="x")
        ttk.Button(buttons, text="Aus Zwischenablage", command=self.paste_clipboard).pack(
            fill="x", pady=(6, 0))
        ttk.Label(buttons, text="Strg+Enter", foreground="#888").pack(pady=(4, 0))

        # --- Optionen ---
        opts = ttk.LabelFrame(parent, text=" Optionen ", padding=(12, 8))
        opts.pack(fill="x", pady=10)

        ttk.Label(opts, text="Format:").grid(row=0, column=0, sticky="w")
        preset = self.get_setting("preset", DEFAULT_PRESET)
        self.preset_var = tk.StringVar(value=preset if preset in FORMAT_PRESETS else DEFAULT_PRESET)
        ttk.Combobox(opts, textvariable=self.preset_var, values=list(FORMAT_PRESETS),
                     state="readonly", width=26).grid(row=0, column=1, sticky="w", padx=(6, 20))

        ttk.Label(opts, text="Zielordner:").grid(row=0, column=2, sticky="w")
        self.target_var = tk.StringVar(value=self.get_setting("download_dir", str(DEFAULT_DOWNLOAD_DIR)))
        ttk.Entry(opts, textvariable=self.target_var, width=46).grid(row=0, column=3, sticky="we",
                                                                      padx=(6, 4))
        ttk.Button(opts, text="…", width=3, command=self.choose_target).grid(row=0, column=4)
        ttk.Button(opts, text="Öffnen", command=self.open_target).grid(row=0, column=5, padx=(4, 0))

        ttk.Label(opts, text="Kategorie:").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.dl_category_var = tk.StringVar(value=self.get_setting("dl_category", "Downloads"))
        ttk.Entry(opts, textvariable=self.dl_category_var, width=28).grid(
            row=1, column=1, sticky="w", padx=(6, 20), pady=(8, 0))

        flags = ttk.Frame(opts)
        flags.grid(row=1, column=2, columnspan=4, sticky="w", pady=(8, 0))
        self.playlist_var = tk.BooleanVar(value=self.get_setting("playlist", "0") == "1")
        self.archive_var = tk.BooleanVar(value=self.get_setting("archive", "1") == "1")
        self.library_var = tk.BooleanVar(value=self.get_setting("library", "1") == "1")
        ttk.Checkbutton(flags, text="Ganze Playlist laden", variable=self.playlist_var).pack(side="left")
        ttk.Checkbutton(flags, text="Bereits Geladenes überspringen",
                        variable=self.archive_var).pack(side="left", padx=14)
        ttk.Checkbutton(flags, text="In Bibliothek aufnehmen",
                        variable=self.library_var).pack(side="left")
        ttk.Label(flags, text="Parallel:").pack(side="left", padx=(18, 4))
        self.workers_var = tk.StringVar(value=str(self.manager.max_workers))
        ttk.Spinbox(flags, from_=1, to=4, width=3, textvariable=self.workers_var, state="readonly",
                    command=lambda: self.manager.set_max_workers(self.workers_var.get())).pack(side="left")
        opts.columnconfigure(3, weight=1)

        # --- Warteschlange ---
        queue_frame = ttk.Frame(parent)
        queue_frame.pack(fill="both", expand=True)
        columns = ("title", "preset", "status", "progress", "size", "speed", "eta")
        self.queue_tree = ttk.Treeview(queue_frame, columns=columns, show="headings",
                                       selectmode="extended", height=7)
        headings = {"title": ("Titel / Link", 300, "w"), "preset": ("Format", 175, "w"),
                    "status": ("Status", 160, "w"), "progress": ("Fortschritt", 200, "w"),
                    "size": ("Größe", 80, "e"), "speed": ("Tempo", 85, "e"),
                    "eta": ("Rest", 60, "e")}
        for col, (text, width, anchor) in headings.items():
            self.queue_tree.heading(col, text=text)
            self.queue_tree.column(col, width=width, anchor=anchor, stretch=(col == "title"))
        self.queue_tree.tag_configure("done", foreground="#2e7d32")
        self.queue_tree.tag_configure("error", foreground="#c62828")
        self.queue_tree.tag_configure("muted", foreground="#888")
        self.queue_tree.tag_configure("active", foreground="#1565c0")
        sb = ttk.Scrollbar(queue_frame, orient="vertical", command=self.queue_tree.yview)
        self.queue_tree.configure(yscrollcommand=sb.set)
        self.queue_tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.queue_tree.bind("<Double-1>", lambda _: self.open_selected_download())

        # --- Gesamtfortschritt + Aktionen ---
        bottom = ttk.Frame(parent)
        bottom.pack(fill="x", pady=(8, 0))
        self.overall_var = tk.DoubleVar(value=0)
        ttk.Progressbar(bottom, variable=self.overall_var, maximum=100, length=260,
                        style="Green.Horizontal.TProgressbar").pack(side="left")
        self.overall_label = ttk.Label(bottom, text="Warteschlange leer", foreground="#555")
        self.overall_label.pack(side="left", padx=10)
        ttk.Button(bottom, text="Fertige entfernen", command=self.clear_finished).pack(side="right")
        ttk.Button(bottom, text="Alle abbrechen", command=self.cancel_all).pack(side="right", padx=6)
        ttk.Button(bottom, text="Auswahl abbrechen", command=self.cancel_selected).pack(side="right")

        # --- Protokoll ---
        self.log = ScrolledText(parent, height=6, font=("Consolas", 9), state="disabled",
                                relief="solid", borderwidth=1, background="#fafafa")
        self.log.pack(fill="x", pady=(8, 0))

        if yt_dlp is None:
            self.add_button.state(["disabled"])
            self.write_log('yt-dlp ist nicht installiert:  py -m pip install -U "yt-dlp[default]"')

    # ------------------------------------------------------------------ Download: Eingabe
    def paste_clipboard(self):
        try:
            text = self.root.clipboard_get()
        except tk.TclError:
            return
        current = self.url_text.get("1.0", "end").strip()
        self.url_text.insert("end", ("\n" if current else "") + text.strip())

    def choose_target(self):
        folder = filedialog.askdirectory(title="Zielordner wählen", initialdir=self.target_var.get())
        if folder:
            self.target_var.set(folder)

    def open_target(self):
        target = Path(self.target_var.get())
        target.mkdir(parents=True, exist_ok=True)
        open_in_file_manager(target)

    def enqueue_urls(self):
        if yt_dlp is None:
            return
        raw = self.url_text.get("1.0", "end")
        urls = [u.strip() for u in re.split(r"[\s]+", raw) if u.strip()]
        valid = [u for u in urls if re.match(r"^https?://\S+$", u, re.IGNORECASE)]
        invalid = len(urls) - len(valid)
        if not valid:
            messagebox.showwarning("OfflineTube", "Bitte mindestens einen gültigen Link (http/https) eingeben.")
            return

        target = self.target_var.get().strip() or str(DEFAULT_DOWNLOAD_DIR)
        running = {j.url for j in self.jobs.values() if j.status not in FINAL_STATES}
        added = 0
        for url in dict.fromkeys(valid):                 # Duplikate in der Eingabe entfernen
            if url in running:
                self.write_log(f"Bereits in der Warteschlange: {url}")
                continue
            job = DownloadJob(
                job_id=self.next_job_id, url=url, preset=self.preset_var.get(),
                target_dir=target, playlist=self.playlist_var.get(),
                use_archive=self.archive_var.get(), add_to_library=self.library_var.get(),
                category=self.dl_category_var.get().strip() or "Downloads",
            )
            self.next_job_id += 1
            self.jobs[job.job_id] = job
            self.queue_tree.insert("", "end", iid=f"job{job.job_id}", tags=("muted",),
                                   values=(url, job.preset, "Wartet", text_bar(0), "", "", ""))
            self.manager.submit(job)
            added += 1

        self.url_text.delete("1.0", "end")
        if invalid:
            self.write_log(f"{invalid} Eintrag/Einträge ohne gültigen Link ignoriert.")
        self.status_var.set(f"{added} Download(s) zur Warteschlange hinzugefügt.")
        self.update_overall()

    # ------------------------------------------------------------------ Download: Events
    def poll_events(self):
        """Holt alle Events der Worker ab. Mehrere Fortschritts-Events desselben Jobs werden
        zusammengefasst, damit die GUI auch bei vielen parallelen Downloads flüssig bleibt."""
        latest_progress = {}
        others = []
        try:
            for _ in range(1000):
                kind, job_id, data = self.events.get_nowait()
                if kind == "progress":
                    latest_progress[job_id] = data
                else:
                    others.append((kind, job_id, data))
        except queue.Empty:
            pass

        for job_id, data in latest_progress.items():
            self.apply_progress(job_id, data)
        for kind, job_id, data in others:
            if kind == "status":
                self.set_job_status(job_id, data["status"])
            elif kind == "log":
                self.write_log(f"#{job_id} {data['text']}")
            elif kind == "finished":
                self.finish_job(job_id, data)
        if latest_progress or others:
            self.update_overall()
        self.root.after(100, self.poll_events)

    def _row(self, job_id):
        iid = f"job{job_id}"
        return iid if self.queue_tree.exists(iid) else None

    def apply_progress(self, job_id, data):
        job = self.jobs.get(job_id)
        iid = self._row(job_id)
        if job is None or iid is None or job.status in FINAL_STATES:
            return
        job.status = data["status"]
        if data["percent"] is not None:
            job.percent = data["percent"]
        values = list(self.queue_tree.item(iid, "values"))
        if data.get("title"):
            values[0] = data["title"]
        values[2] = data["status"]
        values[3] = text_bar(data["percent"])
        values[4] = fmt_bytes(data.get("total"))
        values[5] = f"{fmt_bytes(data['speed'])}/s" if data.get("speed") else ""
        values[6] = fmt_eta(data.get("eta"))
        self.queue_tree.item(iid, values=values, tags=("active",))

    def set_job_status(self, job_id, status):
        job = self.jobs.get(job_id)
        iid = self._row(job_id)
        if job is None or iid is None or job.status in FINAL_STATES:
            return
        job.status = status
        self.queue_tree.set(iid, "status", status)
        self.queue_tree.item(iid, tags=("active",))

    def finish_job(self, job_id, data):
        job = self.jobs.get(job_id)
        if job is None:
            return
        job.status = data["status"]
        if job.status == "Fertig":
            job.percent = 100.0
        files = [f for f in data.get("files", []) if Path(f).is_file()]
        job.files = files

        iid = self._row(job_id)
        if iid:
            values = list(self.queue_tree.item(iid, "values"))
            values[2] = job.status
            values[3] = text_bar(100.0) if job.status == "Fertig" else values[3]
            values[5] = values[6] = ""
            if files:
                values[4] = fmt_bytes(sum(Path(f).stat().st_size for f in files))
                if len(files) > 1:
                    values[0] = f"{values[0]}  ({len(files)} Dateien)"
            tag = {"Fertig": "done", "Fehler": "error"}.get(job.status, "muted")
            self.queue_tree.item(iid, values=values, tags=(tag,))

        if data.get("error"):
            self.write_log(f"#{job_id} {job.status}: {data['error']}")
        if files and job.add_to_library:
            added = self.add_paths(files, category=job.category, allowed=DOWNLOAD_IMPORT_EXT,
                                   strip_id=True)
            self.write_log(f"#{job_id} {len(files)} Datei(en) gespeichert, {added} neu in der Bibliothek.")
        elif files:
            self.write_log(f"#{job_id} {len(files)} Datei(en) gespeichert in {job.target_dir}")

    def update_overall(self):
        if not self.jobs:
            self.overall_var.set(0)
            self.overall_label.config(text="Warteschlange leer")
            return
        total = len(self.jobs)
        finished = sum(1 for j in self.jobs.values() if j.status in FINAL_STATES)
        running = sum(1 for j in self.jobs.values() if j.status not in FINAL_STATES | {"Wartet"})
        progress = sum(100.0 if j.status in FINAL_STATES else j.percent for j in self.jobs.values())
        self.overall_var.set(progress / total)
        self.overall_label.config(text=f"{finished} von {total} abgeschlossen · {running} aktiv")

    def write_log(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", time.strftime("%H:%M:%S  ") + text + "\n")
        # Protokoll begrenzen, damit es bei langen Sitzungen nicht unbegrenzt wächst
        if int(self.log.index("end-1c").split(".")[0]) > 1000:
            self.log.delete("1.0", "200.0")
        self.log.see("end")
        self.log.configure(state="disabled")

    # ------------------------------------------------------------------ Download: Aktionen
    def selected_jobs(self):
        return [self.jobs[int(iid[3:])] for iid in self.queue_tree.selection()
                if int(iid[3:]) in self.jobs]

    def cancel_selected(self):
        jobs = self.selected_jobs()
        if not jobs:
            messagebox.showinfo("OfflineTube", "Bitte wähle zuerst einen Download aus.")
            return
        for job in jobs:
            self.cancel_job(job)

    def cancel_all(self):
        for job in self.jobs.values():
            self.cancel_job(job)

    def cancel_job(self, job):
        if job.status in FINAL_STATES or job.cancel.is_set():
            return
        job.cancel.set()      # der Worker bricht beim nächsten Hook-Aufruf ab
        self.set_job_status(job.job_id, "Wird abgebrochen …")

    def clear_finished(self):
        for job_id in [j.job_id for j in self.jobs.values() if j.status in FINAL_STATES]:
            if self._row(job_id):
                self.queue_tree.delete(f"job{job_id}")
            del self.jobs[job_id]
        self.update_overall()

    def open_selected_download(self):
        jobs = self.selected_jobs()
        if not jobs:
            return
        job = jobs[0]
        if job.files:
            self.reveal_file(Path(job.files[0]))
        else:
            Path(job.target_dir).mkdir(parents=True, exist_ok=True)
            open_in_file_manager(job.target_dir)

    # ------------------------------------------------------------------ Bibliothek
    def import_files(self):
        files = filedialog.askopenfilenames(
            title="Videodateien auswählen",
            filetypes=[("Videodateien", "*.mp4 *.mkv *.avi *.mov *.wmv *.webm *.m4v"),
                       ("Alle Dateien", "*.*")]
        )
        self.add_paths(files)

    def scan_folder(self):
        folder = filedialog.askdirectory(title="Videoordner auswählen")
        if not folder:
            return
        paths = [str(p) for p in Path(folder).rglob("*")
                 if p.suffix.lower() in SUPPORTED and p.is_file()]
        self.add_paths(paths)

    def add_paths(self, paths, category=None, allowed=SUPPORTED, strip_id=False):
        added = 0
        for raw in paths:
            path = Path(raw).expanduser().resolve()
            if not path.is_file() or path.suffix.lower() not in allowed:
                continue
            try:
                cursor = self.conn.execute(
                    "INSERT OR IGNORE INTO videos (path, title, category) VALUES (?, ?, ?)",
                    (str(path), clean_title(path.stem) if strip_id else path.stem,
                     category or "Ohne Kategorie")
                )
                added += cursor.rowcount
            except sqlite3.Error:
                pass
        self.conn.commit()
        self.refresh_videos()
        self.status_var.set(f"{added} neue Videos hinzugefügt.")
        return added

    def refresh_videos(self):
        if not hasattr(self, "tree"):
            return
        selected = self.tree.selection()
        self.tree.delete(*self.tree.get_children())

        categories = ["Alle"] + [
            row["category"] for row in self.conn.execute(
                "SELECT DISTINCT category FROM videos ORDER BY category"
            )
        ]
        self.category_box["values"] = categories
        if self.category_var.get() not in categories:
            self.category_var.set("Alle")

        query = self.search_var.get().strip().lower()
        category = self.category_var.get()
        sql = "SELECT * FROM videos WHERE 1=1"
        params = []
        if query:
            sql += " AND (LOWER(title) LIKE ? OR LOWER(path) LIKE ?)"
            params.extend([f"%{query}%", f"%{query}%"])
        if category != "Alle":
            sql += " AND category = ?"
            params.append(category)
        if self.favorites_only.get():
            sql += " AND favorite = 1"
        sql += " ORDER BY title COLLATE NOCASE"

        for row in self.conn.execute(sql, params):
            self.tree.insert(
                "", "end", iid=str(row["id"]),
                values=(row["title"], row["category"], "★" if row["favorite"] else "")
            )
        # Auswahl nach dem Neuladen erhalten (z. B. nach "Favorit" oder "Kategorie speichern")
        still_there = [iid for iid in selected if self.tree.exists(iid)]
        if still_there:
            self.tree.selection_set(still_there)
        self.status_var.set(f"{len(self.tree.get_children())} Videos angezeigt.")

    def selected_row(self):
        row = self.selected_row_silent()
        if row is None:
            messagebox.showinfo("OfflineTube", "Bitte wähle zuerst ein Video aus.")
        return row

    def selected_row_silent(self):
        selection = self.tree.selection()
        if not selection:
            return None
        return self.conn.execute(
            "SELECT * FROM videos WHERE id = ?", (int(selection[0]),)
        ).fetchone()

    def on_select(self, _event=None):
        row = self.selected_row_silent()
        if row is None:
            return
        self.current_video_id = row["id"]
        self.current_video_path = row["path"]
        self.detail_title.config(text=row["title"])
        self.detail_path.config(text=row["path"])
        self.edit_category.set(row["category"])
        seconds = int(row["last_position"] or 0)
        self.position_label.config(
            text=f"{seconds // 60} Min. {seconds % 60} Sek." if seconds else "Noch keine Position gespeichert"
        )
        self.position_entry_var.set(str(seconds))

    def save_position(self):
        if self.current_video_id is None:
            messagebox.showinfo("OfflineTube", "Bitte wähle zuerst ein Video aus.")
            return
        try:
            seconds = int(self.position_entry_var.get().strip())
            if seconds < 0:
                raise ValueError
        except ValueError:
            messagebox.showerror("Ungültige Position", "Gib eine ganze Zahl ab 0 Sekunden ein.")
            return
        self.conn.execute(
            "UPDATE videos SET last_position = ? WHERE id = ?",
            (seconds, self.current_video_id)
        )
        self.conn.commit()
        self.position_label.config(text=f"{seconds // 60} Min. {seconds % 60} Sek.")
        self.status_var.set("Wiedergabeposition gespeichert. Beim nächsten Start kann VLC dort fortsetzen.")

    def play_selected(self):
        row = self.selected_row()
        if row is None:
            return
        path = Path(row["path"])
        if not path.is_file():
            messagebox.showerror("Datei nicht gefunden", f"Die Datei existiert nicht mehr:\n{path}")
            return

        # VLC als externer Player; gespeicherte Position über --start-time
        start = int(row["last_position"] or 0)
        vlc = self.find_vlc()
        try:
            if vlc:
                command = [vlc, "--started-from-file", "--play-and-exit"]
                if start > 0:
                    command.append(f"--start-time={start}")
                command.append(str(path))
                subprocess.Popen(command)
                self.status_var.set(f"VLC gestartet: {path.name}")
            else:
                open_in_file_manager(path)
                self.status_var.set("Video im Standardplayer geöffnet (Position nur mit VLC).")
        except OSError as exc:
            messagebox.showerror("Wiedergabefehler", str(exc))

    def find_vlc(self):
        candidates = []
        if sys.platform.startswith("win"):
            candidates += [
                os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"),
                             "VideoLAN", "VLC", "vlc.exe"),
                os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                             "VideoLAN", "VLC", "vlc.exe")
            ]
        elif sys.platform == "darwin":
            candidates.append("/Applications/VLC.app/Contents/MacOS/VLC")
        else:
            candidates.append("/usr/bin/vlc")
        for candidate in candidates:
            if os.path.isfile(candidate):
                return candidate
        return shutil.which("vlc")

    def save_category(self):
        if self.current_video_id is None:
            messagebox.showinfo("OfflineTube", "Bitte wähle zuerst ein Video aus.")
            return
        category = self.edit_category.get().strip() or "Ohne Kategorie"
        self.conn.execute(
            "UPDATE videos SET category = ? WHERE id = ?",
            (category, self.current_video_id)
        )
        self.conn.commit()
        self.refresh_videos()
        self.status_var.set("Kategorie gespeichert.")

    def toggle_favorite(self):
        row = self.selected_row()
        if row is None:
            return
        self.conn.execute(
            "UPDATE videos SET favorite = ? WHERE id = ?",
            (0 if row["favorite"] else 1, row["id"])
        )
        self.conn.commit()
        self.refresh_videos()
        self.status_var.set("Favorit aktualisiert.")

    def show_in_folder(self):
        row = self.selected_row()
        if row is None:
            return
        path = Path(row["path"])
        if not path.exists():
            messagebox.showerror("Fehler", "Die Videodatei wurde nicht gefunden.")
            return
        self.reveal_file(path)

    def reveal_file(self, path):
        if sys.platform.startswith("win"):
            subprocess.Popen(["explorer", "/select,", str(path)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path.parent)])

    def remove_video(self):
        row = self.selected_row()
        if row is None:
            return
        if not messagebox.askyesno(
            "Entfernen", "Video nur aus der OfflineTube-Bibliothek entfernen?\n"
                         "Die eigentliche Datei bleibt erhalten."
        ):
            return
        self.conn.execute("DELETE FROM videos WHERE id = ?", (row["id"],))
        self.conn.commit()
        self.current_video_id = None
        self.refresh_videos()
        self.detail_title.config(text="Wähle ein Video aus.")
        self.detail_path.config(text="")
        self.edit_category.set("")
        self.position_label.config(text="Noch keine Position gespeichert")

    # ------------------------------------------------------------------ Beenden
    def close(self):
        active = [j for j in self.jobs.values() if j.status not in FINAL_STATES]
        if active and not messagebox.askyesno(
            "Downloads laufen",
            f"{len(active)} Download(s) sind noch nicht fertig.\n"
            "Trotzdem beenden? Angefangene Dateien werden beim nächsten Mal fortgesetzt."
        ):
            return
        for job in active:
            job.cancel.set()
        self.set_setting("download_dir", self.target_var.get())
        self.set_setting("preset", self.preset_var.get())
        self.set_setting("dl_category", self.dl_category_var.get())
        self.set_setting("playlist", int(self.playlist_var.get()))
        self.set_setting("archive", int(self.archive_var.get()))
        self.set_setting("library", int(self.library_var.get()))
        self.set_setting("workers", self.manager.max_workers)
        self.conn.commit()
        self.conn.close()
        self.root.destroy()


if __name__ == "__main__":
    if sys.platform.startswith("win"):
        try:  # scharfe Schrift auf HiDPI-Displays
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    root = tk.Tk()
    app = OfflineTube(root)
    root.mainloop()