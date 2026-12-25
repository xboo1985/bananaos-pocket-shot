#!/usr/bin/env python3
# PocketShot GUI: capture the handheld's two screens over SSH, merge them into
# one PNG and save to Pictures\pocket. Top panel = Video Port1/DSI-2,
# bottom panel = Video Port0/DSI-1.
#
# Speed notes: the handheld SSH channel is slow (~0.14 MB/s), so the device
# compresses each frame with zlib before sending; frames arrive as length-framed
# blobs over a single exec channel. The SSH client is reused between shots.
import os
import sys
import json
import time
import zlib
import threading
import subprocess
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

import paramiko
import numpy as np
from PIL import Image, ImageTk, ImageDraw

REMOTE_SCRIPT = "/tmp/pocket-shot-device-v3.py"
VERSION = "1.1.0"

# Separator band drawn between the top and bottom panels in the merged image.
SEP_PX = 6
SEP_COLOR = (40, 40, 40)
AXIS_COLOR = (230, 230, 230)

DEFAULTS = dict(
    host="192.168.1.58",
    port=22,
    user="root",
    key=os.path.join(os.path.expanduser("~"), ".ssh", "banana_rgds_id_rsa"),
    outdir=os.path.join(os.path.expanduser("~"), "Pictures", "pocket"),
)

# Runs on the handheld. Mounts debugfs itself, reads active DRM framebuffers,
# zlib-compresses pixel data, then emits a JSON header line followed by one
# compressed blob per frame.
DEVICE_SCRIPT = r'''
import ctypes, os, re, mmap, json, zlib, time, sys, subprocess
try:
    if not os.path.ismount("/sys/kernel/debug"):
        subprocess.run(["mount","-t","debugfs","none","/sys/kernel/debug"], check=False)
except Exception:
    pass
d = ctypes.CDLL("libdrm.so.2")
d.drmModeGetFB.restype = ctypes.c_void_p
d.drmModeGetFB.argtypes = [ctypes.c_int, ctypes.c_uint32]
d.drmPrimeHandleToFD.restype = ctypes.c_int
d.drmPrimeHandleToFD.argtypes = [ctypes.c_int, ctypes.c_uint32,
                                 ctypes.c_uint32, ctypes.POINTER(ctypes.c_int)]
def u32(p, o): return ctypes.c_uint32.from_address(p + o).value
def read_state():
    for p in ("/sys/kernel/debug/dri/0/state",
              "/sys/kernel/debug/dri/display-subsystem/state"):
        try: return open(p).read()
        except Exception: pass
    return None
def main():
    t0 = time.time()
    fd = os.open("/dev/dri/card0", os.O_RDWR)
    state = read_state()
    frames, blobs = [], []
    if state is None:
        os.close(fd)
        out = sys.stdout.buffer
        out.write(json.dumps({"error": "debugfs state unavailable"}).encode() + b"\n")
        out.flush(); return
    planes = re.findall(r"plane\[\d+\]:\s*\S+\n\s*crtc=(\S+)\n\s*fb=(\d+)", state)
    active = [(p, int(f)) for p, f in planes if int(f) != 0 and p != "(null)"]
    for port, fb_id in active:
        fb = d.drmModeGetFB(fd, fb_id)
        if not fb: continue
        w = u32(fb, 4); h = u32(fb, 8); pitch = u32(fb, 12)
        bpp = u32(fb, 16); depth = u32(fb, 20); handle = u32(fb, 24)
        pfd = ctypes.c_int(-1)
        r = d.drmPrimeHandleToFD(fd, handle, 0, ctypes.byref(pfd))
        if r != 0 or pfd.value < 0: continue
        size = pitch * h
        mm = mmap.mmap(pfd.value, size, prot=mmap.PROT_READ, flags=mmap.MAP_PRIVATE)
        pix = mm[:size]; mm.close(); os.close(pfd.value)
        tag = "top" if port == "video_port1" else "bottom"
        comp = zlib.compress(pix, 6)
        frames.append({"tag": tag, "w": w, "h": h, "pitch": pitch,
                       "bpp": bpp, "depth": depth, "clen": len(comp)})
        blobs.append(comp)
    os.close(fd)
    out = sys.stdout.buffer
    out.write(json.dumps({"elapsed": round(time.time() - t0, 4),
                          "frames": frames}).encode() + b"\n")
    for b in blobs: out.write(b)
    out.flush()
if __name__ == "__main__":
    main()
'''


def read_exact(f, n):
    chunks, left = [], n
    while left > 0:
        c = f.read(left)
        if not c:
            break
        chunks.append(c)
        left -= len(c)
    return b"".join(chunks)


def decode_frame(fr, pix):
    w, h, pitch, bpp = fr["w"], fr["h"], fr["pitch"], fr["bpp"]
    if bpp == 32:
        arr = np.frombuffer(pix, dtype=np.uint8).reshape(h, pitch // 4, 4)[:, :w, :]
        rgb = arr[..., [2, 1, 0]]  # BGRA -> RGB
    elif bpp == 16:
        arr = np.frombuffer(pix, dtype=np.uint16).reshape(h, pitch // 2)[:, :w]
        r = ((arr >> 11) & 0x1f) << 3
        g = ((arr >> 5) & 0x3f) << 2
        b = (arr & 0x1f) << 3
        rgb = np.stack([r, g, b], axis=-1).astype(np.uint8)
    else:
        raise ValueError(f"unsupported bpp={bpp}")
    return Image.fromarray(rgb, "RGB")


def _active(ssh):
    if ssh is None:
        return False
    t = ssh.get_transport()
    return t is not None and t.is_active()


def ensure_ssh(cfg, ssh):
    if _active(ssh):
        return ssh
    pkey = paramiko.RSAKey.from_private_key_file(cfg["key"])
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(cfg["host"], port=cfg["port"], username=cfg["user"],
                pkey=pkey, timeout=10)
    return ssh


def _hdr(line):
    return line.decode("utf-8", "replace") if isinstance(line, bytes) else line


def capture(cfg, swap, ssh):
    """Capture one shot. Reuses `ssh`; returns (path, image, err, ssh, elapsed)."""
    if not os.path.exists(cfg["key"]):
        raise FileNotFoundError(f"SSH key not found: {cfg['key']}")
    os.makedirs(cfg["outdir"], exist_ok=True)

    t0 = time.perf_counter()
    ssh = ensure_ssh(cfg, ssh)
    sftp = ssh.open_sftp()
    try:
        sftp.stat(REMOTE_SCRIPT)
    except IOError:
        with sftp.open(REMOTE_SCRIPT, "w") as f:
            f.write(DEVICE_SCRIPT)

    _, so, se = ssh.exec_command(f"python3 {REMOTE_SCRIPT}")
    hdr_line = so.readline()
    err = se.read().decode("utf-8", "replace").strip()
    if not hdr_line:
        raise RuntimeError("No response from the handheld" + (f" ({err})" if err else ""))
    meta = json.loads(_hdr(hdr_line))
    if meta.get("error"):
        raise RuntimeError(meta["error"] + (f" ({err})" if err else ""))
    if not meta.get("frames"):
        raise RuntimeError("No active screen" + (f" ({err})" if err else ""))

    tagged = {}
    for fr in meta["frames"]:
        comp = read_exact(so, fr["clen"])
        pix = zlib.decompress(comp)
        tagged[fr["tag"]] = decode_frame(fr, pix)
    sftp.close()

    order = ["top", "bottom"]
    if swap:
        order = ["bottom", "top"]
    imgs = [tagged[t] for t in order if t in tagged]

    n = len(imgs)
    W = max(im.width for im in imgs)
    H = sum(im.height for im in imgs) + SEP_PX * (n - 1)
    merged = Image.new("RGB", (W, H), SEP_COLOR)
    draw = ImageDraw.Draw(merged)
    y = 0
    for i, im in enumerate(imgs):
        merged.paste(im, (0, y))
        y += im.height
        if i < n - 1:
            ax = y + SEP_PX // 2
            draw.line([(0, ax), (W - 1, ax)], fill=AXIS_COLOR, width=1)
            y += SEP_PX

    path = os.path.join(cfg["outdir"], f"pocket-{time.strftime('%Y%m%d-%H%M%S')}.png")
    merged.save(path, "PNG")
    return path, merged, err, ssh, time.perf_counter() - t0


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"PocketShot v{VERSION} 掌机双屏截图")
        self.resizable(False, False)
        self.last_path = None
        self._photo = None
        self.ssh = None
        self.queue = []

        self.cfg = dict(DEFAULTS)

        frm = ttk.Frame(self, padding=10)
        frm.grid(sticky="nsew")

        ttk.Label(frm, text="掌机 IP").grid(row=0, column=0, sticky="e", padx=4, pady=3)
        self.host = ttk.Entry(frm, width=20)
        self.host.insert(0, self.cfg["host"])
        self.host.grid(row=0, column=1, padx=4, pady=3)

        ttk.Label(frm, text="用户").grid(row=0, column=2, sticky="e", padx=4, pady=3)
        self.user = ttk.Entry(frm, width=10)
        self.user.insert(0, self.cfg["user"])
        self.user.grid(row=0, column=3, padx=4, pady=3)

        ttk.Label(frm, text="SSH 密钥").grid(row=1, column=0, sticky="e", padx=4, pady=3)
        self.key = ttk.Entry(frm, width=38)
        self.key.insert(0, self.cfg["key"])
        self.key.grid(row=1, column=1, columnspan=2, sticky="w", padx=4, pady=3)
        ttk.Button(frm, text="浏览…", command=self.browse_key).grid(
            row=1, column=3, padx=4, pady=3)

        ttk.Label(frm, text="保存目录").grid(row=2, column=0, sticky="e", padx=4, pady=3)
        self.outdir = ttk.Entry(frm, width=38)
        self.outdir.insert(0, self.cfg["outdir"])
        self.outdir.grid(row=2, column=1, columnspan=2, sticky="w", padx=4, pady=3)
        ttk.Button(frm, text="浏览…", command=self.browse_outdir).grid(
            row=2, column=3, padx=4, pady=3)

        self.swap = tk.BooleanVar(value=False)
        ttk.Checkbutton(frm, text="上下屏互换", variable=self.swap).grid(
            row=3, column=0, columnspan=2, sticky="w", padx=4, pady=3)

        btns = ttk.Frame(frm)
        btns.grid(row=3, column=2, columnspan=2, sticky="e", padx=4)
        self.btn_shot = ttk.Button(btns, text="截图", command=self.on_capture)
        self.btn_shot.pack(side="left", padx=4)
        self.btn_open = ttk.Button(btns, text="打开文件夹", command=self.open_folder)
        self.btn_open.pack(side="left", padx=4)

        self.preview = ttk.Label(frm, text="（截图后在此预览）", anchor="center",
                                 relief="groove", width=40)
        self.preview.grid(row=4, column=0, columnspan=4, padx=4, pady=6)

        self.status = ttk.Label(frm, text="就绪", foreground="#444")
        self.status.grid(row=5, column=0, columnspan=4, sticky="w", padx=4)

        self.after(150, self.poll)

    def read_cfg(self):
        return dict(
            host=self.host.get().strip(),
            port=DEFAULTS["port"],
            user=self.user.get().strip(),
            key=self.key.get().strip(),
            outdir=self.outdir.get().strip(),
        )

    def on_capture(self):
        cfg = self.read_cfg()
        self.btn_shot.config(state="disabled")
        self.status.config(text="连接中并采集画面 …", foreground="#444")
        swap = self.swap.get()
        threading.Thread(target=self._worker, args=(cfg, swap), daemon=True).start()

    def _worker(self, cfg, swap):
        try:
            path, img, err, self.ssh, elapsed = capture(cfg, swap, self.ssh)
            self.queue.append(("ok", path, img, err, elapsed))
        except Exception as e:
            self.ssh = None  # force reconnect next time
            self.queue.append(("err", str(e), None, "", 0.0))

    def poll(self):
        if self.queue:
            kind, a, b, err, elapsed = self.queue.pop(0)
            self.btn_shot.config(state="normal")
            if kind == "ok":
                self.last_path = a
                self.show_preview(b)
                msg = f"已保存: {a}  （{elapsed:.1f} 秒）"
                if err:
                    msg += f" （设备提示: {err.strip()}）"
                self.status.config(text=msg, foreground="#0a7d28")
            else:
                self.status.config(text=f"失败: {a}", foreground="#c0392b")
                messagebox.showerror("截图失败", a)
        self.after(150, self.poll)

    def show_preview(self, img):
        max_w, max_h = 460, 620
        im = img.copy()
        im.thumbnail((max_w, max_h), Image.LANCZOS)
        self._photo = ImageTk.PhotoImage(im)
        self.preview.config(image=self._photo, text="")

    def browse_key(self):
        cur = self.key.get().strip()
        init_dir = os.path.dirname(cur) if cur and os.path.exists(cur) else os.path.expanduser("~")
        path = filedialog.askopenfilename(title="选择 SSH 私钥文件", initialdir=init_dir)
        if path:
            self.key.delete(0, tk.END)
            self.key.insert(0, path)

    def browse_outdir(self):
        cur = self.outdir.get().strip()
        init_dir = cur if cur and os.path.isdir(cur) else os.path.expanduser("~")
        path = filedialog.askdirectory(title="选择保存目录", initialdir=init_dir)
        if path:
            self.outdir.delete(0, tk.END)
            self.outdir.insert(0, path)

    def open_folder(self):
        d = self.read_cfg()["outdir"]
        os.makedirs(d, exist_ok=True)
        try:
            os.startfile(d)  # Windows
        except Exception:
            subprocess.Popen(["explorer", d])


if __name__ == "__main__":
    App().mainloop()
