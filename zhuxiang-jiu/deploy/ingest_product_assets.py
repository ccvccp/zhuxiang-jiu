# -*- coding: utf-8 -*-
"""产品素材入库: D:\网站素材图\产品素材库 -> d:\网站架构设计\商品设计素材
1) 复制图片并规范化文件名(清除零宽字符/多余空格)
2) PIL 读取尺寸+生成素材清单.md(供 AI 设计检索引用)"""
import os, re, shutil
from PIL import Image

SRC = r'D:\网站素材图\产品素材库'
DST = r'd:\网站架构设计\商品设计素材'
RAW = os.path.join(DST, 'raw')
os.makedirs(RAW, exist_ok=True)

def norm_name(name):
    # 去零宽字符/首尾空格/连续空格压缩
    s = name.replace('\u200b', '').replace('\ufeff', '')
    s = re.sub(r'\s+', '', s)  # 文件名内空格全部去除(中文场景无歧义)
    return s

rows, skipped = [], []
for f in sorted(os.listdir(SRC)):
    p = os.path.join(SRC, f)
    if not os.path.isfile(p):
        continue
    new = norm_name(f)
    dst = os.path.join(RAW, new)
    shutil.copyfile(p, dst)
    try:
        with Image.open(dst) as im:
            w, h = im.size
    except Exception as e:
        w = h = 0
        skipped.append((f, str(e)))
    rows.append((new, w, h, round(os.path.getsize(dst)/1024)))

# 用途标注(按名称特征)
def label(n):
    tags = []
    if '背面' in n: tags.append('瓶身背面')
    if '正面' in n or ('前面' in n): tags.append('瓶身正面')
    if '酒瓶' in n and not any(t in tags for t in ('瓶身正面','瓶身背面')): tags.append('瓶身')
    if '包装盒' in n or '盒' in n: tags.append('包装盒')
    if '全套' in n: tags.append('全套组合')
    if '便携' in n: tags.append('便携装')
    if '42' in n: tags.append('42°经典')
    if not tags: tags.append('产品实拍')
    return ' / '.join(dict.fromkeys(tags))

lines = [
    '# 商品设计素材库',
    '',
    '来源: `D:\\网站素材图\\产品素材库`(2026-10-19 入库), 共 %d 张实拍图。' % len(rows),
    '用途: 供 AI 设计(商品主图/详情图/海报/广告素材)取用底图与参考。',
    '目录: `raw/`(原始实拍, 未处理)。文件名已规范化(去空格/零宽字符)。',
    '',
    '| 文件 | 尺寸 | 大小 | 内容标注 |',
    '| --- | --- | --- | --- |',
]
for name, w, h, kb in rows:
    lines.append('| raw/%s | %dx%d | %dKB | %s |' % (name, w, h, kb, label(name)))
lines += [
    '',
    '## AI 设计使用约定',
    '- 取图路径: `d:\\网站架构设计\\商品设计素材\\raw\\<文件名>`',
    '- 实拍图含真实酒瓶/包装: 适合做图生图底图(风格迁移/换背景/扩图), 不要凭空重绘瓶标',
    '- 与商城现有品牌商品图(images/products/zz-*.jpg)风格保持一致: 米白底/深竹绿瓶/金字',
    '',
]
with open(os.path.join(DST, '素材清单.md'), 'w', encoding='utf-8') as fp:
    fp.write('\n'.join(lines))

print('入库', len(rows), '张 ->', DST)
for name, w, h, kb in rows:
    print('  %-24s %dx%d %dKB' % (name, w, h, kb))
if skipped:
    print('尺寸读取失败:', skipped)
