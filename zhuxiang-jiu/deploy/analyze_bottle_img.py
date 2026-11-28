# -*- coding: utf-8 -*-
"""分析 42°经典酒瓶前面.jpg 背景特征, 决定主图制作方案"""
from PIL import Image
import os

p = r'd:\网站架构设计\商品设计素材\raw\42°经典酒瓶前面.jpg'
im = Image.open(p).convert('RGB')
w, h = im.size
print('尺寸: %dx%d' % (w, h))

# 四角与边缘采样
def region_avg(box):
    px = im.crop(box)
    pxs = list(px.getdata())
    n = len(pxs)
    r = sum(x[0] for x in pxs)//n; g = sum(x[1] for x in pxs)//n; b = sum(x[2] for x in pxs)//n
    # 方差(粗糙)
    vr = sum(abs(x[0]-r) for x in pxs)//n
    return (r, g, b, vr)

corners = {
    '左上': (0, 0, 120, 120),
    '右上': (w-120, 0, w, 120),
    '左下': (0, h-120, 120, h),
    '右下': (w-120, h-120, w, h),
    '左中': (0, h//2-60, 100, h//2+60),
    '右中': (w-100, h//2-60, w, h//2+60),
}
for name, box in corners.items():
    r, g, b, v = region_avg(box)
    print('%s: rgb(%d,%d,%d) 波动%d' % (name, r, g, b, v))

# 主体边界探测: 每行/列与背景色差异统计(粗略找瓶子外接框)
bg = region_avg((0, 0, 120, 120))
bgc = bg[:3]
def diff(c): return abs(c[0]-bgc[0]) + abs(c[1]-bgc[1]) + abs(c[2]-bgc[2])
small = im.resize((100, 174))
sw, sh = small.size
xs, ys = [], []
for y in range(sh):
    for x in range(sw):
        if diff(small.getpixel((x, y))) > 90:
            xs.append(x); ys.append(y)
if xs:
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    print('主体外接框(100x174坐标系): x %d-%d, y %d-%d' % (x0, x1, y0, y1))
    print('映射原图: x %d-%d, y %d-%d' % (x0*w//100, x1*w//100, y0*h//174, y1*h//174))
