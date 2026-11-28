#!/bin/bash
CSS=/var/www/zxjiu/dist/css/9206.2c32b89a8e11e20882b6.css
echo '--- hotThumb 类名与规则:'
grep -o '\.hotThumb[^{]*{[^}]*}' $CSS | head -4
echo '--- heroImg 类名与规则:'
grep -o '\.heroImg[^{]*{[^}]*}' $CSS | head -4
echo '--- heroBox:'
grep -o '\.heroBox[^{]*{[^}]*}' $CSS | head -3
echo '--- hotCard/hotName:'
grep -o '\.hotCard[^{]*{[^}]*}' $CSS | head -2
grep -o '\.hotName[^{]*{[^}]*}' $CSS | head -2
echo '--- taro-image 相关:'
grep -o 'taro-image[^{,]*' $CSS | sort -u | head -6
