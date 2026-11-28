# -*- coding: utf-8 -*-
"""42°经典详情图集素材: 背面/瓶及盒/全套包装 -> 米白底800x800(与主图同管线)
# [进化 2026-10-19] 抠图用逐行背景建模+软阈值(灰渐变棚拍), 源自 make_zx42_master 验证态
"""
from PIL import Image, ImageFilter
import os, re

SRC = r'd:\网站架构设计\商品设计素材\raw'
OUT = r'd:\网站架构设计\商品设计素材\master'
CREAM = (244, 241, 230)
T1, T2 = 42, 96

JOBS = [
    # (源文件, 输出名, 内容说明)
    ('42°经典酒瓶背面.jpg', 'zx42-classic-back.jpg', '瓶身背面'),
    ('酒瓶及盒.jpg',        'zx42-classic-box.jpg', '瓶+包装盒'),
    ('全套包装含酒瓶.jpg',  'zx42-classic-fullset.jpg', '全套包装'),
]

def norm(fn):  # 素材清单规范: 文件名无空格/零宽字符
    return re.sub(r'\s+', '', fn.replace('\u200b', ''))

def cutout(src_path):
    im = Image.open(src_path).convert('RGB')
    w, h = im.size
    px = im.load()
    def med(v): v = sorted(v); return v[len(v)//2]
    bg = []
    for y in range(h):
        bg.append((med([px[x, y] for x in range(0, 14)]),
                   med([px[x, y] for x in range(w-14, w)])))
    mask = Image.new('L', (w, h), 0)
    mp = mask.load()
    for y in range(h):
        bl, br = bg[y]
        for x in range(w):
            c = px[x, y]
            d = min(abs(c[0]-bl[0])+abs(c[1]-bl[1])+abs(c[2]-bl[2]),
                    abs(c[0]-br[0])+abs(c[1]-br[1])+abs(c[2]-br[2]))
            mp[x, y] = 0 if d <= T1 else 255 if d >= T2 else int((d-T1)*255/(T2-T1))
    mask = mask.filter(ImageFilter.GaussianBlur(1.2))
    bbox = mask.point(lambda v: 255 if v > 128 else 0).getbbox()
    if not bbox:
        return None, None, None
    return im.crop(bbox), mask.crop(bbox), bbox

for src, out, desc in JOBS:
    p = os.path.join(SRC, norm(src))
    cut, mcut, bbox = cutout(p)
    if cut is None:
        print('!! %s 未检出主体, 跳过' % src); continue
    cw, ch = cut.size
    S = 800
    # 竖图按高90%, 横图按宽92%, 主体完整居中
    scale = min(S*0.92/cw, S*0.90/ch) if ch > cw else min(S*0.90/ch, S*0.92/cw)
    nw, nh = max(1, int(cw*scale)), max(1, int(ch*scale))
    cut = cut.resize((nw, nh), Image.LANCZOS)
    mcut = mcut.resize((nw, nh), Image.LANCZOS)
    canvas = Image.new('RGB', (S, S), CREAM)
    canvas.paste(cut, ((S-nw)//2, (S-nh)//2), mcut)
    dst = os.path.join(OUT, out)
    canvas.save(dst, quality=90)
    cp = canvas.load()
    edges = [cp[x, 2] for x in range(0, S, 40)] + [cp[2, y] for y in range(0, S, 40)]
    bad = sum(1 for c in edges if abs(c[0]-CREAM[0])+abs(c[1]-CREAM[1])+abs(c[2]-CREAM[2]) > 30)
    print('%s <- %s 主体%d×%d 边缘异常%d/%d %dKB' % (
        out, src, cw, ch, bad, len(edges), os.path.getsize(dst)//1024))
