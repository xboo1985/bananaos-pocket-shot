#!/usr/bin/env python3
# Pocket Shot: connect to the handheld over SSH, capture the two screens,
# merge top + bottom into one PNG and save it to Pictures\pocket.
# The SSH client is reused between shots; device frames are zlib-compressed.
import os
import sys
import json
import time
import zlib

import paramiko
import numpy as np
from PIL import Image, ImageDraw

HOST = "192.168.1.58"
PORT = 22
USER = "root"
KEY = os.path.join(os.path.expanduser("~"), ".ssh", "banana_rgds_id_rsa")
OUTDIR = os.path.join(os.path.expanduser("~"), "Pictures", "pocket")
REMOTE_SCRIPT = "/tmp/pocket-shot-device-v3.py"
VERSION = "1.1.0"

# Separator band drawn between the top and bottom panels in the merged image.
SEP_PX = 6
SEP_COLOR = (40, 40, 40)
AXIS_COLOR = (230, 230, 230)

# Runs on the handheld. Mounts debugfs itself, reads active DRM framebuffers,
# zlib-compresses pixels, emits a JSON header line then one blob per frame.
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
        rgb = arr[..., [2, 1, 0]]
    elif bpp == 16:
        arr = np.frombuffer(pix, dtype=np.uint16).reshape(h, pitch // 2)[:, :w]
        r = ((arr >> 11) & 0x1f) << 3
        g = ((arr >> 5) & 0x3f) << 2
        b = (arr & 0x1f) << 3
        rgb = np.stack([r, g, b], axis=-1).astype(np.uint8)
    else:
        raise ValueError(f"unsupported bpp={bpp}")
    return Image.fromarray(rgb, "RGB")


def ensure_ssh(ssh):
    if ssh is not None:
        t = ssh.get_transport()
        if t is not None and t.is_active():
            return ssh
    pkey = paramiko.RSAKey.from_private_key_file(KEY)
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(HOST, port=PORT, username=USER, pkey=pkey, timeout=10)
    return ssh


def _hdr(line):
    return line.decode("utf-8", "replace") if isinstance(line, bytes) else line


def capture_once(ssh):
    if not os.path.exists(KEY):
        raise FileNotFoundError(f"SSH key not found: {KEY}")
    os.makedirs(OUTDIR, exist_ok=True)

    t0 = time.perf_counter()
    ssh = ensure_ssh(ssh)
    sftp = ssh.open_sftp()
    try:
        sftp.stat(REMOTE_SCRIPT)
    except IOError:
        with sftp.open(REMOTE_SCRIPT, "w") as f:
            f.write(DEVICE_SCRIPT)

    _, stdout, stderr = ssh.exec_command(f"python3 {REMOTE_SCRIPT}")
    hdr_line = stdout.readline()
    err = stderr.read().decode("utf-8", "replace").strip()
    if not hdr_line:
        raise RuntimeError("No response from the handheld" + (f" ({err})" if err else ""))
    meta = json.loads(_hdr(hdr_line))
    if meta.get("error"):
        raise RuntimeError(meta["error"] + (f" ({err})" if err else ""))
    if not meta.get("frames"):
        raise RuntimeError("No active screen" + (f" ({err})" if err else ""))

    tagged = {}
    for fr in meta["frames"]:
        comp = read_exact(stdout, fr["clen"])
        pix = zlib.decompress(comp)
        tagged[fr["tag"]] = decode_frame(fr, pix)
    sftp.close()

    imgs = [tagged.get("top"), tagged.get("bottom")]
    imgs = [im for im in imgs if im is not None]

    n = len(imgs)
    W = max(im.width for im in imgs)
    H = sum(im.height for im in imgs) + SEP_PX * (n - 1)
    canvas = Image.new("RGB", (W, H), SEP_COLOR)
    draw = ImageDraw.Draw(canvas)
    y = 0
    for i, im in enumerate(imgs):
        canvas.paste(im, (0, y))
        y += im.height
        if i < n - 1:
            ax = y + SEP_PX // 2
            draw.line([(0, ax), (W - 1, ax)], fill=AXIS_COLOR, width=1)
            y += SEP_PX

    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = os.path.join(OUTDIR, f"pocket-{stamp}.png")
    canvas.save(path, "PNG")
    elapsed = time.perf_counter() - t0
    print(f"Saved: {path}  ({W}x{H})  {elapsed:.1f}s")
    if err:
        print("Device:", err)
    return path, ssh


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass
    print(f"PocketShot v{VERSION}")
    ssh = None
    while True:
        try:
            _, ssh = capture_once(ssh)
        except Exception as e:
            ssh = None
            print(f"Failed: {e}")
        ans = input("Press Enter to shoot again, q to quit: ").strip().lower()
        if ans == "q":
            break
    if ssh is not None:
        ssh.close()


if __name__ == "__main__":
    main()
