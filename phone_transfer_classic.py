"""Phone Transfer - a File Explorer-style window for this PC and your Android phone (USB-C, ADB).
Browse drives and the phone, Ctrl+C / Ctrl+X / Ctrl+V between them, drag and drop, preview pane.
Needs: adb.exe in ./platform-tools (or on PATH), USB debugging on the phone,
       pip install Pillow tkinterdnd2"""
import hashlib, os, shutil, subprocess, tempfile, threading, time, tkinter as tk
from tkinter import messagebox, simpledialog, ttk
from PIL import Image, ImageTk
from tkinterdnd2 import DND_FILES, TkinterDnD

HERE = os.path.dirname(os.path.abspath(__file__))
ADB = next((p for p in [os.path.join(HERE, "platform-tools", "adb.exe"),
                        os.path.join(HERE, "adb.exe"), shutil.which("adb")]
            if p and os.path.exists(p)), None)
NOWIN = 0x08000000
PHONE_ROOT = "/sdcard"
CACHE = os.path.join(tempfile.gettempdir(), "phone_transfer_cache")
HOME = os.path.expanduser("~")

# Windows 11 File Explorer (dark) palette
GROUND, PANE, RAISED, LINE = "#191919", "#191919", "#2d2d2d", "#2b2b2b"
ADDR, SEL, HOVER = "#2b2b2b", "#3d3d3d", "#2d2d2d"
TEXT, DIM, FAINT = "#ffffff", "#d0d0d0", "#9d9d9d"
DONE, WAIT, MOSS, OCHRE = "#4cc2ff", "#ff99a4", SEL, "#4cc2ff"
TABBAR = "#202020"
UI = ("Segoe UI", 9)


def drive_label(d):
    """'New Volume (D:)' - the same name Explorer shows."""
    import ctypes
    buf = ctypes.create_unicode_buffer(261)
    ok = ctypes.windll.kernel32.GetVolumeInformationW(d, buf, 261, None, None, None, None, 0)
    return f"{(buf.value if ok and buf.value else 'Local Disk')} ({d[:2]})"

IMAGE_EXT = {"jpg", "jpeg", "png", "gif", "webp", "bmp", "tif", "tiff", "ico"}
TEXT_EXT = {"txt", "md", "csv", "log", "json", "xml", "html", "htm", "css", "js", "py", "ini",
            "cfg", "yaml", "yml", "srt", "vtt", "bat", "ps1", "sh", "java", "kt", "c", "cpp", "h", "ts"}


# ---------------------------------------------------------------- backends
def adb(*args):
    r = subprocess.run([ADB, *args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", creationflags=NOWIN)
    return r.returncode, (r.stdout + r.stderr).strip()


def q(s):  # quote for the phone's shell
    return "'" + s.replace("'", "'\\''") + "'"


def sh(cmd):
    return adb("shell", cmd)


def ext_of(name):
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def list_dir(loc, path):
    """-> list of (name, is_dir, size, mtime)"""
    out = []
    if loc == "pc":
        for e in os.scandir(path):
            try:
                st = e.stat()
                if st.st_file_attributes & 0x6: continue   # hidden/system, which Explorer hides too
                out.append((e.name, e.is_dir(), st.st_size, st.st_mtime))
            except OSError:
                pass
        return out
    code, text = sh(f'find {q(path + "/")} -mindepth 1 -maxdepth 1 -exec stat -c "%F|%s|%Y|%n" {{}} +')
    if code and "|" not in text:
        raise OSError(text or "Can't open folder")
    for line in text.splitlines():
        p = line.split("|", 3)
        if len(p) == 4 and p[1].isdigit():
            out.append((p[3].rstrip("/").rsplit("/", 1)[-1], p[0] == "directory", int(p[1]), int(p[2])))
    return out


def join(loc, path, name):
    return os.path.join(path, name) if loc == "pc" else path.rstrip("/") + "/" + name


def base(loc, path):
    return os.path.basename(path.rstrip("\\/")) if loc == "pc" else path.rsplit("/", 1)[-1]


def parent(loc, path):
    if loc == "home": return None
    if loc == "pc":
        up = os.path.dirname(path.rstrip("\\/"))
        return ("pc", up) if up and up != path and len(path) > 3 else ("home", "")
    return ("phone", path.rsplit("/", 1)[0]) if path.count("/") > 1 else ("home", "")


def copy_item(src_loc, src, dst_loc, dst_dir):
    if src_loc == "phone" and dst_loc == "pc":
        code, out = adb("pull", "-a", src, dst_dir)
    elif src_loc == "pc" and dst_loc == "phone":
        code, out = adb("push", src, dst_dir + "/")
    elif src_loc == dst_loc == "phone":
        code, out = sh(f"cp -r {q(src)} {q(dst_dir + '/')}")
    else:
        target = os.path.join(dst_dir, os.path.basename(src.rstrip("\\/")))
        if os.path.abspath(target) == os.path.abspath(src):
            root, e = os.path.splitext(target); target = f"{root} - Copy{e}"
        (shutil.copytree if os.path.isdir(src) else shutil.copy2)(src, target)
        code, out = 0, ""
    if code:
        raise OSError(out.splitlines()[-1] if out else "copy failed")


def delete_item(loc, path):
    if loc == "pc":
        shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
    else:
        code, out = sh(f"rm -rf {q(path)}")
        if code: raise OSError(out)


def explorer_folder_at(x, y):
    """Folder shown in the Windows Explorer window (or desktop) at screen point x, y."""
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    u.WindowFromPoint.argtypes = [wintypes.POINT]; u.WindowFromPoint.restype = wintypes.HWND
    u.GetAncestor.argtypes = [wintypes.HWND, ctypes.c_uint]; u.GetAncestor.restype = wintypes.HWND
    root = u.GetAncestor(u.WindowFromPoint(wintypes.POINT(x, y)), 2)
    cls = ctypes.create_unicode_buffer(256); u.GetClassNameW(root, cls, 256)
    if cls.value in ("Progman", "WorkerW"):
        buf = ctypes.create_unicode_buffer(260); ctypes.windll.shell32.SHGetFolderPathW(0, 0x10, 0, 0, buf)
        return buf.value
    if cls.value != "CabinetWClass": return None
    title = ctypes.create_unicode_buffer(512); u.GetWindowTextW(root, title, 512)
    ps = '(New-Object -ComObject Shell.Application).Windows() | % { "$($_.HWND)|$($_.Document.Folder.Self.Path)" }'
    out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                         creationflags=NOWIN).stdout
    cands = [l.split("|", 1)[1].strip() for l in out.splitlines()
             if "|" in l and l.split("|", 1)[0].strip() == str(root)]
    cands = [c for c in cands if os.path.isdir(c)]
    if len(cands) > 1:   # Explorer tabs share one window; the title names the active tab
        t = title.value.split(" - ")[0].strip().lower()
        best = [c for c in cands if os.path.basename(c.rstrip("\\")).lower() == t or drive_label(c).lower() == t]
        cands = best or cands
    return cands[0] if cands else None


def measure(loc, path):
    """Total bytes of a file or folder (0 if missing)."""
    if loc == "pc":
        if os.path.isfile(path): return os.path.getsize(path)
        tot = 0
        for root, _, files in os.walk(path):
            for f in files:
                try: tot += os.path.getsize(os.path.join(root, f))
                except OSError: pass
        return tot
    code, out = sh(f"du -s -k {q(path)} 2>/dev/null")
    try: return int(out.split()[0]) * 1024
    except (IndexError, ValueError): return 0


def phone_local_copy(path, mtime):
    """Pull a phone file into the cache once, for preview/open."""
    os.makedirs(CACHE, exist_ok=True)
    key = hashlib.md5(f"{path}|{mtime}".encode()).hexdigest()[:12]
    d = os.path.join(CACHE, key); local = os.path.join(d, path.rsplit("/", 1)[-1])
    if not os.path.exists(local):
        os.makedirs(d, exist_ok=True); copy_item("phone", path, "pc", d)
    return local


def human(n):
    for u in ("bytes", "KB", "MB", "GB"):
        if n < 1024: return f"{n:,.0f} {u}" if u in ("bytes", "KB") else f"{n:,.1f} {u}"
        n /= 1024
    return f"{n:,.1f} TB"


TYPES = {"jpg": "JPEG image", "jpeg": "JPEG image", "png": "PNG image", "heic": "HEIC image",
         "mp4": "MP4 video", "mov": "MOV video", "mp3": "MP3 audio", "m4a": "M4A audio",
         "pdf": "PDF document", "docx": "Word document", "xlsx": "Excel sheet", "pptx": "PowerPoint",
         "txt": "Text document", "zip": "ZIP archive", "apk": "Android app", "exe": "Application"}


def ftype(name, is_dir):
    if is_dir: return "File folder"
    e = ext_of(name)
    return TYPES.get(e, f"{e.upper()} file" if e else "File")


def icon(name, is_dir):
    if is_dir: return "📁"
    e = ext_of(name)
    if e in IMAGE_EXT or e == "heic": return "🖼"
    if e in ("mp4", "mov", "mkv", "avi", "3gp", "webm"): return "🎞"
    if e in ("mp3", "m4a", "wav", "flac", "ogg", "opus", "aac"): return "🎵"
    if e in ("zip", "rar", "7z"): return "🗜"
    return "📄"


# ---------------------------------------------------------------- Explorer-style colour icons
ICONS = {}


def build_icons():
    from PIL import ImageDraw
    def mk(draw_fn):
        im = Image.new("RGBA", (64, 64), (0, 0, 0, 0)); draw_fn(ImageDraw.Draw(im))
        return ImageTk.PhotoImage(im.resize((18, 18), Image.LANCZOS))
    def folder(d):
        d.rounded_rectangle((4, 12, 30, 24), 4, fill="#e0a526")
        d.rounded_rectangle((4, 18, 60, 54), 5, fill="#f8c94a")
    def page(color):
        def f(d):
            d.polygon([(14, 4), (40, 4), (52, 16), (52, 60), (14, 60)], fill="#f2f2f2")
            d.polygon([(40, 4), (40, 16), (52, 16)], fill="#bdbdbd")
            if color: d.rectangle((20, 30, 46, 52), fill=color)
        return f
    def drive(d):
        d.rounded_rectangle((4, 20, 60, 48), 6, fill="#9a9a9a"); d.rectangle((10, 38, 54, 42), fill="#5b5b5b")
        d.ellipse((46, 26, 52, 32), fill="#4cc2ff")
    def phone(d):
        d.rounded_rectangle((16, 2, 48, 62), 7, fill="#6b6b6b"); d.rounded_rectangle((20, 8, 44, 54), 3, fill="#4cc2ff")
    def pc(d):
        d.rounded_rectangle((4, 8, 60, 44), 4, fill="#4cc2ff"); d.rectangle((26, 44, 38, 54), fill="#9a9a9a")
        d.rectangle((16, 54, 48, 58), fill="#9a9a9a")
    for key, fn in (("📁", folder), ("📄", page(None)), ("🖼", page("#45a5e8")), ("🎞", page("#a96ee8")),
                    ("🎵", page("#e86e9b")), ("🗜", page("#e8b84a")), ("💽", drive), ("📱", phone), ("🖥", pc)):
        ICONS[key] = mk(fn)


def with_icon(kw):
    t = kw.get("text")
    if isinstance(t, str) and "  " in t and t.split("  ", 1)[0] in ICONS:
        k, rest = t.split("  ", 1); kw["image"] = ICONS[k]; kw["text"] = " " + rest
    return kw


class IconTree(ttk.Treeview):
    """Treeview that turns the leading emoji in item text into a colour icon."""
    def insert(self, parent, index, iid=None, **kw):
        return super().insert(parent, index, iid, **with_icon(kw))

    def item(self, item, option=None, **kw):
        if option == "text" and not kw:
            v = super().item(item, "text"); img = super().item(item, "image")
            for k, ph in ICONS.items():
                if img and str(ph) == str(img[0] if isinstance(img, tuple) else img): return f"{k} {v}"
            return v
        return super().item(item, option, **with_icon(kw))


# ---------------------------------------------------------------- UI
class Explorer(TkinterDnD.Tk):
    def __init__(self):
        super().__init__()
        self.title("Phone Transfer")
        self.geometry("1280x720"); self.minsize(960, 500)
        self.configure(bg=GROUND)
        self.loc, self.path = "home", ""
        self.back_stack, self.fwd_stack = [], []
        self.clip = None                     # ("copy"|"cut", loc, [paths])
        self.rows, self.targets = [], {}     # targets: home-view iid -> (loc, path)
        self.sort_col, self.sort_rev = "name", False
        self.busy, self.phone_ok, self.phone_name = False, False, "Phone"
        self.preview_token, self.preview_img = 0, None
        self.drag = None
        build_icons(); self.styles(); self.build(); self.bind_keys()
        self.after(50, self.check_phone)

    # ---------- look
    def styles(self):
        s = ttk.Style(self); s.theme_use("clam")
        s.configure(".", background=GROUND, foreground=TEXT, font=UI)
        for name, bg in (("Treeview", GROUND), ("Nav.Treeview", PANE)):
            s.configure(name, background=bg, fieldbackground=bg, foreground=TEXT,
                        rowheight=28, borderwidth=0, font=UI)
            s.map(name, background=[("selected", MOSS)], foreground=[("selected", TEXT)])
            s.layout(name, [("Treeview.treearea", {"sticky": "nswe"})])
        s.configure("Treeview.Heading", background=GROUND, foreground=DIM, relief="flat",
                    borderwidth=0, padding=(8, 6), font=("Segoe UI", 9))
        s.map("Treeview.Heading", background=[("active", RAISED)])
        s.configure("Vertical.TScrollbar", background=RAISED, troughcolor=GROUND, borderwidth=0,
                    arrowcolor=FAINT, bordercolor=GROUND, lightcolor=RAISED, darkcolor=RAISED)
        s.configure("A.Horizontal.TProgressbar", background=DONE, troughcolor=RAISED,
                    borderwidth=0, lightcolor=DONE, darkcolor=DONE)
        s.configure("Disk.Horizontal.TProgressbar", background="#4f8fd6", troughcolor=RAISED,
                    borderwidth=0, lightcolor="#4f8fd6", darkcolor="#4f8fd6")

    def tool(self, parent, text, cmd):
        b = tk.Label(parent, text=text, bg=GROUND, fg=TEXT, font=("Segoe UI", 11), padx=10, pady=4, cursor="hand2")
        b.bind("<Button-1>", lambda e: cmd())
        b.bind("<Enter>", lambda e: b.config(bg=RAISED))
        b.bind("<Leave>", lambda e: b.config(bg=GROUND))
        return b

    def build(self):
        self.tabbar = tk.Frame(self, bg=TABBAR); self.tabbar.pack(fill="x")
        self.tabs, self.cur, self.hover_job, self.hover_tab = [], 0, None, None
        top = tk.Frame(self, bg=GROUND); top.pack(fill="x", padx=8, pady=(8, 4))
        for t, fn in (("←", self.go_back), ("→", self.go_fwd), ("↑", self.go_up), ("⟳", self.refresh)):
            self.tool(top, t, fn).pack(side="left")
        entry = dict(bg=ADDR, fg=TEXT, insertbackground=TEXT, relief="flat", font=UI,
                     highlightthickness=1, highlightbackground=LINE, highlightcolor=LINE)
        # address bar: clickable breadcrumbs; click the empty part to type a path
        self.addr_box = tk.Frame(top, bg=ADDR, highlightthickness=1, highlightbackground=LINE, height=32)
        self.addr_box.pack(side="left", fill="x", expand=True, padx=(6, 0))
        self.crumbs = tk.Frame(self.addr_box, bg=ADDR); self.crumbs.pack(fill="both", expand=True)
        self.crumbs.bind("<Button-1>", lambda e: self.edit_address())
        self.addr = tk.Entry(self.addr_box, **entry)
        self.addr.bind("<Return>", self.addr_go)
        self.addr.bind("<Escape>", lambda e: self.show_crumbs())
        self.addr.bind("<FocusOut>", lambda e: self.show_crumbs())
        self.search = tk.Entry(top, width=28, **entry); self.search.pack(side="left", padx=(8, 0), ipady=5)
        self.search.insert(0, "Search"); self.search.config(fg=FAINT)
        self.search.bind("<FocusIn>", lambda e: self.search.get() == "Search" and
                         (self.search.delete(0, "end"), self.search.config(fg=TEXT)))
        self.search.bind("<KeyRelease>", lambda e: self.render())

        cmd = tk.Frame(self, bg=GROUND); cmd.pack(fill="x", padx=8, pady=(0, 6))
        for txt, fn in (("＋  New folder", self.new_folder), ("✂  Cut", self.cut), ("⧉  Copy", self.copy),
                        ("📋  Paste", self.paste), ("✎  Rename", self.rename), ("🗑  Delete", self.delete), ("ⓘ  Properties", self.properties)):
            self.tool(cmd, txt, fn).pack(side="left")
        self.pv_toggle = self.tool(cmd, "▣  Preview pane", self.toggle_preview); self.pv_toggle.pack(side="right")
        self.phone_pill = tk.Label(cmd, text="● Checking phone…", bg=GROUND, fg=DIM, font=UI, padx=10)
        self.phone_pill.pack(side="right")
        tk.Frame(self, bg=LINE, height=1).pack(fill="x")

        self.body = body = tk.PanedWindow(self, orient="horizontal", bg=LINE, sashwidth=2, bd=0)
        body.pack(fill="both", expand=True)

        # navigation pane: This PC > folders, drives, phone > phone places
        self.nav = IconTree(body, style="Nav.Treeview", show="tree", selectmode="browse")
        body.add(self.nav, width=240, minsize=170)
        self.nav_items = {}
        pc = self.nav.insert("", "end", text="🖥  This PC", open=True, values=("home", ""))
        for name in ("Desktop", "Downloads", "Documents", "Pictures", "Music", "Videos"):
            p = os.path.join(HOME, name)
            if os.path.isdir(p): self.nav_add(pc, "📁  " + name, "pc", p)
        for d in self.drives():
            self.nav_add(pc, f"💽  {drive_label(d)}", "pc", d)
        self.nav_phone = self.nav.insert(pc, "end", text="📱  Phone", open=True, values=("phone", PHONE_ROOT))
        for name, p in (("Camera", "/DCIM/Camera"), ("Screenshots", "/Pictures/Screenshots"),
                        ("Pictures", "/Pictures"), ("Downloads", "/Download"), ("Documents", "/Documents"),
                        ("Music", "/Music"), ("Movies", "/Movies"),
                        ("WhatsApp", "/Android/media/com.whatsapp/WhatsApp/Media"),
                        ("All phone folders", "")):
            self.nav_add(self.nav_phone, "📁  " + name, "phone", PHONE_ROOT + p)
        self.nav.bind("<ButtonRelease-1>", self.nav_go)
        self.nav.bind("<<TreeviewOpen>>", self.nav_expand)

        # file list
        mid = tk.Frame(body, bg=GROUND); body.add(mid, minsize=420)
        self.tree = IconTree(mid, columns=("modified", "type", "size"), selectmode="extended")
        self.heads = {"#0": "Name", "modified": "Date modified", "type": "Type", "size": "Size"}
        for c, w, anchor in (("#0", 360, "w"), ("modified", 150, "w"), ("type", 130, "w"), ("size", 150, "e")):
            key = "name" if c == "#0" else c
            self.tree.heading(c, text=self.heads[c], anchor=anchor, command=lambda k=key: self.sort_by(k))
            self.tree.column(c, width=w, anchor=anchor, stretch=(c == "#0"))
        sb = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True, padx=(6, 0)); sb.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", self.open_selected)
        self.tree.bind("<Return>", self.open_selected)
        self.tree.bind("<Button-3>", self.context_menu)
        self.tree.bind("<Button-2>", self.middle_click)
        self.tree.bind("<<TreeviewSelect>>", lambda e: (self.update_status(), self.show_preview()))
        self.tree.bind("<ButtonPress-1>", self.drag_start, add="+")
        self.tree.bind("<B1-Motion>", self.drag_move, add="+")
        self.tree.bind("<ButtonRelease-1>", self.drag_end, add="+")
        self.empty = tk.Label(mid, text="", bg=GROUND, fg=FAINT, font=UI, justify="center")

        # drop files from Windows Explorer / desktop
        for w in (self.tree, self.nav):
            w.drop_target_register(DND_FILES)
            w.dnd_bind("<<Drop>>", self.os_drop)

        # preview pane
        self.pv = tk.Frame(body, bg=PANE); body.add(self.pv, width=300, minsize=220)
        self.pv_img = tk.Label(self.pv, bg=PANE, fg=FAINT, font=("Segoe UI", 40))
        self.pv_img.pack(pady=(24, 10), padx=16)
        self.pv_title = tk.Label(self.pv, bg=PANE, fg=TEXT, font=("Segoe UI Semibold", 11),
                                 wraplength=200, justify="center")
        self.pv_title.pack(padx=16)
        self.pv_meta = tk.Label(self.pv, bg=PANE, fg=DIM, font=("Segoe UI", 9), justify="left", anchor="w")
        self.pv_meta.pack(padx=16, pady=8, fill="x")
        self.pv_text = tk.Text(self.pv, bg=GROUND, fg=TEXT, relief="flat", font=("Consolas", 9),
                               wrap="word", padx=8, pady=8, highlightthickness=0)
        self.preview_on = True
        self.clear_preview()

        tk.Frame(self, bg=LINE, height=1).pack(fill="x")
        foot = tk.Frame(self, bg=GROUND); foot.pack(fill="x", padx=10, pady=4)
        self.status = tk.Label(foot, text="", bg=GROUND, fg=DIM, font=("Segoe UI", 9), anchor="w")
        self.status.pack(side="left")
        self.task = tk.Label(foot, text="", bg=GROUND, fg=DIM, font=("Segoe UI", 9)); self.task.pack(side="right")
        self.bar = ttk.Progressbar(foot, mode="indeterminate", length=160, style="A.Horizontal.TProgressbar")
        self.menu = tk.Menu(self, tearoff=0, bg=PANE, fg=TEXT, activebackground=MOSS,
                            activeforeground=TEXT, bd=0, font=UI)
        self.tabs.append(dict(loc="home", path="", back=[], fwd=[]))
        self.navigate("home", "", record=False)

    # ---------- tabs
    def save_tab(self):
        self.tabs[self.cur].update(loc=self.loc, path=self.path, back=self.back_stack, fwd=self.fwd_stack)

    def load_tab(self, i):
        self.cur = i; t = self.tabs[i]
        self.back_stack, self.fwd_stack = t["back"], t["fwd"]
        self.navigate(t["loc"], t["path"], record=False)

    def switch_tab(self, i):
        if i != self.cur and 0 <= i < len(self.tabs):
            self.save_tab(); self.load_tab(i)

    def new_tab(self, loc="home", path=""):
        self.save_tab()
        self.tabs.append(dict(loc=loc, path=path, back=[], fwd=[]))
        self.load_tab(len(self.tabs) - 1)

    def close_tab(self, i):
        if len(self.tabs) == 1: return self.destroy()
        self.save_tab(); self.tabs.pop(i)
        self.load_tab(self.cur - 1 if i < self.cur else min(self.cur, len(self.tabs) - 1))

    def tab_title(self, t):
        if t["loc"] == "pc" and len(t["path"].rstrip("\\")) <= 2: return drive_label(t["path"])
        return self.display_path(t["loc"], t["path"]).rsplit("\\", 1)[-1] or t["path"]

    def draw_tabs(self):
        for w in self.tabbar.winfo_children(): w.destroy()
        for i, t in enumerate(self.tabs):
            on = i == self.cur
            bg = GROUND if on else TABBAR
            f = tk.Frame(self.tabbar, bg=bg, padx=4); f.pack(side="left", padx=(6 if i == 0 else 1, 0), pady=(6, 0))
            ic = "📱" if t["loc"] == "phone" else "🖥" if t["loc"] == "home" else "📁"
            lab = tk.Label(f, text=f"{ic}  {self.tab_title(t)[:26]}", bg=bg, fg=TEXT if on else DIM,
                           font=("Segoe UI Semibold" if on else "Segoe UI", 9), padx=8, pady=6, width=22, anchor="w")
            lab.pack(side="left")
            x = tk.Label(f, text="✕", bg=bg, fg=FAINT, font=("Segoe UI", 9), padx=4, cursor="hand2")
            x.pack(side="left")
            x.bind("<Button-1>", lambda e, i=i: self.close_tab(i))
            for w in (f, lab):
                w.tab_index = i
                w.bind("<Button-1>", lambda e, i=i: self.switch_tab(i))
                w.bind("<Button-2>", lambda e, i=i: self.close_tab(i))
                w.drop_target_register(DND_FILES); w.dnd_bind("<<Drop>>", self.os_drop)
        plus = tk.Label(self.tabbar, text="＋", bg=TABBAR, fg=DIM, font=("Segoe UI", 11), padx=10, cursor="hand2")
        plus.pack(side="left", pady=(6, 0))
        plus.bind("<Button-1>", lambda e: self.new_tab())

    def middle_click(self, e):  # middle-click a folder: open it in a new tab
        it = self.tree.identify_row(e.y)
        if it in self.targets: return self.new_tab(*self.targets[it])
        r = self.row(it) if it else None
        if r and r[1]: self.new_tab(self.loc, join(self.loc, self.path, r[0]))

    # ---------- address bar
    def crumb_parts(self):
        parts = [("This PC", "home", "")]
        if self.loc == "pc":
            drive, rest = os.path.splitdrive(self.path)
            acc = drive + "\\"; parts.append((drive_label(acc), "pc", acc))
            for seg in [s for s in rest.split("\\") if s]:
                acc = os.path.join(acc, seg); parts.append((seg, "pc", acc))
        elif self.loc == "phone":
            acc = PHONE_ROOT; parts.append((self.phone_name, "phone", acc))
            for seg in [s for s in self.path[len(PHONE_ROOT):].split("/") if s]:
                acc += "/" + seg; parts.append((seg, "phone", acc))
        return parts

    def show_crumbs(self):
        self.addr.pack_forget(); self.crumbs.pack(fill="both", expand=True)
        for w in self.crumbs.winfo_children(): w.destroy()
        for i, (label, loc, path) in enumerate(self.crumb_parts()):
            if i: tk.Label(self.crumbs, text="›", bg=ADDR, fg=FAINT, font=UI).pack(side="left")
            b = tk.Label(self.crumbs, text=label, bg=ADDR, fg=TEXT, font=UI, padx=6, pady=5, cursor="hand2")
            b.pack(side="left")
            b.bind("<Button-1>", lambda e, l=loc, p=path: self.navigate(l, p))
            b.bind("<Enter>", lambda e, b=b: b.config(bg=RAISED))
            b.bind("<Leave>", lambda e, b=b: b.config(bg=ADDR))

    def edit_address(self):
        self.crumbs.pack_forget(); self.addr.pack(fill="both", expand=True, ipady=5)
        self.addr.delete(0, "end"); self.addr.insert(0, self.display_path(self.loc, self.path))
        self.addr.focus_set(); self.addr.select_range(0, "end")

    # ---------- expandable navigation pane
    def nav_add(self, parent_item, text, loc, path):
        it = self.nav.insert(parent_item, "end", text=text, values=(loc, path))
        self.nav.insert(it, "end", text="…", values=("dummy", ""))   # gives it an expand arrow
        return it

    def nav_expand(self, _=None):
        it = self.nav.focus()
        kids = self.nav.get_children(it)
        if len(kids) != 1 or self.nav.item(kids[0], "values")[0] != "dummy": return
        loc, path = self.nav.item(it, "values")
        self.nav.delete(kids[0])
        if loc == "phone" and not self.phone_ok: return
        try:
            subs = sorted((r[0] for r in list_dir(loc, path) if r[1] and not r[0].startswith(".")), key=str.lower)
        except OSError:
            return
        for name in subs:
            self.nav_add(it, "📁  " + name, loc, join(loc, path, name))

    def bind_keys(self):
        t = self.tree
        t.bind("<Control-c>", lambda e: self.copy()); t.bind("<Control-x>", lambda e: self.cut())
        t.bind("<Control-v>", lambda e: self.paste()); t.bind("<Delete>", lambda e: self.delete())
        t.bind("<F2>", lambda e: self.rename()); t.bind("<BackSpace>", lambda e: self.go_up())
        t.bind("<Control-a>", lambda e: t.selection_set(t.get_children()))
        self.bind("<F5>", lambda e: self.refresh())
        self.bind("<Alt-Left>", lambda e: self.go_back()); self.bind("<Alt-Right>", lambda e: self.go_fwd())
        self.bind("<Alt-Up>", lambda e: self.go_up()); self.bind("<Alt-p>", lambda e: self.toggle_preview())
        self.bind("<Alt-Return>", lambda e: self.properties())
        self.bind("<Control-Shift-N>", lambda e: self.new_folder())
        self.bind("<Control-l>", lambda e: self.edit_address())
        self.bind("<Control-t>", lambda e: self.new_tab())
        self.bind("<Control-w>", lambda e: self.close_tab(self.cur))
        self.bind("<Control-Tab>", lambda e: (self.switch_tab((self.cur + 1) % len(self.tabs)), "break")[1])

    @staticmethod
    def drives():
        return [f"{d}:\\" for d in "CDEFGHIJKLMNOPQRSTUVWXYZ" if os.path.exists(f"{d}:\\")]

    # ---------- phone status
    def check_phone(self):
        code, out = adb("devices")
        devs = [l for l in out.splitlines()[1:] if l.strip() and not l.startswith("*")]
        was = self.phone_ok
        if not devs:
            self.phone_ok, txt, col = False, "● Phone not connected", WAIT
        elif "unauthorized" in devs[0]:
            self.phone_ok, txt, col = False, "● Tap Allow on your phone", WAIT
        else:
            _, mk = sh("getprop ro.product.manufacturer"); _, md = sh("getprop ro.product.model")
            self.phone_name = f"{mk.title()} {md}".strip()
            self.phone_ok, txt, col = True, f"● {self.phone_name} connected", DONE
        self.phone_pill.config(text=txt, fg=col)
        self.nav.item(self.nav_phone, text="📱  " + (self.phone_name if self.phone_ok else "Phone (not connected)"))
        if was != self.phone_ok and self.loc in ("home", "phone"):
            self.refresh()
        self.after(4000, self.check_phone)   # keep watching for plug / unplug

    # ---------- navigation
    def display_path(self, loc, path):
        if loc == "home": return "This PC"
        if loc == "phone":
            rest = path[len(PHONE_ROOT):].strip("/")
            return f"This PC\\{self.phone_name}" + ("\\" + rest.replace("/", "\\") if rest else "")
        return path

    def navigate(self, loc, path, record=True):
        if record and (loc, path) != (self.loc, self.path):
            self.back_stack.append((self.loc, self.path)); self.fwd_stack.clear()
        self.loc, self.path = loc, path
        self.save_tab(); self.draw_tabs(); self.show_crumbs()
        self.title(f"{self.tab_title(self.tabs[self.cur])} - Phone Transfer")
        self.refresh()

    def refresh(self):
        self.empty.place_forget()
        home = self.loc == "home"
        for c in ("modified", "type", "size"):
            self.tree.heading(c, text={"modified": "" if home else "Date modified", "type": "Type",
                                       "size": "Free space" if home else "Size"}[c])
        if home: return self.render_home()
        if self.loc == "phone" and not self.phone_ok:
            self.rows = []
            return self.render("Your phone isn't connected.\n\nPlug in the USB-C cable with USB debugging on\n"
                               "and tap Allow on the phone. It will show up here by itself.")
        try:
            self.rows = list_dir(self.loc, self.path); self.render()
        except OSError as e:
            self.rows = []; self.render(f"Can't open this folder.\n\n{e}")

    def render_home(self):
        """Explorer's 'This PC' page: user folders, drives, and the phone as a device."""
        self.tree.delete(*self.tree.get_children()); self.targets = {}; self.rows = []
        def add(iid, text, typ, extra, loc, path, tag=()):
            self.tree.insert("", "end", iid=iid, text=text, values=("", typ, extra), tags=tag)
            self.targets[iid] = (loc, path)
        for name in ("Desktop", "Downloads", "Documents", "Pictures", "Music", "Videos"):
            p = os.path.join(HOME, name)
            if os.path.isdir(p): add("f:" + name, "📁  " + name, "System folder", "", "pc", p)
        for d in self.drives():
            try:
                u = shutil.disk_usage(d); extra = f"{human(u.free)} free of {human(u.total)}"
            except OSError:
                extra = ""
            add("d:" + d, f"💽  {drive_label(d)}", "Local Disk", extra, "pc", d)
        if self.phone_ok:
            code, out = sh(f"df -k {PHONE_ROOT}")
            extra = ""
            try:
                parts = out.splitlines()[-1].split(); total, free = int(parts[1]) * 1024, int(parts[3]) * 1024
                extra = f"{human(free)} free of {human(total)}"
            except (IndexError, ValueError):
                pass
            add("p:phone", f"📱  {self.phone_name}", "Mobile device (USB)", extra, "phone", PHONE_ROOT)
        else:
            add("p:phone", "📱  Phone (not connected)", "Mobile device", "Plug in with USB-C", "phone", PHONE_ROOT)
        self.update_status(); self.clear_preview()

    def render(self, empty_text=None):
        self.tree.delete(*self.tree.get_children()); self.targets = {}
        flt = self.search.get().lower()
        flt = "" if flt == "search" else flt
        key = {"name": lambda r: r[0].lower(), "modified": lambda r: r[3],
               "type": lambda r: ftype(r[0], r[1]), "size": lambda r: r[2]}[self.sort_col]
        rows = sorted((r for r in self.rows if flt in r[0].lower() and not r[0].startswith(".")),
                      key=key, reverse=self.sort_rev)
        rows.sort(key=lambda r: not r[1])  # folders first
        for name, is_dir, size, mtime in rows:
            self.tree.insert("", "end", iid=name, text=f"{icon(name, is_dir)}  {name}",
                             values=(time.strftime("%d-%m-%Y %H:%M", time.localtime(mtime)),
                                     ftype(name, is_dir), "" if is_dir else human(size)))
        if empty_text or not rows:
            self.empty.config(text=empty_text or ("No items match your search." if flt else "This folder is empty."))
            self.empty.place(relx=.5, rely=.4, anchor="center")
        self.update_status(); self.clear_preview()

    def sort_by(self, col):
        if self.loc == "home": return
        self.sort_rev = not self.sort_rev if self.sort_col == col else False
        self.sort_col = col; self.render()

    def update_status(self):
        n, sel = len(self.tree.get_children()), self.tree.selection()
        s = f"{n} items"
        if sel:
            size = sum(r[2] for r in self.rows if r[0] in sel and not r[1])
            s += f"    {len(sel)} item{'s' if len(sel) > 1 else ''} selected" + (f"  {human(size)}" if size else "")
        if self.clip:
            s += f"    |  {len(self.clip[2])} on clipboard ({self.clip[0]})"
        self.status.config(text=s)

    def nav_go(self, _=None):
        sel = self.nav.selection()
        if sel and not self.drag:
            self.navigate(*self.nav.item(sel[0], "values"))

    def addr_go(self, _=None):
        t = self.addr.get().strip().rstrip("\\")
        low = t.lower()
        for prefix in (f"this pc\\{self.phone_name.lower()}", "this pc\\phone", "phone"):
            if low.startswith(prefix):
                rest = t[len(prefix):].strip("\\/").replace("\\", "/")
                return self.navigate("phone", PHONE_ROOT + ("/" + rest if rest else ""))
        if low in ("this pc", ""):
            self.navigate("home", "")
        elif os.path.isdir(t if len(t) > 2 else t + "\\"):
            self.navigate("pc", os.path.abspath(t if len(t) > 2 else t + "\\"))
        else:
            messagebox.showerror("Phone Transfer", f"Can't find '{t}'. Check the spelling and try again.")
        self.tree.focus_set()

    def go_back(self):
        if self.back_stack:
            self.fwd_stack.append((self.loc, self.path)); self.navigate(*self.back_stack.pop(), record=False)

    def go_fwd(self):
        if self.fwd_stack:
            self.back_stack.append((self.loc, self.path)); self.navigate(*self.fwd_stack.pop(), record=False)

    def go_up(self):
        p = parent(self.loc, self.path)
        if p: self.navigate(*p)

    def row(self, name):
        return next((r for r in self.rows if r[0] == name), None)

    def open_selected(self, _=None):
        sel = self.tree.selection()
        if not sel: return
        if sel[0] in self.targets: return self.navigate(*self.targets[sel[0]])
        r = self.row(sel[0])
        if not r: return
        full = join(self.loc, self.path, r[0])
        if r[1]:
            self.navigate(self.loc, full)
        elif self.loc == "pc":
            os.startfile(full)
        else:  # phone file: copy to the PC cache, open with the default app
            box = {}
            self.run_task(f"Opening {r[0]}", [lambda: box.setdefault("p", phone_local_copy(full, r[3]))],
                          after=lambda: os.startfile(box["p"]), quiet=True)

    # ---------- preview pane
    def toggle_preview(self):
        if self.preview_on: self.body.forget(self.pv)
        else: self.body.add(self.pv, width=300, minsize=220)
        self.preview_on = not self.preview_on

    def clear_preview(self, msg="Select a file to preview its contents."):
        self.preview_token += 1
        self.pv_img.config(image="", text="👁"); self.preview_img = None
        self.pv_title.config(text=msg); self.pv_meta.config(text=""); self.pv_text.pack_forget()

    def show_preview(self):
        sel = self.tree.selection()
        if not self.preview_on or len(sel) != 1 or self.drag: return
        if sel[0] in self.targets:
            vals = self.tree.item(sel[0], "values")
            self.clear_preview(self.tree.item(sel[0], "text").split("  ", 1)[-1])
            self.pv_img.config(text=self.tree.item(sel[0], "text").split("  ", 1)[0])
            return self.pv_meta.config(text=f"{vals[1]}\n{vals[2]}")
        r = self.row(sel[0])
        if not r: return
        name, is_dir, size, mtime = r
        self.clear_preview(name)
        self.pv_img.config(text=icon(name, is_dir))
        self.pv_meta.config(text=f"Type:  {ftype(name, is_dir)}\n" + ("" if is_dir else f"Size:  {human(size)}\n")
                            + f"Modified:  {time.strftime('%d %b %Y, %H:%M', time.localtime(mtime))}")
        e = ext_of(name)
        if is_dir or not (e in IMAGE_EXT or e in TEXT_EXT) or size > 40 * 1024 * 1024: return
        if e in TEXT_EXT and size > 2 * 1024 * 1024: return
        token, full, loc = self.preview_token, join(self.loc, self.path, name), self.loc
        self.pv_text.pack_forget()
        if loc == "phone": self.pv_meta.config(text=self.pv_meta.cget("text") + "\n\nLoading preview…")

        def load():
            try:
                local = full if loc == "pc" else phone_local_copy(full, mtime)
                if e in IMAGE_EXT:
                    im = Image.open(local); w, h = im.size; im.thumbnail((270, 270))
                    im.info["dims"] = f"{w} x {h}"; data = ("img", im)
                else:
                    with open(local, "r", encoding="utf-8", errors="replace") as f: data = ("txt", f.read(6000))
            except Exception as ex:
                data = ("err", str(ex))
            self.after(0, lambda: self.apply_preview(token, data))
        threading.Thread(target=load, daemon=True).start()

    def apply_preview(self, token, data):
        if token != self.preview_token: return   # selection changed meanwhile
        meta = self.pv_meta.cget("text").replace("\n\nLoading preview…", "")
        self.pv_meta.config(text=meta)
        kind, val = data
        if kind == "img":
            self.preview_img = ImageTk.PhotoImage(val)
            self.pv_img.config(image=self.preview_img, text="")
            self.pv_meta.config(text=meta + f"\nDimensions:  {val.info['dims']}")
        elif kind == "txt":
            self.pv_text.config(state="normal"); self.pv_text.delete("1.0", "end")
            self.pv_text.insert("1.0", val); self.pv_text.config(state="disabled")
            self.pv_text.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        else:
            self.pv_meta.config(text=meta + "\n\nNo preview available.")

    # ---------- drag and drop
    def drag_start(self, e):
        row = self.tree.identify_row(e.y)
        self.press = (e.x, e.y, row, self.tree.selection())
        self.drag = None

    def drag_move(self, e):
        if not getattr(self, "press", None) or self.loc == "home": return
        x, y, row, prev_sel = self.press
        if not row: return
        if not self.drag:
            if abs(e.x - x) + abs(e.y - y) < 8: return
            names = prev_sel if row in prev_sel else (row,)
            self.tree.selection_set(names)
            self.drag = (self.loc, [join(self.loc, self.path, n) for n in names])
            self.tree.config(cursor="hand2"); self.nav.config(cursor="hand2")
            self.ghost = tk.Toplevel(self); self.ghost.overrideredirect(True)
            self.ghost.attributes("-topmost", True); self.ghost.attributes("-alpha", 0.92)
            self.ghost_lbl = tk.Label(self.ghost, bg=RAISED, fg=TEXT, font=UI, padx=10, pady=6,
                                      highlightthickness=1, highlightbackground=DONE)
            self.ghost_lbl.pack()
        tgt = self.drop_target(e)
        # hovering over another tab for a moment switches to it, like Explorer
        ti = getattr(self.winfo_containing(e.x_root, e.y_root), "tab_index", None)
        if ti != self.hover_tab:
            if self.hover_job: self.after_cancel(self.hover_job)
            self.hover_tab, self.hover_job = ti, None
            if ti is not None and ti != self.cur:
                self.hover_job = self.after(700, lambda i=ti: self.switch_tab(i))
        n = len(self.drag[1])
        what = f"{n} item{'s' if n > 1 else ''}"
        outside = self.winfo_containing(e.x_root, e.y_root) in (None, self.ghost, self.ghost_lbl)
        if tgt:
            msg = f"Copy {what} to  {self.tab_title(dict(loc=tgt[0], path=tgt[1]))}"
        elif outside:
            msg = f"Copy {what} to the Explorer folder / desktop here"
        else:
            msg = f"{what}  -  drop on a folder, a tab, or the left pane"
        self.ghost_lbl.config(text=msg, fg=TEXT if (tgt or outside) else FAINT)
        self.ghost.geometry(f"+{e.x_root + 18}+{e.y_root + 14}")

    def drop_target(self, e):
        w = self.winfo_containing(e.x_root, e.y_root)
        ti = getattr(w, "tab_index", None)
        if ti is not None and ti != self.cur:
            t = self.tabs[ti]
            return (t["loc"], t["path"]) if t["loc"] != "home" else None
        if w is self.nav:
            it = self.nav.identify_row(e.y_root - self.nav.winfo_rooty())
            if it:
                loc, path = self.nav.item(it, "values")
                return (loc, path) if loc != "home" else None
        if w is self.tree:
            it = self.tree.identify_row(e.y_root - self.tree.winfo_rooty())
            r = self.row(it) if it else None
            if r and r[1] and join(self.loc, self.path, r[0]) not in self.drag[1]:
                return (self.loc, join(self.loc, self.path, r[0]))
        return None

    def drag_end(self, e):
        self.press = None
        if self.hover_job: self.after_cancel(self.hover_job)
        self.hover_job = self.hover_tab = None
        if not self.drag: return
        tgt = self.drop_target(e)
        src_loc, paths = self.drag
        self.tree.config(cursor=""); self.nav.config(cursor=""); self.task.config(text="")
        self.ghost.destroy()
        self.after(10, lambda: setattr(self, "drag", None))
        if not tgt and self.winfo_containing(e.x_root, e.y_root) is None:
            folder = explorer_folder_at(e.x_root, e.y_root)
            if folder: tgt = ("pc", folder)
            else: return self.toast("Drop onto an open File Explorer window or the desktop to copy there.", WAIT)
        if tgt:
            if tgt[0] == "phone" and not self.phone_ok:
                return messagebox.showinfo("Phone", "Connect your phone first.")
            self.transfer("copy", src_loc, paths, *tgt)

    def os_drop(self, e):
        """Files dragged in from Windows Explorer or the desktop."""
        paths = [p for p in self.tk.splitlist(e.data) if os.path.exists(p)]
        if not paths: return
        dst = None
        ti = getattr(e.widget, "tab_index", None)
        if ti is not None:
            dst = (self.tabs[ti]["loc"], self.tabs[ti]["path"]) if ti != self.cur else (self.loc, self.path)
        elif e.widget is self.nav:
            it = self.nav.identify_row(e.y_root - self.nav.winfo_rooty())
            if it: dst = tuple(self.nav.item(it, "values"))
        else:
            it = self.tree.identify_row(e.y_root - self.tree.winfo_rooty())
            r = self.row(it) if it else None
            dst = (self.loc, join(self.loc, self.path, r[0])) if r and r[1] else (self.loc, self.path)
        if not dst or dst[0] == "home":
            return self.task.config(text="Open a folder first, then drop files into it.", fg=WAIT)
        if dst[0] == "phone" and not self.phone_ok:
            return messagebox.showinfo("Phone", "Connect your phone first.")
        self.transfer("copy", "pc", paths, *dst)
        return e.action

    # ---------- file operations
    def selected_paths(self):
        if self.loc == "home": return []
        return [join(self.loc, self.path, n) for n in self.tree.selection()]

    def copy(self, mode="copy"):
        paths = self.selected_paths()
        if paths:
            self.clip = (mode, self.loc, paths); self.update_status()
            self.task.config(text=f"{'Cut' if mode == 'cut' else 'Copied'} {len(paths)} item(s). "
                                  f"Open a folder and press Ctrl+V.", fg=DIM)

    def cut(self):
        self.copy("cut")

    def paste(self):
        if self.loc == "home":
            return self.task.config(text="Open a folder first, then paste.", fg=WAIT)
        if not self.clip:
            return self.task.config(text="Nothing to paste. Select items and press Ctrl+C first.", fg=WAIT)
        mode, src_loc, paths = self.clip
        if mode == "cut": self.clip = None
        self.transfer(mode, src_loc, paths, self.loc, self.path)

    def transfer(self, mode, src_loc, paths, dst_loc, dst):
        known = {join(self.loc, self.path, r[0]): r for r in self.rows}
        sizes = []
        for p in paths:
            r = known.get(p)
            if r and not r[1]: sizes.append(r[2])
            elif src_loc == "pc" and os.path.isfile(p): sizes.append(os.path.getsize(p))
            else: sizes.append(lambda p=p: measure(src_loc, p))   # folder: measured before copying starts
        jobs = []
        for p in paths:
            def job(p=p):
                copy_item(src_loc, p, dst_loc, dst)
                if mode == "cut": delete_item(src_loc, p)
            jobs.append(job)
        def partial(i):   # bytes that have arrived so far for item i
            return measure(dst_loc, join(dst_loc, dst, base(src_loc, paths[i])))
        n = len(paths); what = f"{n} item{'s' if n > 1 else ''}"
        title = self.tab_title(dict(loc=dst_loc, path=dst))
        up = parent(src_loc, paths[0])
        src_title = self.tab_title(dict(loc=up[0], path=up[1])) if up else "?"
        verb = "Moving" if mode == "cut" else "Copying"
        self.run_task(f"{verb} {what} from {src_title} to {title}", jobs, names=[base(src_loc, p) for p in paths],
                      sizes=sizes, partial=partial,
                      done_text=f"{'Moved' if mode == 'cut' else 'Copied'} {what} to {title}")

    def toast(self, text, color=DONE, ms=6000):
        """Big, obvious message at the bottom of the window."""
        if getattr(self, "_toast", None) and self._toast.winfo_exists(): self._toast.destroy()
        t = self._toast = tk.Label(self, text=text, bg=RAISED, fg=color, font=("Segoe UI Semibold", 10),
                                   padx=18, pady=10, highlightthickness=1, highlightbackground=color)
        t.place(relx=.5, rely=1.0, y=-40, anchor="s")
        self.after(ms, lambda: t.winfo_exists() and t.destroy())

    def delete(self):
        paths = self.selected_paths()
        if not paths: return
        where = "your phone" if self.loc == "phone" else "your PC"
        what = f"'{self.tree.selection()[0]}'" if len(paths) == 1 else f"these {len(paths)} items"
        if messagebox.askyesno("Delete", f"Permanently delete {what} from {where}?\n\nThis can't be undone.",
                               icon="warning"):
            loc = self.loc
            self.run_task(f"Deleting {len(paths)} item(s)", [lambda p=p: delete_item(loc, p) for p in paths])

    def rename(self):
        sel = self.tree.selection()
        if len(sel) != 1 or self.loc == "home": return
        old = sel[0]
        new = simpledialog.askstring("Rename", "New name:", initialvalue=old, parent=self)
        if not new or new == old: return
        try:
            if self.loc == "pc":
                os.rename(join("pc", self.path, old), join("pc", self.path, new))
            else:
                code, out = sh(f"mv {q(join('phone', self.path, old))} {q(join('phone', self.path, new))}")
                if code: raise OSError(out)
        except OSError as e:
            messagebox.showerror("Rename", str(e))
        self.refresh()

    def new_folder(self):
        if self.loc == "home": return
        name = simpledialog.askstring("New folder", "Folder name:", initialvalue="New folder", parent=self)
        if not name: return
        try:
            if self.loc == "pc":
                os.makedirs(join("pc", self.path, name))
            else:
                code, out = sh(f"mkdir -p {q(join('phone', self.path, name))}")
                if code: raise OSError(out)
        except OSError as e:
            messagebox.showerror("New folder", str(e))
        self.refresh()

    def context_menu(self, e):
        row = self.tree.identify_row(e.y)
        if row and row not in self.tree.selection(): self.tree.selection_set(row)
        m = self.menu; m.delete(0, "end")
        if row:
            m.add_command(label="Open", command=self.open_selected)
            r = self.row(row)
            if row in self.targets or (r and r[1]):
                m.add_command(label="Open in new tab", command=lambda: self.middle_click(e))
        if self.loc != "home":
            if row:
                m.add_separator()
                m.add_command(label="Cut          Ctrl+X", command=self.cut)
                m.add_command(label="Copy        Ctrl+C", command=self.copy)
            m.add_command(label="Paste        Ctrl+V", command=self.paste, state="normal" if self.clip else "disabled")
            if row:
                m.add_separator()
                m.add_command(label="Rename      F2", command=self.rename)
                m.add_command(label="Delete       Del", command=self.delete)
            m.add_separator()
            m.add_command(label="New folder", command=self.new_folder)
        m.add_command(label="Refresh      F5", command=self.refresh)
        m.add_separator()
        m.add_command(label="Properties   Alt+Enter", command=self.properties)
        m.tk_popup(e.x_root, e.y_root)

    # ---------- properties
    def properties(self):
        """Explorer-style Properties: counts files/folders and adds up sizes (live for big folders)."""
        sel = self.tree.selection()
        if sel and sel[0] in self.targets:              # a drive or the phone on the This PC page
            return self.disk_properties(*self.targets[sel[0]], self.tree.item(sel[0], "text").split("  ", 1)[-1])
        if self.loc == "home": return
        if sel:
            items = [(n, self.row(n)) for n in sel]
            items = [(n, r) for n, r in items if r]
        else:                                            # nothing selected: the folder you're in
            items = [(self.tab_title(dict(loc=self.loc, path=self.path)), None)]
        loc = self.loc
        paths = [join(loc, self.path, n) if r else self.path for n, r in items]

        dlg = tk.Toplevel(self); dlg.configure(bg=GROUND); dlg.transient(self); dlg.resizable(False, False)
        one = len(items) == 1
        name = items[0][0] if one else f"{len(items)} items"
        dlg.title(f"{name} Properties")
        self.update_idletasks()
        dlg.geometry(f"420x330+{self.winfo_rootx() + self.winfo_width() // 2 - 210}+{self.winfo_rooty() + 90}")
        r0 = items[0][1]
        is_dir = (r0 is None) or r0[1]
        head = tk.Frame(dlg, bg=GROUND); head.pack(fill="x", padx=20, pady=(20, 10))
        tk.Label(head, image=ICONS["📁" if (is_dir or not one) else icon(name, False)], bg=GROUND).pack(side="left")
        tk.Label(head, text=name, bg=GROUND, fg=TEXT, font=("Segoe UI Semibold", 11), anchor="w",
                 wraplength=330, justify="left").pack(side="left", padx=10)
        tk.Frame(dlg, bg=LINE, height=1).pack(fill="x", padx=20, pady=6)

        grid = tk.Frame(dlg, bg=GROUND); grid.pack(fill="x", padx=20)
        vals = {}
        def row(label, value="", key=None):
            rr = grid.grid_size()[1]
            tk.Label(grid, text=label, bg=GROUND, fg=DIM, font=UI, anchor="w", width=13).grid(row=rr, column=0, sticky="nw", pady=3)
            v = tk.Label(grid, text=value, bg=GROUND, fg=TEXT, font=UI, anchor="w", justify="left", wraplength=270)
            v.grid(row=rr, column=1, sticky="w", pady=3)
            if key: vals[key] = v
        types = {ftype(n, r[1]) for n, r in items if r} or {"File folder"}
        row("Type:", types.pop() if len(types) == 1 else "Multiple types")
        row("Location:", self.display_path(*(parent(loc, self.path) or ("home", ""))) if not sel
            else self.display_path(loc, self.path))
        row("Size:", "Calculating...", "size")
        if is_dir or not one: row("Contains:", "Calculating...", "contains")
        if one and r0:
            row("Modified:", time.strftime("%d %B %Y, %H:%M:%S", time.localtime(r0[3])))
        row("On:", f"{self.phone_name} (USB)" if loc == "phone" else drive_label(os.path.splitdrive(self.path)[0] + "\\"))
        tk.Frame(dlg, bg=LINE, height=1).pack(fill="x", padx=20, pady=10)
        ok = tk.Label(dlg, text="OK", bg=RAISED, fg=TEXT, font=UI, padx=22, pady=4, cursor="hand2")
        ok.pack(side="right", padx=20, pady=(0, 16))
        st = dict(files=0, dirs=0, bytes=0, done=False, stop=False)
        ok.bind("<Button-1>", lambda e: dlg.destroy())
        dlg.bind("<Escape>", lambda e: dlg.destroy()); dlg.bind("<Return>", lambda e: dlg.destroy())
        dlg.protocol("WM_DELETE_WINDOW", dlg.destroy)
        dlg.bind("<Destroy>", lambda e: st.update(stop=True))
        self.props_dlg, self.props_state = dlg, st

        def count():
            for p, (n, r) in zip(paths, items):
                if st["stop"]: return
                if r and not r[1]:
                    st["files"] += 1; st["bytes"] += r[2]; continue
                if loc == "pc":
                    for root, dirs, files in os.walk(p):
                        if st["stop"]: return
                        st["dirs"] += len(dirs)
                        for f in files:
                            try: st["bytes"] += os.path.getsize(os.path.join(root, f)); st["files"] += 1
                            except OSError: pass
                else:
                    _, out = sh(f"find {q(p)} -mindepth 1 -type d 2>/dev/null | wc -l")
                    try: st["dirs"] += int(out.split()[0])
                    except (IndexError, ValueError): pass
                    _, out = sh(f"find {q(p)} -type f -exec stat -c %s {{}} + 2>/dev/null")
                    for ln in out.splitlines():
                        if ln.strip().isdigit(): st["files"] += 1; st["bytes"] += int(ln)
            st["done"] = True

        def tick():
            if not dlg.winfo_exists(): return
            b = st["bytes"]
            vals["size"].config(text=f"{human(b)} ({b:,} bytes)" + ("" if st["done"] else "   ..."))
            if "contains" in vals:
                vals["contains"].config(text=f"{st['files']:,} Files, {st['dirs']:,} Folders"
                                             + ("" if st["done"] else "   ..."))
            if not st["done"]: dlg.after(250, tick)
        threading.Thread(target=count, daemon=True).start(); tick()

    def disk_properties(self, loc, path, label):
        if loc == "phone" and not self.phone_ok:
            return self.toast("Connect your phone first.", WAIT)
        if loc == "pc":
            u = shutil.disk_usage(path); total, used, free = u.total, u.used, u.free
        else:
            _, out = sh(f"df -k {PHONE_ROOT}")
            try:
                parts = out.splitlines()[-1].split()
                total, used, free = (int(parts[i]) * 1024 for i in (1, 2, 3))
            except (IndexError, ValueError):
                return self.toast("Couldn't read the phone's storage.", WAIT)
        dlg = tk.Toplevel(self); dlg.configure(bg=GROUND); dlg.transient(self); dlg.resizable(False, False)
        dlg.title(f"{label} Properties")
        self.update_idletasks()
        dlg.geometry(f"400x330+{self.winfo_rootx() + self.winfo_width() // 2 - 200}+{self.winfo_rooty() + 100}")
        head = tk.Frame(dlg, bg=GROUND); head.pack(fill="x", padx=20, pady=(20, 10))
        tk.Label(head, image=ICONS["📱" if loc == "phone" else "💽"], bg=GROUND).pack(side="left")
        tk.Label(head, text=label, bg=GROUND, fg=TEXT, font=("Segoe UI Semibold", 11)).pack(side="left", padx=10)
        tk.Label(dlg, text="Mobile device (USB)" if loc == "phone" else "Local Disk", bg=GROUND, fg=DIM,
                 font=UI, anchor="w").pack(fill="x", padx=20)
        tk.Frame(dlg, bg=LINE, height=1).pack(fill="x", padx=20, pady=10)
        grid = tk.Frame(dlg, bg=GROUND); grid.pack(fill="x", padx=20)
        for i, (lab, val, col) in enumerate((("Used space:", used, "#4f8fd6"), ("Free space:", free, "#9d9d9d"),
                                             ("Capacity:", total, None))):
            tk.Label(grid, text="■" if col else "", bg=GROUND, fg=col or GROUND, font=UI).grid(row=i, column=0)
            tk.Label(grid, text=lab, bg=GROUND, fg=DIM, font=UI, anchor="w", width=12).grid(row=i, column=1, sticky="w", pady=3)
            tk.Label(grid, text=f"{val:,} bytes", bg=GROUND, fg=TEXT, font=UI, anchor="e", width=20).grid(row=i, column=2, sticky="e")
            tk.Label(grid, text=human(val), bg=GROUND, fg=TEXT, font=UI, anchor="e", width=10).grid(row=i, column=3, sticky="e")
        pb = ttk.Progressbar(dlg, maximum=total or 1, value=used, style="Disk.Horizontal.TProgressbar")
        pb.pack(fill="x", padx=20, pady=(14, 4))
        tk.Label(dlg, text=f"{used / total * 100:.0f}% full" if total else "", bg=GROUND, fg=DIM, font=UI).pack()
        ok = tk.Label(dlg, text="OK", bg=RAISED, fg=TEXT, font=UI, padx=22, pady=4, cursor="hand2")
        ok.pack(side="right", padx=20, pady=12)
        ok.bind("<Button-1>", lambda e: dlg.destroy()); dlg.bind("<Escape>", lambda e: dlg.destroy())

    def run_task(self, label, jobs, names=None, after=None, quiet=False, sizes=None, partial=None, done_text=None):
        if self.busy:
            return self.toast("Wait for the current copy to finish.", WAIT)
        self.busy = True
        st = dict(i=0, done=0, cur=0, cancel=False, errs=[], finished=False, t0=time.time(),
                  total=0, measuring=bool(sizes and any(callable(x) for x in sizes)))
        dlg = None
        if quiet:
            self.bar.pack(side="right", padx=8); self.bar.start(12)
        else:   # Explorer-style copy window
            dlg = self.copy_dlg = tk.Toplevel(self); dlg.title("Copying"); dlg.configure(bg=GROUND)
            dlg.transient(self); dlg.resizable(False, False)
            self.update_idletasks()
            dlg.geometry(f"480x200+{self.winfo_rootx() + self.winfo_width() // 2 - 240}+{self.winfo_rooty() + 160}")
            tk.Label(dlg, text=label, bg=GROUND, fg=TEXT, font=("Segoe UI Semibold", 10), wraplength=440,
                     justify="left", anchor="w").pack(fill="x", padx=20, pady=(18, 4))
            pct = tk.Label(dlg, text="0% complete", bg=GROUND, fg=DONE, font=("Segoe UI", 16), anchor="w")
            pct.pack(fill="x", padx=20)
            pb = ttk.Progressbar(dlg, mode="determinate", maximum=1000, style="A.Horizontal.TProgressbar")
            pb.pack(fill="x", padx=20, pady=6)
            info = tk.Label(dlg, text="", bg=GROUND, fg=DIM, font=UI, justify="left", anchor="w")
            info.pack(fill="x", padx=20)
            cancel = tk.Label(dlg, text="Cancel", bg=RAISED, fg=TEXT, font=UI, padx=14, pady=4, cursor="hand2")
            cancel.pack(side="right", padx=20, pady=10)
            cancel.bind("<Button-1>", lambda e: (st.update(cancel=True), cancel.config(text="Stopping after this item...")))
            dlg.protocol("WM_DELETE_WINDOW", lambda: st.update(cancel=True))

            def tick():
                if st["finished"] or not dlg.winfo_exists(): return
                if st["measuring"]:
                    pct.config(text="Calculating size..."); pb.config(mode="indeterminate"); pb.start(12)
                    info.config(text="Working out how much there is to copy")
                    return dlg.after(250, tick)
                if str(pb.cget("mode")) == "indeterminate": pb.stop(); pb.config(mode="determinate")
                i = min(st["i"], len(jobs) - 1)
                total = st["total"]
                done_b = st["done"] + st["cur"]
                frac = done_b / total if total else st["i"] / len(jobs)
                pb["value"] = frac * 1000; pct.config(text=f"{frac * 100:.0f}% complete")
                el = max(time.time() - st["t0"], 0.1)
                speed = f"     {human(done_b / el)}/s" if total and done_b else ""
                nm = names[i] if names else ""
                info.config(text=f"Item {i + 1} of {len(jobs)}:  {nm}\n"
                                 + (f"{human(done_b)} of {human(total)}{speed}" if total else ""))
                dlg.after(250, tick)
            tick()

        def work():
            if sizes:
                for k, x in enumerate(sizes):
                    if callable(x): sizes[k] = x()
                st["total"] = sum(sizes); st["measuring"] = False
            for i, job in enumerate(jobs):
                if st["cancel"]: st["errs"].append("Cancelled before finishing"); break
                st["i"], st["cur"] = i, 0
                base0 = partial(i) if partial else 0          # anything already there with that name
                stop = threading.Event()
                if partial and sizes:
                    def watch(i=i, base0=base0, stop=stop):
                        while not stop.wait(1.0):
                            try: st["cur"] = max(0, min(partial(i) - base0, sizes[i]))
                            except OSError: pass
                    threading.Thread(target=watch, daemon=True).start()
                try: job()
                except Exception as ex: st["errs"].append(f"{names[i] if names else 'item'}: {ex}")
                stop.set(); st["cur"] = 0
                if sizes: st["done"] += sizes[i]
            st["i"] = len(jobs)

            def done():
                st["finished"] = True; self.busy = False
                if quiet: self.bar.stop(); self.bar.pack_forget()
                elif dlg.winfo_exists(): dlg.destroy()
                self.refresh()
                errs = st["errs"]
                if errs:
                    self.toast(f"{len(errs)} of {len(jobs)} didn't finish", WAIT)
                    messagebox.showerror("Some items didn't copy", "\n".join(errs[:15]))
                else:
                    if not quiet: self.toast("✓  " + (done_text or "Done"))
                    if after: after()
            self.after(0, done)
        threading.Thread(target=work, daemon=True).start()

if __name__ == "__main__":
    if not ADB:
        tk.Tk().withdraw()
        messagebox.showerror("adb not found", "Put Android 'platform-tools' next to this script.")
    else:
        Explorer().mainloop()
