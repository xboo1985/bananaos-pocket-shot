#!/usr/bin/env python3
# Pocket Shot: connect to the handheld over SSH, capture the two screens,
# merge top + bottom into one PNG and save it to Pictures\pocket.
import os
import struct
import sys
import json
import time
import paramiko
import numpy as np
from PIL import Image

HOST = "192.168.1.58"
PORT = 22
USER = "root"
KEY = os.path.join(os.path.expanduser("~"), ".ssh", "banana_rgds_id_rsa")
OUTDIR = os.path.join(os.path.expanduser("~"), "Pictures", "pocket")
REMOTE_SCRIPT = "/tmp/pocket-shot-device.py"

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
        # Video Port1 -> DSI-2 = top panel; Video Port0 -> DSI-1 = bottom panel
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
        rgb = arr[..., [2, 1, 0]]  # BGRA -> RGB
    elif bpp == 16:
        arr = np.frombuffer(pix, dtype=np.uint16).reshape(h, pitch // 2)[:, :w]
        r = ((arr >> 11) & 0x1f) << 3
        g = ((arr >> 5) & 0x3f) << 2
        b = (arr & 0x1f) << 3
        rgb = np.stack([r, g, b], axis=-1).astype(np.uint8)
    else:
        raise ValueError(f"不支持的像素格式 bpp={bpp}")
    return Image.fromarray(rgb, "RGB"), (w, h)


def capture_once():
    if not os.path.exists(KEY):
        raise FileNotFoundError(f"SSH key not found: {KEY}")
    os.makedirs(OUTDIR, exist_ok=True)

    print(f"Connecting to {USER}@{HOST} ...")
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(HOST, port=PORT, username=USER, key_filename=KEY, timeout=10)

    sftp = ssh.open_sftp()
    with sftp.open(REMOTE_SCRIPT, "w") as f:
        f.write(DEVICE_SCRIPT)

    print("Capturing screens ...")
    _, stdout, stderr = ssh.exec_command(f"python3 {REMOTE_SCRIPT}")
    out = stdout.read().decode().strip()
    err = stderr.read().decode().strip()
    if err:
        print("Device:", err)
    meta = json.loads(out) if out else []
    if not meta:
        raise RuntimeError("No frame returned by the handheld")

    tagged = {}
    for item in meta:
        with sftp.open(item["file"], "rb") as f:
            raw = f.read()
        img, wh = decode_raw(raw)
        tagged[item["tag"]] = img

    sftp.close()
    ssh.close()

    # top panel first, bottom panel second (missing panel skipped)
    imgs = [tagged.get("top"), tagged.get("bottom")]
    imgs = [im for im in imgs if im is not None]

    W = max(im.width for im in imgs)
    H = sum(im.height for im in imgs)
    canvas = Image.new("RGB", (W, H), (0, 0, 0))
    y = 0
    for im in imgs:
        canvas.paste(im, (0, y))
        y += im.height

    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = os.path.join(OUTDIR, f"pocket-{stamp}.png")
    canvas.save(path, "PNG")
    print(f"Saved: {path}  ({W}x{H})")
    return path


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass
    while True:
        try:
            capture_once()
        except Exception as e:
            print(f"Failed: {e}")
        ans = input("Press Enter to shoot again, q to quit: ").strip().lower()
        if ans == "q":
            break


if __name__ == "__main__":
    main()
