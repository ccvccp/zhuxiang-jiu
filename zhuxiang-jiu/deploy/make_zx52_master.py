# -*- coding: utf-8 -*-
"""42°主图 -> 52°主图: 覆盖瓶身下部红字度数块, 原位重写"52°" """
from PIL import Image, ImageDraw, ImageFont, ImageFilter
import os

SRC = r'd:\网站架构设计\商品设计素材\master\zx42-classic-front.jpg'
OUT = r'd:\网站架构设计\商品设计素材\master\zx52-classic-front.jpg'
im = Image.open(SRC).convert('RGB')
px = im.load()

# 1) 采样底色(覆盖区外圈)与原红字色
X0, Y0, X1, Y1 = 336, 612, 478, 660   # 覆盖区(红字块含余量)
ring = []
for x in range(X0-26, X1+26, 4):
    for y in (Y0-26, Y0-22, Y1+22, Y1+26):
        if 0 <= x < 800 and 0 <= y < 800:
            ring.append(px[x, y])
for y in range(Y0-26, Y1+26, 4):
    for x in (X0-26, X0-22, X1+22, X1+26):
        if 0 <= x < 800 and 0 <= y < 800:
            ring.append(px[x, y])
ring.sort(key=lambda c: c[0]+c[1]+c[2])
base = ring[len(ring)//2]
print('底色采样: rgb%s' % (base,))

reds = [px[x, y] for y in range(Y0, Y1, 2) for x in range(X0, X1, 2)
        if px[x, y][0] > px[x, y][1] + 30 and px[x, y][0] > px[x, y][2] + 30]
red = tuple(sum(c[i] for c in reds)//len(reds) for i in range(3)) if reds else (178, 34, 26)
print('红字色: rgb%s (%d 采样)' % (red, len(reds)))

# 2) 覆盖: 底色微噪点填充(避免死平)
d = ImageDraw.Draw(im)
d.rectangle([X0, Y0, X1, Y1], fill=base)
import random
random.seed(42)
for _ in range(900):
    x = random.randint(X0, X1); y = random.randint(Y0, Y1)
    r0, g0, b0 = base
    n = random.randint(-6, 6)
    px[x, y] = (max(0, r0+n), max(0, g0+n), max(0, b0+n))

# 3) 原位写 "52°"(黑体红色, 与原字高约 28px 对齐)
font_path = r'C:\Windows\Fonts\simhei.ttf'
size = 40
font = ImageFont.truetype(font_path, size)
txt = '52°'
bb = d.textbbox((0, 0), txt, font=font)
tw, th = bb[2]-bb[0], bb[3]-bb[1]
# 原字区域: x 345-470 中心 407, y 620-652 中心 636
cx, cy = 407, 636
pos = (cx - tw//2 - bb[0], cy - th//2 - bb[1])
d.text(pos, txt, font=font, fill=red)
print('新字: %dx%d at %s 色 rgb%s' % (tw, th, pos, red))

im.save(OUT, quality=90)
print('输出:', OUT, os.path.getsize(OUT)//1024, 'KB')

# 4) 自检: 覆盖区中心出现红字, 四角为底色
chk = Image.open(OUT).convert('RGB').load()
c_red = chk[407, 636]
corners_ok = all(abs(chk[x, y][i]-base[i]) < 16 for x, y in ((X0+4, Y0+4), (X1-4, Y0+4), (X0+4, Y1-4), (X1-4, Y1-4)) for i in range(3))
print('中心色 rgb%s (红?), 四角底色纯净: %s' % (c_red, corners_ok))
