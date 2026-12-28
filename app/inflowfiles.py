"""The inflow run's inputs (HMC#507), made from the standard library: HMC's image has no imaging or
PDF package. Every file is synthetic and unlike the one before it, so no app calls it a duplicate."""
from __future__ import annotations

import random
import struct
import zlib

# 5x7 glyphs, a byte per column, the low bit on top.
_FONT = {k: bytes.fromhex(v) for k, v in {
    "0": "3E5149453E", "1": "00427F4000", "2": "4261514946", "3": "2141454B31", "4": "1814127F10",
    "5": "2745454539", "6": "3C4A494930", "7": "0171090503", "8": "3649494936", "9": "064949291E",
    "A": "7E1111117E", "B": "7F49494936", "C": "3E41414122", "D": "7F4141221C", "E": "7F49494941",
    "F": "7F09090901", "G": "3E4149497A", "H": "7F0808087F", "I": "00417F4100", "J": "2040413F01",
    "K": "7F08142241", "L": "7F40404040", "M": "7F020C027F", "N": "7F0408107F", "O": "3E4141413E",
    "P": "7F09090906", "Q": "3E4151215E", "R": "7F09192946", "S": "4649494931", "T": "01017F0101",
    "U": "3F4040403F", "V": "1F2040201F", "W": "3F4038403F", "X": "6314081463", "Y": "0708700807",
    "Z": "6151494543", ".": "0060600000", ",": "0050300000", ":": "0036360000", "-": "0808080808",
    "/": "2010080402"}.items()}
SCAN = (2720, 3627)     # a phone scan's page; its PDF page is as many points, what once took 358 MB to render


def text_rows(lines: list[str], width: int, height: int, scale: int = 5, margin: int = 160):
    """The page's pixel rows, one grey byte a pixel: `lines` in black on white."""
    white = b"\xff" * width
    rows = 0
    for _ in range(min(margin, height)):
        yield white
        rows += 1
    for line in lines:
        for bit in range(7):
            row = bytearray(b"\xff" * margin)
            for ch in line.upper():
                for col in _FONT.get(ch, bytes(5)):
                    row += (b"\x00" if col >> bit & 1 else b"\xff") * scale
                row += b"\xff" * scale
            row = bytes(row[:width]).ljust(width, b"\xff")
            for _ in range(scale):
                if rows < height:
                    yield row
                    rows += 1
        for _ in range(5 * scale):
            if rows < height:
                yield white
                rows += 1
    while rows < height:
        yield white
        rows += 1


def png(lines: list[str], width: int = 1200, height: int = 900, scale: int = 8) -> bytes:
    """A picture with text in it, for the apps that read text off pictures."""
    z = zlib.compressobj(6)
    data = b"".join(z.compress(b"\0" + r) for r in text_rows(lines, width, height, scale, 60)) + z.flush()

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", data) + chunk(b"IEND", b""))


def _pdf(objs: list[bytes]) -> bytes:
    out, at = b"%PDF-1.4\n", []
    for n, o in enumerate(objs, 1):
        at.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (n, o)
    rows = b"".join(b"%010d 00000 n \n" % a for a in at)
    return (out + b"xref\n0 %d\n0000000000 65535 f \n%strailer\n<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n"
            % (len(objs) + 1, rows, len(objs) + 1, len(out)))


def _stream(head: bytes, body: bytes) -> bytes:
    return b"<<%s/Length %d>>stream\n%s\nendstream" % (head, len(body), body)


def text_pdf(lines: list[str]) -> bytes:
    """One A4 page with a text layer."""
    say = [x.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") for x in lines]
    draw = ("BT /F1 12 Tf 60 780 Td 18 TL " + " ".join(f"({x}) Tj T*" for x in say) + " ET").encode("latin-1", "replace")
    return _pdf([b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
                 b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
                 _stream(b"", draw), b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"])


def scan_pdf(pages: list[list[str]]) -> bytes:
    """Pages that are pictures only, at a phone scan's size, so an app has to look at them."""
    w, h = SCAN
    kids = b" ".join(b"%d 0 R" % (3 + 3 * i) for i in range(len(pages)))
    objs = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[%s]/Count %d>>" % (kids, len(pages))]
    draw = b"q %d 0 0 %d 0 0 cm /I Do Q" % (w, h)
    for i, lines in enumerate(pages):
        n = 3 + 3 * i
        z = zlib.compressobj(6)
        data = b"".join(z.compress(r) for r in text_rows(lines, w, h, 8)) + z.flush()
        objs += [b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 %d %d]/Contents %d 0 R/Resources<</XObject<</I %d 0 R>>>>>>"
                 % (w, h, n + 1, n + 2), _stream(b"", draw),
                 _stream(b"/Type/XObject/Subtype/Image/Width %d/Height %d/ColorSpace/DeviceGray/BitsPerComponent 8"
                         b"/Filter/FlateDecode" % (w, h), data)]
    return _pdf(objs)


def _segment(mark: int, body: bytes) -> bytes:
    return struct.pack(">BBH", 0xFF, mark, len(body) + 2) + body


def jpeg(seed: int, width: int = 4000, height: int = 3000) -> bytes:
    """A camera-sized photo (12 MP, 4:2:0): soft areas of colour under noise, about as large in bytes
    as a phone's. Its Huffman tables are its own, every code of a table as long as the next."""
    rnd = random.Random(seed)
    ac = [0x00] + [run << 4 | size for run in range(4) for size in range(1, 6)]      # 0x00 ends a block
    code = {s: f"{i:08b}" for i, s in enumerate(ac)}
    frame = struct.pack(">BHHB", 8, height, width, 3) + bytes([1, 0x22, 0, 2, 0x11, 0, 3, 0x11, 0])
    head = (b"\xff\xd8" + _segment(0xE0, b"JFIF\0\1\1\0\0\1\0\1\0\0") + _segment(0xDB, b"\0" + bytes([8] * 64))
            + _segment(0xC0, frame)
            + _segment(0xC4, b"\x00" + bytes([0, 0, 0, 12] + [0] * 12) + bytes(range(12)))
            + _segment(0xC4, b"\x10" + bytes([0] * 7 + [len(ac)] + [0] * 8) + bytes(ac))
            + _segment(0xDA, bytes([3, 1, 0, 2, 0, 3, 0, 0, 63, 0])))

    def bits(v: int) -> str:
        n = abs(v).bit_length()
        return f"{v if v > 0 else v + (1 << n) - 1:0{n}b}" if n else ""

    def tail() -> str:
        out = ""
        for _ in range(rnd.randint(4, 16)):
            v = rnd.choice((-3, -2, -1, 1, 2, 3))
            out += code[rnd.randint(0, 3) << 4 | abs(v).bit_length()] + bits(v)
        return out + code[0]
    tails = [tail() for _ in range(256)]
    dc = {v: f"{abs(v).bit_length():04b}" + bits(v) for v in range(-1023, 1024)}
    cols, lines = (width + 15) // 16, (height + 15) // 16
    spots = [(rnd.randrange(cols), rnd.randrange(lines), rnd.randint(20, 90), [rnd.randint(-300, 300) for _ in range(3)])
             for _ in range(12)]
    last, out = [0, 0, 0], []
    for y in range(lines):
        noise = iter(rnd.choices(tails, k=cols * 6))
        for x in range(cols):
            want = [y * 4 - 300, 0, 0]
            for sx, sy, r, c in spots:
                if abs(sx - x) < r and abs(sy - y) < r:
                    want = c
            for k, blocks in ((0, 4), (1, 1), (2, 1)):
                out.append(dc[want[k] - last[k]] + next(noise))
                last[k] = want[k]
                out.extend(dc[0] + next(noise) for _ in range(blocks - 1))
    text = "".join(out)
    text += "1" * (-len(text) % 8)
    return head + int(text, 2).to_bytes(len(text) // 8, "big").replace(b"\xff", b"\xff\x00") + b"\xff\xd9"
