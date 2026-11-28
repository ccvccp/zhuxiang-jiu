#!/bin/bash
CSS=/var/www/zxjiu/dist/css/9206.2c32b89a8e11e20882b6.css
echo '--- hotThumb 上下文(前后80字符):'
grep -o '.\{0,80\}hotThumb.\{0,120\}' $CSS | head -5
echo '--- heroImg 上下文:'
grep -o '.\{0,60\}heroImg.\{0,140\}' $CSS | head -5
