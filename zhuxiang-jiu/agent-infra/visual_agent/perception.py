"""感知增强层——确定性视觉处理(零 VLM 依赖)

复用已有资产:
    - OCR: deploy/ocr-one.ps1(WinRT OCR, 支付宝截图审查 6/6 验证态, PIL 2x 放大)
    - 指纹: PIL dHash(感知哈希), P2 以图搜酒的地基
纪律(error-handling): 任一子步骤失败 fail-soft 降级, 不中断管线;
OCR 失败只影响置信度惩罚, 不产生异常。
"""
from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path
from typing import Any

try:  # PIL 可选(仅指纹功能依赖)
    from PIL import Image  # type: ignore
except ImportError:  # pragma: no cover
    Image = None

_REPO_ROOT = Path(__file__).resolve().parents[2]  # zhuxiang-jiu/


def default_ocr_script() -> str:
    return str(_REPO_ROOT / "deploy" / "ocr-one.ps1")


def default_ocr_words_script() -> str:
    """词级 OCR 脚本(P1: PII 区域定位用, 输出 JSON+坐标)"""
    return str(_REPO_ROOT / "deploy" / "ocr-words.ps1")


def ocr_words(path: str | os.PathLike, ocr_script: str | None = None,
              timeout: int = 180) -> list[dict[str, Any]]:
    """词级 OCR -> [{text,x,y,w,h}, ...](fail-soft: 失败返回 [])

    坐标已由脚本端 /2 映射回原图尺寸; PS5 单元素数组 JSON 退化
    为对象的坑在 Python 侧归一化。
    """
    import json as _json

    script = ocr_script or default_ocr_words_script()
    if not os.path.isfile(script):
        return []
    img = str(path).replace("'", "''")
    scr = script.replace("'", "''")
    cmd = [
        "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
        ("[Console]::OutputEncoding=[Text.UTF8Encoding]::new(); "
         f"& '{scr}' -Path '{img}'"),
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return []
    if r.returncode != 0:
        return []
    raw = r.stdout
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        text = raw.decode("gbk", errors="replace").strip()
    if not text:
        return []
    try:
        data = _json.loads(text)
    except ValueError:
        return []
    if isinstance(data, dict):  # PS5 单元素数组退化
        data = [data]
    out = []
    for wd in data:
        if not isinstance(wd, dict) or "text" not in wd:
            continue
        out.append({"text": str(wd.get("text", "")),
                    "x": float(wd.get("x", 0)), "y": float(wd.get("y", 0)),
                    "w": float(wd.get("w", 0)), "h": float(wd.get("h", 0))})
    return out


def sha256_file(path: str | os.PathLike, chunk: int = 1 << 16) -> str:
    """文件 SHA-256(审计红线: 只存哈希不存原图)"""
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        while True:
            b = fp.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def dhash(path: str | os.PathLike, size: int = 8) -> str:
    """dHash 感知指纹(十六进制): 相近图像汉明距离小, 可容忍压缩/轻微裁剪"""
    if Image is None:
        return ""
    with Image.open(path) as im:
        g = im.convert("L").resize((size + 1, size))
        px = list(g.getdata())
    bits = []
    for r in range(size):
        row = px[r * (size + 1):(r + 1) * (size + 1)]
        bits.extend(1 if row[c] > row[c + 1] else 0 for c in range(size))
    return f"{int(''.join(map(str, bits)), 2):0{size * size // 4}x}"


def hamming_distance(h1: str, h2: str) -> int | None:
    """等长十六进制指纹汉明距离; 长度不等返回 None"""
    if not h1 or not h2 or len(h1) != len(h2):
        return None
    return bin(int(h1, 16) ^ int(h2, 16)).count("1")


def color_hist(path: str | os.PathLike,
               bins: int = 4) -> list[float] | None:
    """RGB 颜色直方图签名(bins^3 维, 归一化)

    用途: 同模板商品图 dHash 全等时提供第二判据(族间色差~0.17 可分,
    族内模板孪生~0.002 不可分, 见 2026-10-19 实测)。
    """
    if Image is None:
        return None
    try:
        with Image.open(path) as im:
            rgb = im.convert("RGB").resize((64, 64))
            h = [0.0] * (bins ** 3)
            m = 256 // bins
            for r, g, b in rgb.getdata():
                h[(r // m) * bins * bins + (g // m) * bins + (b // m)] += 1
    except Exception:
        return None
    n = sum(h)
    return [round(x / n, 6) for x in h] if n else None


def color_distance(a: list[float] | None,
                   b: list[float] | None) -> float | None:
    """直方图 L1 距离的一半(0=全同, 1=全异); 任一缺失返回 None"""
    if not a or not b or len(a) != len(b):
        return None
    return round(0.5 * sum(abs(x - y) for x, y in zip(a, b)), 6)


def ocr_image(path: str | os.PathLike, ocr_script: str | None = None,
              timeout: int = 180) -> str:
    """调用 WinRT OCR 管线(fail-soft: 任何失败返回 "")

    编码防御(PS5 教训): 请求 UTF-8 控制台输出, 并在 Python 侧做
    utf-8 -> gbk 双解码兜底, 中文截图文本不吃码。
    """
    script = ocr_script or default_ocr_script()
    if not os.path.isfile(script):
        return ""
    img = str(path).replace("'", "''")
    scr = script.replace("'", "''")
    cmd = [
        "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
        ("[Console]::OutputEncoding=[Text.UTF8Encoding]::new(); "
         f"& '{scr}' -Path '{img}'"),
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if r.returncode != 0:
        return ""
    raw = r.stdout
    try:
        return raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return raw.decode("gbk", errors="replace").strip()


def perceive(path: str | os.PathLike, ocr_script: str | None = None,
             run_ocr: bool = True) -> dict[str, Any]:
    """感知层入口: 哈希 + 指纹 + OCR 文本(全部 fail-soft)"""
    abspath = os.path.abspath(str(path))
    out: dict[str, Any] = {
        "image_path": abspath,
        "image_sha256": "",
        "phash": "",
        "ocr_text": "",
        "ocr_ok": False,
        "ocr_error": "",
    }
    if not os.path.isfile(abspath):
        out["ocr_error"] = "file_not_found"
        return out
    try:
        out["image_sha256"] = sha256_file(abspath)
    except OSError as e:
        out["ocr_error"] = f"sha256_fail:{e}"
    try:
        out["phash"] = dhash(abspath)
    except Exception as e:  # PIL 打开坏图等
        out["phash"] = ""
        out.setdefault("ocr_error", f"phash_fail:{e}")
    if run_ocr:
        text = ocr_image(abspath, ocr_script)
        out["ocr_text"] = text
        out["ocr_ok"] = bool(text)
        if not text:
            out["ocr_error"] = out["ocr_error"] or "ocr_empty"
    else:
        out["ocr_error"] = "ocr_skipped"
    return out
