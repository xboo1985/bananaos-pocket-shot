#!/usr/bin/env python3
# Runs on the handheld: read active DRM framebuffers, zlib-compress the pixel
# data, emit a JSON header line then one compressed blob per frame.
# Header JSON: {"elapsed": seconds, "frames": [{"tag","w","h","pitch","bpp",
#               "depth","clen"}, ...]}  followed by `clen`-byte blobs in order.
# tag: "top" = Video Port1/DSI-2 (upper panel), "bottom" = Video Port0/DSI-1.
import ctypes, os, re, mmap, json, zlib, time, sys

d = ctypes.CDLL("libdrm.so.2")

d.drmModeGetFB.restype = ctypes.c_void_p
d.drmModeGetFB.argtypes = [ctypes.c_int, ctypes.c_uint32]
d.drmPrimeHandleToFD.restype = ctypes.c_int
d.drmPrimeHandleToFD.argtypes = [ctypes.c_int, ctypes.c_uint32,
                                 ctypes.c_uint32, ctypes.POINTER(ctypes.c_int)]


def u32(p, o):
    return ctypes.c_uint32.from_address(p + o).value


def main():
    t0 = time.time()
    fd = os.open("/dev/dri/card0", os.O_RDWR)
    state = open("/sys/kernel/debug/dri/0/state").read()
    planes = re.findall(r"plane\[\d+\]:\s*\S+\n\s*crtc=(\S+)\n\s*fb=(\d+)", state)
    active = [(p, int(f)) for p, f in planes if int(f) != 0 and p != "(null)"]

    frames, blobs = [], []
    for port, fb_id in active:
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
        comp = zlib.compress(pix, 6)
        frames.append({"tag": tag, "w": w, "h": h, "pitch": pitch,
                       "bpp": bpp, "depth": depth, "clen": len(comp)})
        blobs.append(comp)

    os.close(fd)
    out = sys.stdout.buffer
    out.write(json.dumps({"elapsed": round(time.time() - t0, 4),
                          "frames": frames}).encode() + b"\n")
    for b in blobs:
        out.write(b)
    out.flush()


if __name__ == "__main__":
    main()
