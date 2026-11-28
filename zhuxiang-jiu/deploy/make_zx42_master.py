# -*- coding: utf-8 -*-
"""42°经典酒瓶前面实拍 -> 800x800 米白底电商主图(与 zz 系列风格统一)"""
from PIL import Image, ImageFilter
import os

SRC = r'd:\网站架构设计\商品设计素材\raw\42°经典酒瓶前面.jpg'
OUT_DIR = r'd:\网站架构设计\商品设计素材\master'
os.makedirs(OUT_DIR, exist_ok=True)
CREAM = (244, 241, 230)
T1, T2 = 42, 96   # 背景距离软阈值(灰底波动小, 瓶身深绿差异大)

im = Image.open(SRC).convert('RGB')
w, h = im.size
px = im.load()

# 1) 逐行背景色建模(左右边缘各采 14px 中位)
def med(vals):
    vals = sorted(vals); n = len(vals)
    return vals[n//2]

bg_row = []
for y in range(h):
    ls = [px[x, y] for x in range(0, 14)]
    rs = [px[x, y] for x in range(w-14, w)]
    bg_row.append((med(ls), med(rs)))

# 2) alpha 遮罩(软阈值, 左右背景分别比对取大前景)
mask = Image.new('L', (w, h), 0)
mp = mask.load()
for y in range(h):
    bl, br = bg_row[y]
    for x in range(w):
        c = px[x, y]
        dl = abs(c[0]-bl[0]) + abs(c[1]-bl[1]) + abs(c[2]-bl[2])
        dr = abs(c[0]-br[0]) + abs(c[1]-br[1]) + abs(c[2]-br[2])
        d = min(dl, dr)
        if d <= T1: a = 0
        elif d >= T2: a = 255
        else: a = int((d - T1) * 255 / (T2 - T1))
        mp[x, y] = a

mask = mask.filter(ImageFilter.GaussianBlur(1.2))

# 3) 主体外接框
bbox = mask.point(lambda v: 255 if v > 128 else 0).getbbox()
print('主体框:', bbox, '占比: %.0f%% 宽 %.0f%% 高' % (
    (bbox[2]-bbox[0])/w*100, (bbox[3]-bbox[1])/h*100))
cov = sum(1 for v in mask.getdata() if v > 128) / (w*h)
print('前景覆盖率: %.0f%%' % (cov*100))

# 4) 瓶体贴到米白底(等比, 高撑 90%, 居中; 宽超限时改按宽撑 92%)
cut = im.crop(bbox)
mcut = mask.crop(bbox)
cw, ch = cut.size
S = 800
scale = S * 0.90 / ch
if cw * scale > S * 0.92:
    scale = S * 0.92 / cw
nw, nh = max(1, int(cw*scale)), max(1, int(ch*scale))
cut = cut.resize((nw, nh), Image.LANCZOS)
mcut = mcut.resize((nw, nh), Image.LANCZOS)

canvas = Image.new('RGB', (S, S), CREAM)
ox, oy = (S-nw)//2, (S-nh)//2
canvas.paste(cut, (ox, oy), mcut)

OUT = os.path.join(OUT_DIR, 'zx42-classic-front.jpg')
canvas.save(OUT, quality=90)
print('输出:', OUT, canvas.size, '%dKB' % (os.path.getsize(OUT)//1024))

# 5) 数值自检: 输出图边缘应为米白
cp = canvas.load()
edges = [cp[x, 2] for x in range(0, S, 40)] + [cp[x, S-3] for x in range(0, S, 40)] + \
        [cp[2, y] for y in range(0, S, 40)] + [cp[S-3, y] for y in range(0, S, 40)]
bad = sum(1 for c in edges if abs(c[0]-CREAM[0])+abs(c[1]-CREAM[1])+abs(c[2]-CREAM[2]) > 30)
print('边缘米白纯净度: %d/%d 异常' % (bad, len(edges)))
