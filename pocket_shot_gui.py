#!/usr/bin/env python3
# PocketShot GUI: capture the handheld's two screens over SSH, merge them into
# one PNG and save to Pictures\pocket. Top panel = Video Port1/DSI-2,
# bottom panel = Video Port0/DSI-1.
import os
import struct
import sys
import json
import time
import threading
import subprocess
import tkinter as tk
from tkinter import ttk, messagebox

import paramiko
import numpy as np
from PIL import Image, ImageTk

REMOTE_SCRIPT = "/tmp/pocket-shot-device.py"

DEFAULTS = dict(
    host="192.168.1.58",
    port=22,
    user="root",
    key=os.path.join(os.path.expanduser("~"), ".ssh", "banana_rgds_id_rsa"),
    outdir=os.path.join(os.path.expanduser("~"), "Pictures", "pocket"),
)

# Runs on the handheld. Read the two active DRM framebuffers, dump raw pixels.
# Raw header: <IIIIII = width, height, pitch, bpp, depth, len(pixels).
DEVICE_SCRIPT = r'''
import ctypes, os, re, struct, mmap, json

d = ctypes.CDLL("libdrm.so.2")

d.drmModeGetFB.restype = ctypes.c_void_p
d.drmModeGetFB.argtypes = [ctypes.c_int, ctypes.c_uint32]
d.drmPrimeHandleToFD.restype = ctypes.c_int
d.drmPrimeHandleToFD.argtypes = [ctypes.c_int, ctypes.c_uint32,
                                 ctypes.c_uint32, ctypes.POINTER(ctypes.c_int)]

def u32(ptr, off):
    return ctypes.c_uint32.from_address(ptr + off).value

def main():
    fd = os.open("/dev/dri/card0", os.O_RDWR)
    state = open("/sys/kernel/debug/dri/0/state").read()
    planes = re.findall(r"plane\[\d+\]:\s*\S+\n\s*crtc=(\S+)\n\s*fb=(\d+)", state)
    active = [(port, int(fb)) for port, fb in planes
              if int(fb) != 0 and port != "(null)"]

    outdir = "/tmp/pocket-shot"
    os.makedirs(outdir, exist_ok=True)

    results = []
    for idx, (port, fb_id) in enumerate(active):
        fb = d.drmModeGetFB(fd, fb_id)
        if not fb:
            continue
        w = u32(fb, 4); h = u32(fb, 8); pitch = u32(fb, 12)
        bpp = u32(fb, 16); depth = u32(fb, 20); handle = u32(fb, 24)
        pfd = ctypes.c_int(-1)
        r = d.drmPrimeHandleToFD(fd, handle, 0, ctypes.byref(pfd))
        if r != 0 or pfd.value < 0:
            continue
        size = pitch * h
        mm = mmap.mmap(pfd.value, size, prot=mmap.PROT_READ, flags=mmap.MAP_PRIVATE)
        pix = mm[:size]
        mm.close()
        os.close(pfd.value)
        tag = "top" if port == "video_port1" else "bottom"
        out = f"{outdir}/{tag}.raw"
        with open(out, "wb") as f:
            f.write(struct.pack("<IIIIII", w, h, pitch, bpp, depth, len(pix)))
            f.write(pix)
        results.append({"tag": tag, "port": port, "w": w, "h": h,
                        "pitch": pitch, "bpp": bpp, "file": out})

    os.close(fd)
    print(json.dumps(results))

if __name__ == "__main__":
    main()
'''


def decode_raw(raw):
    w, h, pitch, bpp, depth, ln = struct.unpack("<IIIIII", raw[:24])
    pix = raw[24:24 + ln]
    if bpp == 32:
        arr = np.frombuffer(pix, dtype=np.uint8).reshape(h, pitch // 4, 4)[:, :w, :]
        rgb = arr[..., [2, 1, 0]]
    elif bpp == 16:
        arr = np.frombuffer(pix, dtype=np.uint16).reshape(h, pitch // 2)[:, :w]
        r = ((arr >> 11) & 0x1f) << 3
        g = ((arr >> 5) & 0x3f) << 2
        b = (arr & 0x1f) << 3
        rgb = np.stack([r, g, b], axis=-1).astype(np.uint8)
    else:
        raise ValueError(f"unsupported bpp={bpp}")
    return Image.fromarray(rgb, "RGB"), (w, h)


def do_capture(cfg, swap):
    if not os.path.exists(cfg["key"]):
        raise FileNotFoundError(f"SSH key not found: {cfg['key']}")
    os.makedirs(cfg["outdir"], exist_ok=True)

    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(cfg["host"], port=cfg["port"], username=cfg["user"],
                key_filename=cfg["key"], timeout=10)

    sftp = ssh.open_sftp()
    with sftp.open(REMOTE_SCRIPT, "w") as f:
        f.write(DEVICE_SCRIPT)

    _, stdout, stderr = ssh.exec_command(f"python3 {REMOTE_SCRIPT}")
    out = stdout.read().decode().strip()
    err = stderr.read().decode().strip()
    meta = json.loads(out) if out else []
    if not meta:
        raise RuntimeError("No frame returned by the handheld")

    tagged = {}
    for item in meta:
        with sftp.open(item["file"], "rb") as f:
            raw = f.read()
        tagged[item["tag"]] = decode_raw(raw)[0]

    sftp.close()
    ssh.close()

    order = ["top", "bottom"]
    if swap:
        order = ["bottom", "top"]
    imgs = [tagged[t] for t in order if t in tagged]
    if not imgs:
        raise RuntimeError("No active screen")

    W = max(im.width for im in imgs)
    H = sum(im.height for im in imgs)
    merged = Image.new("RGB", (W, H), (0, 0, 0))
    y = 0
    for im in imgs:
        merged.paste(im, (0, y))
        y += im.height

    path = os.path.join(cfg["outdir"], f"pocket-{time.strftime('%Y%m%d-%H%M%S')}.png")
    merged.save(path, "PNG")
    return path, merged, err


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("PocketShot 掌机双屏截图")
        self.resizable(False, False)
        self.last_path = None
        self._photo = None

        self.cfg = dict(DEFAULTS)
        self.queue = []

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
        self.key = ttk.Entry(frm, width=46)
        self.key.insert(0, self.cfg["key"])
        self.key.grid(row=1, column=1, columnspan=3, sticky="w", padx=4, pady=3)

        ttk.Label(frm, text="保存目录").grid(row=2, column=0, sticky="e", padx=4, pady=3)
        self.outdir = ttk.Entry(frm, width=46)
        self.outdir.insert(0, self.cfg["outdir"])
        self.outdir.grid(row=2, column=1, columnspan=3, sticky="w", padx=4, pady=3)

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
            path, img, err = do_capture(cfg, swap)
            self.queue.append(("ok", path, img, err))
        except Exception as e:
            self.queue.append(("err", str(e), None, ""))

    def poll(self):
        if self.queue:
            kind, a, b, err = self.queue.pop(0)
            self.btn_shot.config(state="normal")
            if kind == "ok":
                self.last_path = a
                self.show_preview(b)
                msg = f"已保存: {a}"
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

    def open_folder(self):
        d = self.read_cfg()["outdir"]
        os.makedirs(d, exist_ok=True)
        try:
            os.startfile(d)  # Windows
        except Exception:
            subprocess.Popen(["explorer", d])


if __name__ == "__main__":
    App().mainloop()
