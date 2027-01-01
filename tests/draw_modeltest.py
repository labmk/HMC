"""Draws the pictures of the model test (app/modelexam/*.png). Run by hand with Pillow installed after a
change here: `python3 tests/draw_modeltest.py FONT.ttf`. Every name and figure is invented. The
answers live in app/modeltest.py: change both together."""
import pathlib
import sys

from PIL import Image, ImageDraw, ImageFilter, ImageFont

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


def main(path):
    font = lambda n: ImageFont.truetype(path, n)
    OUT.mkdir(exist_ok=True)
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
