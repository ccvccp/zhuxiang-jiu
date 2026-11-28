# -*- coding: utf-8 -*-
"""在 42° 主图中定位瓶标(米白块)及其内的深色文字簇, 推断"42°"字样位置"""
from PIL import Image

M = r'd:\网站架构设计\商品设计素材\master\zx42-classic-front.jpg'
im = Image.open(M).convert('RGB')
S = 800
px = im.load()
CREAM = (244, 241, 230)

def near(c, t, tol): return abs(c[0]-t[0])+abs(c[1]-t[1])+abs(c[2]-t[2]) <= tol

# 1) 瓶标块: 米白/浅色区(CREAM±40)的最大连通区域外接框(粗扫描, 4px 步进)
import sys
sys.setrecursionlimit(10000)
lab = [[0]*S for _ in range(S)]
clusters = []
cid = 0
for y in range(0, S, 4):
    for x in range(0, S, 4):
        if lab[y][x] or not near(px[x, y], CREAM, 60):
            continue
        cid += 1
        stack = [(x, y)]; lab[y][x] = cid
        box = [x, y, x, y]; n = 0
        while stack:
            cx, cy = stack.pop(); n += 1
            box[0]=min(box[0],cx); box[1]=min(box[1],cy); box[2]=max(box[2],cx); box[3]=max(box[3],cy)
            for dx, dy in ((4,0),(-4,0),(0,4),(0,-4)):
                nx, ny = cx+dx, cy+dy
                if 0<=nx<S and 0<=ny<S and not lab[ny][nx] and near(px[nx, ny], CREAM, 60):
                    lab[ny][nx] = cid; stack.append((nx, ny))
        if n > 400:
            clusters.append((n, box))
clusters.sort(reverse=True)
print('浅色大块(候选瓶标):')
for n, b in clusters[:4]:
    print('  面积~%d 外接框 %s (宽%d 高%d)' % (n*16, b, b[2]-b[0], b[3]-b[1]))

# 2) 取最大浅色块作为瓶标区, 找其中的深色文字簇(与 CREAM 差>150)
if clusters:
    bx0, by0, bx1, by1 = clusters[0][1]
    # 文字 mask(瓶标内深色)
    tm = [[0]*S for _ in range(S)]
    for y in range(by0, by1+1, 2):
        for x in range(bx0, bx1+1, 2):
            if near(px[x, y], CREAM, 60):
                continue
            c = px[x, y]
            if (c[0]+c[1]+c[2]) < 420:  # 深色
                tm[y][x] = 1
    # 行投影: 找文字行(每2行统计)
    rows = []
    for y in range(by0, by1+1, 2):
        cnt = sum(tm[y][x] for x in range(bx0, bx1+1, 2))
        rows.append((y, cnt))
    # 分组连续非零行 -> 文字行块
    lines, cur = [], None
    for y, cnt in rows:
        if cnt >= 3:
            if cur is None: cur = [y, y, cnt]
            else: cur[1] = y; cur[2] = max(cur[2], cnt)
        else:
            if cur: lines.append(cur); cur = None
    if cur: lines.append(cur)
    print('瓶标内深色文字行块(y范围/最大点数):')
    for l in lines:
        y0, y1, mx = l
        # 该行的 x 范围
        xs = [x for x in range(bx0, bx1+1, 2) for yy in (range(y0, y1+1, 2)) if tm[yy][x]]
        if xs:
            print('  y %d-%d (高%d) x %d-%d 峰值%d' % (y0, y1, y1-y0, min(xs), max(xs), mx))
