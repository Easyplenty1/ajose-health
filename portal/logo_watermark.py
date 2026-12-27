"""Build a transparent-background version of the clinic logo for use as a
faint page watermark.

Many logos (including the AJOSE emblem) sit on a solid square background
(black or white). Shown at low opacity that square reads as an ugly grey
box behind the page. This flood-fills the OUTER background colour to
transparent, starting from the image edges, so the solid square disappears
but the artwork inside the emblem (which is separated from the edge by the
ring) is left untouched.
"""
from collections import deque


def build_watermark(src_path, dst_path, tol=70):
    from PIL import Image
    im = Image.open(src_path).convert("RGBA")
    w, h = im.size
    px = im.load()

    # Reference background colour = average of the four corners
    corners = [px[0, 0], px[w - 1, 0], px[0, h - 1], px[w - 1, h - 1]]
    r = sum(c[0] for c in corners) // 4
    g = sum(c[1] for c in corners) // 4
    b = sum(c[2] for c in corners) // 4

    def close(c):
        return abs(c[0] - r) <= tol and abs(c[1] - g) <= tol and abs(c[2] - b) <= tol

    seen = bytearray(w * h)
    dq = deque()
    for x in range(w):
        dq.append((x, 0)); dq.append((x, h - 1))
    for y in range(h):
        dq.append((0, y)); dq.append((w - 1, y))

    while dq:
        x, y = dq.popleft()
        i = y * w + x
        if seen[i]:
            continue
        seen[i] = 1
        c = px[x, y]
        if not close(c):
            continue
        px[x, y] = (c[0], c[1], c[2], 0)
        if x > 0 and not seen[i - 1]:       dq.append((x - 1, y))
        if x < w - 1 and not seen[i + 1]:   dq.append((x + 1, y))
        if y > 0 and not seen[i - w]:       dq.append((x, y - 1))
        if y < h - 1 and not seen[i + w]:   dq.append((x, y + 1))

    im.save(dst_path)
    return dst_path
