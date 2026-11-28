# -*- coding: utf-8 -*-
"""v3: 先定瓶身(暗绿)范围, 再在瓶身内找亮色瓶标块与文字"""
from PIL import Image

M = r'd:\网站架构设计\商品设计素材\master\zx42-classic-front.jpg'
im = Image.open(M).convert('RGB')
S = 800
px = im.load()

# 1) 暗色瓶身像素(g+g > r+b 且偏暗, 即绿色系暗块; 或 rgb 总和低于阈值且非米白)
def is_body(c):
    r, g, b = c
    return g > r + 8 and g > b + 8 and g < 190  # 绿系且不亮

bx = [S, 0]
body_cols = {}
for x in range(0, S, 2):
    cnt = sum(1 for y in range(0, S, 2) if is_body(px[x, y]))
    if cnt > 30:
        body_cols[x] = cnt
        bx[0] = min(bx[0], x); bx[1] = max(bx[1], x)
print('瓶身列范围: x %d - %d (列数 %d)' % (bx[0], bx[1], len(body_cols)))

# 2) 瓶标: 瓶身列范围内, 中央竖带的亮块(与暗绿反差大)
cx0, cx1 = bx[0], bx[1]
label_rows = []
for y in range(0, S, 2):
    cnt = sum(1 for x in range(cx0, cx1, 2) if sum(px[x, y]) > 560)
    if cnt > 20:
        label_rows.append(y)
if label_rows:
    print('亮带行范围: y %d - %d' % (min(label_rows), max(label_rows)))
    ly0, ly1 = min(label_rows), max(label_rows)
    # 亮块外接框
    xs = [x for x in range(cx0, cx1, 2) if sum(px[x, (ly0+ly1)//2]) > 560]
    print('中部行亮 x 范围: %d - %d' % (min(xs), max(xs)))

# 3) 亮带内的深色文字行(瓶标文字多为深色印刷)
    lx0, lx1 = min(xs), max(xs)
    lines, cur = [], None
    for y in range(ly0, ly1+1, 2):
        t = [x for x in range(lx0, lx1+1, 2) if sum(px[x, y]) < 360]
        if len(t) >= 2:
            if cur is None: cur = [y, y, min(t), max(t), len(t)]
            else:
                cur[1] = y; cur[2] = min(cur[2], min(t)); cur[3] = max(cur[3], max(t)); cur[4] = max(cur[4], len(t))
        else:
            if cur: lines.append(cur); cur = None
    if cur: lines.append(cur)
    print('瓶标内深色文字行块:')
    for y0, y1, x0, x1, mx in lines:
        print('  y %d-%d (高%d) x %d-%d (宽%d) 密度峰%d 中心x=%d' % (y0, y1, y1-y0, x0, x1, x1-x0, mx, (x0+x1)//2))
else:
    print('!! 未找到亮带(瓶标)')
