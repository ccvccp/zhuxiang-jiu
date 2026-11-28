# -*- coding: utf-8 -*-
"""v4: 40x60 色类 ASCII 图 + 中心列颜色剖面, 还原瓶子结构"""
from PIL import Image

M = r'd:\网站架构设计\商品设计素材\master\zx42-classic-front.jpg'
im = Image.open(M).convert('RGB')
small = im.resize((40, 60))
w, h = small.size
sp = small.load()

def cls(c):
    r, g, b = c
    tot = r + g + b
    if tot > 690: return '.'          # 近白/米白
    if tot > 540: return ':'          # 浅
    if r > g + 30 and r > b + 30: return 'R'  # 红
    if g > r + 15 and g > b + 15: return 'G'  # 绿
    if b > r + 15 and b > g + 15: return 'B'  # 蓝
    if r > 150 and g > 110 and b < 120 and r >= g >= b: return 'Y'  # 金黄
    if tot < 240: return '#'          # 深黑
    return '='                        # 中灰
print('    ' + ''.join(str(i%10) for i in range(w)))
for y in range(h):
    print('%3d ' % (y*800//60) + ''.join(cls(sp[x, y]) for x in range(w)))
print()
print('中心列 x=400 颜色剖面(每40px):')
for y in range(0, 800, 40):
    c = im.getpixel((400, y))
    print('  y=%3d rgb%s %s' % (y, c, cls(c)))
