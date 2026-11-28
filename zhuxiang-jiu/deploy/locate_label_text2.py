# -*- coding: utf-8 -*-
"""v2: 非触边浅色块=瓶标, 其内深色文字行定位"""
from PIL import Image

M = r'd:\网站架构设计\商品设计素材\master\zx42-classic-front.jpg'
im = Image.open(M).convert('RGB')
S = 800
px = im.load()
CREAM = (244, 241, 230)
def near(c, t, tol): return abs(c[0]-t[0])+abs(c[1]-t[1])+abs(c[2]-t[2]) <= tol

STEP = 3
lab = {}
clusters = []
cid = 0
for y in range(0, S, STEP):
    for x in range(0, S, STEP):
        if (x, y) in lab or not near(px[x, y], CREAM, 60):
            continue
        cid += 1
        stack = [(x, y)]; lab[(x, y)] = cid
        box = [x, y, x, y]; n = 0; touch = False
        while stack:
            cx, cy = stack.pop(); n += 1
            if cx in (0, S-STEP) or cy in (0, S-STEP): touch = True
            box[0]=min(box[0],cx); box[1]=min(box[1],cy); box[2]=max(box[2],cx); box[3]=max(box[3],cy)
            for dx, dy in ((STEP,0),(-STEP,0),(0,STEP),(0,-STEP)):
                nx, ny = cx+dx, cy+dy
                if 0<=nx<S and 0<=ny<S and (nx,ny) not in lab and near(px[nx, ny], CREAM, 60):
                    lab[(nx, ny)] = cid; stack.append((nx, ny))
        if not touch and n > 500:
            clusters.append((n*STEP*STEP, box))
clusters.sort(reverse=True)
print('非触边浅色块(瓶标候选):')
for n, b in clusters[:3]:
    print('  面积~%d 外接框 %s 宽%d 高%d' % (n, b, b[2]-b[0], b[3]-b[1]))

if not clusters:
    print('!! 未找到瓶标'); raise SystemExit

bx0, by0, bx1, by1 = clusters[0][1]
bx0 = max(0, bx0-2); by0 = max(0, by0-2); bx1 = min(S-1, bx1+2); by1 = min(S-1, by1+2)
# 瓶标内深色文字行(2px 扫描)
lines, cur = [], None
for y in range(by0, by1+1, 2):
    xs = [x for x in range(bx0, bx1+1, 2)
          if not near(px[x, y], CREAM, 90) and sum(px[x, y]) < 480]
    if len(xs) >= 2:
        if cur is None: cur = [y, y, min(xs), max(xs), len(xs)]
        else:
            cur[1] = y; cur[2] = min(cur[2], min(xs)); cur[3] = max(cur[3], max(xs)); cur[4] = max(cur[4], len(xs))
    else:
        if cur: lines.append(cur); cur = None
if cur: lines.append(cur)
print('瓶标内深色文字行块:')
for y0, y1, x0, x1, mx in lines:
    print('  y %d-%d (高%d) x %d-%d (宽%d) 密度峰%d' % (y0, y1, y1-y0, x0, x1, x1-x0, mx))
