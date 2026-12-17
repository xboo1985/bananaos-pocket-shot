#!/usr/bin/env python3
# Runs on the handheld: read the two active DRM framebuffers and dump raw pixels.
# Output: /tmp/pocket-shot/0.raw (top screen), 1.raw (bottom screen).
# Raw header: <IIIIII = width, height, pitch, bpp, depth, len(pixels).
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
