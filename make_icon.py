# -*- coding: utf-8 -*-
"""生成 PWA 图标（web/icon.png 512、web/icon-192.png）。"""
import os

from PIL import Image, ImageDraw

BASE = os.path.dirname(os.path.abspath(__file__))
S = 512
img = Image.new("RGBA", (S, S), (14, 17, 22, 255))
d = ImageDraw.Draw(img)
d.rounded_rectangle([16, 16, S - 16, S - 16], radius=96, fill=(22, 27, 34, 255),
                    outline=(37, 45, 56, 255), width=3)
pts = [(110, 360), (180, 300), (250, 330), (320, 220), (390, 150)]
d.line(pts, fill=(74, 140, 255, 255), width=26, joint="curve")
d.rectangle([368, 120, 412, 250], fill=(229, 72, 77, 255))
d.line([(110, 200), (200, 175), (300, 190), (390, 120)], fill=(212, 160, 23, 255), width=10)

out = os.path.join(BASE, "web")
img.save(os.path.join(out, "icon.png"))
img.resize((192, 192), Image.LANCZOS).save(os.path.join(out, "icon-192.png"))
print("icon ok")
