"""Draws the pictures of the model test (app/modelexam/*.png). Run by hand with Pillow installed after a
change here: `python3 tests/draw_modeltest.py FONT.ttf`. Every name and figure is invented. The
answers live in app/modeltest.py: change both together. The two finance pages take their rows from
app/financeexam.py, which holds their answers too."""
import pathlib
import random
import sys

from PIL import Image, ImageDraw, ImageFilter, ImageFont

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from app import financeexam as fin  # noqa: E402

OUT = pathlib.Path(__file__).resolve().parent.parent / "app/modelexam"

RECEIPT = ["LUMEN & SOHN", "Birkenweg 7, 00000 Musterstadt", "", "Datum 03.02.2031   18:42", "",
           "2 x 1,49  Hafermilch      2,98 B", "Tomaten 0,486 kg          1,70 B", "Spülmittel                2,25 A",
           "Brot                      3,40 B", "Rabatt Brot              -0,70 B", "Pfand                     0,25",
           "", "SUMME EUR                 9,88", "Bar                      20,00", "Rückgeld                 10,12", "", "Bon 4471"]
TABLE = [["Class", "Mon", "Tue", "Wed", "Thu", "Fri"],
         ["Judo", "16:30", "", "17:15", "", "15:45"],
         ["Choir", "", "18:00", "", "18:20", ""],
         ["Chess", "17:10", "", "", "16:05", ""],
         ["Pottery", "", "15:35", "", "", "18:50"]]
LETTER = ["Nordlicht Energy", "Customer no. 80-316-553", "", "Meter reading on 28 November 2030:  48 817 kWh",
          "Previous reading on 30 November 2029:  45 938 kWh", "", "Your new monthly payment is 94.50 EUR",
          "(until now 88.00 EUR), first due on 1 January 2031."]


def paper(size, lines, font, step, ink, back, turn, blur, name):
    im = Image.new("RGB", size, back)
    d = ImageDraw.Draw(im)
    for i, line in enumerate(lines):
        d.text((50, 40 + i * step), line, font=font, fill=ink)
    im = im.rotate(turn, expand=True, fillcolor=(96, 88, 80), resample=Image.BICUBIC)
    im.filter(ImageFilter.GaussianBlur(blur)).convert("P", palette=Image.ADAPTIVE, colors=32).save(OUT / name, optimize=True)


def scan(size, head, cols, rows, foot, font, step, turn, name):
    """A scanned page: cols [(x, title, right-aligned)], a rule under the head, grey paper, grain from the scanner."""
    im = Image.new("L", size, 232)
    d = ImageDraw.Draw(im)
    y = 60
    for line in head:
        d.text((60, y), line, font=font, fill=70)
        y += step
    y += step // 2
    for row in [[c[1] for c in cols], *rows]:
        for (x, _, right), cell in zip(cols, row):
            d.text((x, y), cell, font=font, fill=70, anchor="ra" if right else "la")
        y += step
        if row == [c[1] for c in cols]:
            d.line((60, y - 4, size[0] - 60, y - 4), fill=110, width=2)
            y += 8
    for line in foot:
        d.text((60, y + step // 2), line, font=font, fill=70)
        y += step
    grain = random.Random(3)
    px = im.load()
    for _ in range(size[0] * size[1] // 90):
        x, yy = grain.randrange(size[0]), grain.randrange(size[1])
        px[x, yy] = max(0, min(255, px[x, yy] + grain.randint(-50, 20)))
    im = im.rotate(turn, expand=True, fillcolor=120, resample=Image.BICUBIC).filter(ImageFilter.GaussianBlur(0.8))
    im.quantize(12).save(OUT / name, optimize=True)


def finance(font):
    lines, _ = fin.scan_lines()
    scan((1240, 1180), ["Birkenhof Bank   Kontoauszug Nr. 5/2031   Blatt 1 von 1", "Kontonummer 2209 016 045   EUR   01.05.2031 bis 31.05.2031"],
         [(60, "Buchung", False), (220, "Valuta", False), (380, "Vorgang", False), (960, "Soll", True), (1170, "Haben", True)],
         lines, [], font, 40, 0.9, "statement.png")
    rows = [(i, n, fin._de(u, 3), fin._de(p), fin._de(v)) for i, n, u, p, v in fin.DEPOT_SCAN]
    scan((1420, 620), ["Birkenhof Bank   Depotauszug per 30.06.2031", "Depot 3180 077 123"],
         [(60, "ISIN", False), (280, "Wertpapier", False), (890, "Stück", True), (1100, "Kurs EUR", True), (1350, "Kurswert EUR", True)],
         rows, [f"Depotwert gesamt EUR {fin._de(sum(x[4] for x in fin.DEPOT_SCAN))}"], font, 44, -0.7, "depot.png")


def main(path):
    font = lambda n: ImageFont.truetype(path, n)
    OUT.mkdir(exist_ok=True)
    finance(font(24))
    paper((680, 700), RECEIPT, font(28), 36, (110, 108, 104), (226, 222, 212), 4, 1.1, "receipt.png")
    paper((980, 420), LETTER, font(28), 42, (120, 120, 126), (214, 214, 210), -3, 1.3, "letter.png")
    im = Image.new("RGB", (880, 380), "white")
    d = ImageDraw.Draw(im)
    for r, row in enumerate(TABLE):
        for c, cell in enumerate(row):
            d.rectangle((20 + c * 140, 20 + r * 68, 160 + c * 140, 88 + r * 68), outline=(170, 170, 170))
            d.text((34 + c * 140, 38 + r * 68), cell, font=font(26), fill=(60, 60, 60))
    im.convert("P", palette=Image.ADAPTIVE, colors=16).save(OUT / "timetable.png", optimize=True)

    im = Image.new("RGB", (640, 420), (150, 200, 240))          # house, car, sun, three trees
    d = ImageDraw.Draw(im)
    d.rectangle((0, 300, 640, 420), fill=(90, 160, 80))
    d.ellipse((530, 30, 600, 100), fill=(250, 210, 40))
    d.rectangle((60, 180, 230, 320), fill=(190, 50, 40))
    d.polygon([(45, 180), (145, 100), (245, 180)], fill=(90, 60, 50))
    d.rectangle((125, 250, 165, 320), fill=(245, 245, 245))
    for x in (290, 360, 430):
        d.rectangle((x - 6, 240, x + 6, 310), fill=(100, 70, 40))
        d.ellipse((x - 32, 170, x + 32, 255), fill=(30, 110, 50))
    d.rounded_rectangle((480, 320, 610, 365), 10, fill=(30, 70, 190))
    d.polygon([(505, 320), (525, 290), (570, 290), (590, 320)], fill=(30, 70, 190))
    for x in (510, 580):
        d.ellipse((x - 16, 350, x + 16, 382), fill=(20, 20, 20))
    im.convert("P", palette=Image.ADAPTIVE, colors=32).save(OUT / "house.png", optimize=True)

    im = Image.new("RGB", (640, 420), (235, 225, 205))          # table with a cup, two apples, a clock on the wall
    d = ImageDraw.Draw(im)
    d.ellipse((260, 25, 370, 135), fill="white", outline=(30, 30, 30), width=6)
    d.line((315, 80, 315, 45), fill=(30, 30, 30), width=5)
    d.line((315, 80, 345, 80), fill=(30, 30, 30), width=6)
    d.rectangle((60, 290, 580, 320), fill=(130, 85, 50))
    d.rectangle((90, 320, 115, 420), fill=(110, 70, 40))
    d.rectangle((525, 320, 550, 420), fill=(110, 70, 40))
    d.arc((205, 215, 255, 270), 270, 90, fill=(40, 90, 180), width=9)
    d.rectangle((150, 205, 230, 290), fill=(40, 90, 180))
    for x in (370, 445):
        d.ellipse((x, 228, x + 62, 290), fill=(60, 160, 60))
        d.line((x + 31, 230, x + 36, 212), fill=(90, 60, 30), width=5)
    im.convert("P", palette=Image.ADAPTIVE, colors=32).save(OUT / "table.png", optimize=True)


if __name__ == "__main__":
    main(sys.argv[1])
