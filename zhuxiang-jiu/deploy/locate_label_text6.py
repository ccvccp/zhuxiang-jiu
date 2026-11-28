# -*- coding: utf-8 -*-
"""v6: 高清读取两个疑似度数区(2px/格)"""
from PIL import Image

M = r'd:\网站架构设计\商品设计素材\master\zx42-classic-front.jpg'
im = Image.open(M).convert('RGB')

def dump(x0, x1, y0, y1, step=2, title=''):
    print('=== %s ===' % title)
    crop = im.crop((x0, y0, x1, y1)).resize (((x1-x0)//step, (y1-y0)//step))
    w, h = crop.size
    cp = crop.load()
    print('     ' + ''.join(str((x0+i*step)//10 % 10) for i in range(w)))
    for j in range(h):
        row = ''
        for i in range(w):
            r, g, b = cp[i, j]
            tot = r+g+b
            if tot > 690: row += '.'
            elif tot > 560: row += ':'
            elif tot < 300: row += '#'
            elif r > g+25 and r > b+25: row += 'r'
            else: row += '='
        print('%4d ' % (y0+j*step) + row)

dump(285, 565, 548, 578, 2, '信息行1 y548-578')
dump(330, 480, 618, 658, 2, '红字块 y618-658')
