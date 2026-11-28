#!/bin/bash
J=/var/www/zxjiu/dist/js/9206.25a350c3.js
echo '--- 线上热销卡渲染(liquor emoji 紧邻 hotThumb?):'
grep -o '.\{0,50\}hotThumb.\{0,80\}' $J | head -3
echo '--- 热销卡里是否有 img 渲染:'
grep -o 'hotCard[^}]\{0,160\}' $J | head -2
