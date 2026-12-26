"""图片输入预处理：统一重编码，把分辨率与体积压到上游能稳定接受的范围。

用户发来的图片一律重新编码成 JPEG，原因有三个：

- 原图动辄几 MB，base64 之后更大，请求体超过网关上限会被拒收或截断，
  截断后的图在模型那边只解码得出上半部分，看起来就是"只看到一部分，其余空白"；
- 一些上游对图片分辨率有硬限制，超限会自行裁切或缩放；
- PNG 的透明通道直接丢掉会变成黑块，看起来也是一块空白。

所以这里按 EXIF 摆正方向、把透明区域合成到白底、限制最长边与总像素，
再逐级降质压缩，直到体积落在给定预算内。
"""

from __future__ import annotations

import io
import logging

logger = logging.getLogger(__name__)

try:
    from PIL import Image, ImageOps
except ImportError:  # 未安装 Pillow 时只做格式判断，不做转换
    Image = None
    ImageOps = None

PILLOW_AVAILABLE = Image is not None

SUPPORTED_IMAGE_MIMES = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/jpg",
        "image/webp",
        "image/gif",
        "image/bmp",
    }
)

MAX_SIDE = 1600  # 普通图片最长边上限
TALL_ASPECT = 2.2  # 长图判定：高 ≥ 宽 × 该值时放宽高度上限
MAX_SIDE_TALL = 2400  # 长图最长边上限（长截图按比例缩下去字会糊，给多一点高度）
MAX_PIXELS = 1_600_000  # 单张图片总像素上限
MAX_INPUT_PIXELS = 200_000_000  # JPEG 原图像素硬上限（解码时先降采样，内存可控）
MAX_INPUT_PIXELS_OTHER = 40_000_000  # 其他格式没有降采样解码，像素上限收紧，防解码吃爆内存
TARGET_BYTES = 480 * 1024  # 单张图片目标体积
MIN_TARGET_BYTES = 160 * 1024  # 单张图片预算低于此值时放弃这张图
QUALITY_STEPS = (86, 80, 72, 64)  # 质量梯度
SHRINK_STEPS = (1.0, 0.8, 0.65, 0.5, 0.4)  # 仍超标时继续缩小的比例
PASSTHROUGH_LIMIT = 256 * 1024  # 没有 Pillow 时最多原样透传这么多字节


def sniff_mime(data: bytes, *candidates: str) -> str:
    """优先按文件头判断图片类型，拿不准时再看候选声明，都不靠谱返回空串。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"BM"):
        return "image/bmp"
    for value in candidates:
        mime = str(value or "").split(";")[0].strip().lower()
        if mime in SUPPORTED_IMAGE_MIMES:
            return "image/jpeg" if mime == "image/jpg" else mime
    return ""


def prepare_image(
    data: bytes, *candidates: str, target_bytes: int = TARGET_BYTES
) -> tuple[bytes, str]:
    """把原始图片转成模型可读的 JPEG，返回 (图片字节, MIME)；失败返回 (b'', '')。"""
    if not data:
        return b"", ""
    mime = sniff_mime(data, *candidates)
    if Image is None:
        # 没有 Pillow 就没法重编码：只在体积可控时原样透传，免得把几 MB 原图塞进请求
        limit = min(target_bytes, PASSTHROUGH_LIMIT)
        if mime and mime != "image/bmp" and len(data) <= limit:
            return data, mime
        logger.warning(
            "未安装 Pillow，跳过体积或格式不受支持的图片（%d 字节）", len(data)
        )
        return b"", ""

    try:
        with Image.open(io.BytesIO(data)) as source:
            width, height = source.size
            limit = (
                MAX_INPUT_PIXELS
                if source.format == "JPEG"
                else MAX_INPUT_PIXELS_OTHER
            )
            if width * height > limit:
                logger.warning("图片分辨率过大（%dx%d），已跳过", width, height)
                return b"", ""
            # JPEG 可以在解码阶段就按 1/2、1/4、1/8 降采样，几千万像素的原图也不会吃爆内存
            _draft(source)
            flat = _flatten(source)
    except Exception:
        logger.warning(
            "图片解码失败，已跳过（%s，%d 字节）",
            mime or "未知格式",
            len(data),
            exc_info=True,
        )
        return b"", ""

    encoded = _encode(_fit(flat), max(1, int(target_bytes)))
    if not encoded:
        return b"", ""
    return encoded, "image/jpeg"


def image_dimensions(data: bytes) -> tuple[int, int]:
    """读取图片宽高，读不出来时返回 (0, 0)。"""
    if Image is None or not data:
        return 0, 0
    try:
        with Image.open(io.BytesIO(data)) as source:
            return int(source.size[0]), int(source.size[1])
    except Exception:
        return 0, 0


def _draft(source) -> None:
    """JPEG 解码前先按需要降采样；其他格式或过小的图会自动跳过。"""
    width, height = source.size
    pixels = width * height
    if pixels <= MAX_PIXELS:
        return
    scale = (MAX_PIXELS / float(pixels)) ** 0.5
    try:
        source.draft(
            "RGB", (max(1, round(width * scale)), max(1, round(height * scale)))
        )
    except Exception:
        logger.debug("图片降采样解码不可用", exc_info=True)


def _flatten(source) -> "Image.Image":
    """按 EXIF 摆正、透明区域合成白底，并统一成 RGB。"""
    try:
        img = ImageOps.exif_transpose(source)
    except Exception:  # EXIF 损坏时忽略，不影响后续处理
        img = source
    if img.mode == "P" and "transparency" in img.info:
        img = img.convert("RGBA")
    if img.mode in ("RGBA", "LA", "PA"):
        rgba = img.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, (255, 255, 255))
        canvas.paste(rgba, mask=rgba.getchannel("A"))
        return canvas
    return img.convert("RGB")


def _fit(img: "Image.Image") -> "Image.Image":
    """把图片缩到分辨率上限之内，保持长宽比。"""
    width, height = img.size
    if width <= 0 or height <= 0:
        return img
    side = MAX_SIDE_TALL if height >= width * TALL_ASPECT else MAX_SIDE
    scale = min(
        1.0,
        side / max(width, height),
        (MAX_PIXELS / float(width * height)) ** 0.5,
    )
    if scale >= 0.999:
        return img
    size = (max(1, round(width * scale)), max(1, round(height * scale)))
    if size == img.size:
        return img
    return img.resize(size, Image.LANCZOS)


def _encode(img: "Image.Image", target_bytes: int) -> bytes:
    """逐级降质（必要时再缩小尺寸）压到目标体积内；实在压不动就返回最小的一份。"""
    best = b""
    current = img
    for shrink in SHRINK_STEPS:
        candidate = current if shrink >= 1.0 else _resize(current, shrink)
        for quality in QUALITY_STEPS:
            data = _jpeg(candidate, quality)
            if not data:
                continue
            if not best or len(data) < len(best):
                best = data
            if len(data) <= target_bytes:
                return data
        if _too_small(candidate):
            break
    return best


def _resize(img: "Image.Image", factor: float) -> "Image.Image":
    width, height = img.size
    if min(width, height) * factor < 32:
        return img
    size = (max(1, int(width * factor)), max(1, int(height * factor)))
    return img.resize(size, Image.LANCZOS)


def _too_small(img: "Image.Image") -> bool:
    """太小就不再缩小，否则图会糊到没意义。"""
    width, height = img.size
    return min(width, height) <= 256 or width * height <= 120_000


def _jpeg(img: "Image.Image", quality: int) -> bytes:
    buffer = io.BytesIO()
    try:
        img.save(buffer, format="JPEG", quality=quality, optimize=True)
    except Exception:
        logger.warning("图片编码失败", exc_info=True)
        return b""
    return buffer.getvalue()
