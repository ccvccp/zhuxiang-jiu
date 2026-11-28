# -*- coding: utf-8 -*-
"""v5: 瓶标区(380-570)与下部字区(605-725) 高清 ASCII(2px/字符)"""
from PIL import Image

M = r'd:\网站架构设计\商品设计素材\master\zx42-classic-front.jpg'
im = Image.open(M).convert('RGB')

def dump(x0, x1, y0, y1, step=3, title=''):
    print('=== %s (x %d-%d, y %d-%d, %dpx/格) ===' % (title, x0, x1, y0, y1, step))
    crop = im.crop((x0, y0, x1, y1)).resize(((x1-x0)//step, (y1-y0)//step))
    w, h = crop.size
    cp = crop.load()
    print('     ' + ''.join(str((x0+i*step)//100 % 10) for i in range(w)))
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

# 瓶标主区(左半+全宽太宽, 分两段: 220-580)
dump(220, 580, 375, 575, 4, '瓶标主区')
# 下部规格字区
dump(250, 570, 600, 730, 3, '瓶身下部字区')
