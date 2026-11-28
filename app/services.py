"""Pillow 图像处理与核心业务逻辑。

坐标约定（与 /docs 一致）：
- 所有 x/y/width/height 均为**原图像素坐标**，原点在左上角。
- 遮挡框、裁切框都落在原图坐标系内。
- 处理顺序固定：先把当前全部不透明遮挡色块画到原图上 -> 再裁 -> 再缩放到输出尺寸。
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image

from .config import CROPS_DIR, IMAGES_DIR

HEX_COLOR_RE = re.compile(r"^#?[0-9a-fA-F]{6}$")


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id() -> str:
    return uuid.uuid4().hex


def parse_hex_color(raw: str | None) -> tuple[int, int, int]:
    """解析 #RRGGBB，默认纯黑。遮挡一律不透明。"""
    if raw is None or raw.strip() == "":
        return (0, 0, 0)
    value = raw.strip()
    if not HEX_COLOR_RE.match(value):
        raise ValueError("color 必须是 #RRGGBB 六位十六进制颜色，例如 #FF0000")
    value = value.lstrip("#")
    return (int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16))


def validate_box(x: int, y: int, width: int, height: int,
                 img_w: int, img_h: int, label: str) -> None:
    """校验一个框：整数、正尺寸、完全落在原图内（含边缘）。"""
    for name, val in (("x", x), ("y", y), ("width", width), ("height", height)):
        if not isinstance(val, int):
            raise ValueError(f"{label} 的 {name} 必须是整数")
    if width <= 0 or height <= 0:
        raise ValueError(f"{label} 的 width/height 必须为正整数")
    if x < 0 or y < 0:
        raise ValueError(f"{label} 的 x/y 不能为负数")
    if x + width > img_w or y + height > img_h:
        raise ValueError(
            f"{label} 超出原图范围（原图 {img_w}x{img_h}，框右/下边界到 {x + width}/{y + height}）"
        )


def image_path(image_id: str) -> Path:
    return IMAGES_DIR / f"{image_id}.png"


def crop_path(crop_id: str) -> Path:
    return CROPS_DIR / f"{crop_id}.png"


def open_original(image_id: str) -> Image.Image:
    """打开原图并统一为 RGBA，保证色块填充与原图模式无关。"""
    return Image.open(image_path(image_id)).convert("RGBA")


def render_with_occlusions(img: Image.Image, occlusions: list[tuple]) -> Image.Image:
    """在图上按记录顺序画全部不透明遮挡色块。

    occlusions 元素为 (x, y, width, height, color_hex)。
    用 ImageDraw.rectangle 直接覆盖像素，alpha 恒为 255。
    """
    from PIL import ImageDraw

    canvas = img.copy()
    draw = ImageDraw.Draw(canvas)
    for x, y, w, h, color_hex in occlusions:
        r, g, b = parse_hex_color(color_hex)
        # inclusive 边界（width/height 为正），不透明实心块
        draw.rectangle([x, y, x + w - 1, y + h - 1], fill=(r, g, b, 255))
    return canvas


def list_occlusions(conn, image_id: str) -> list[tuple]:
    rows = conn.execute(
        "SELECT x, y, width, height, color FROM occlusions WHERE image_id = ? ORDER BY id",
        (image_id,),
    ).fetchall()
    return [(r["x"], r["y"], r["width"], r["height"], r["color"]) for r in rows]


# ---------------------------------------------------------------------------
# 补遮挡框：只停用“裁入了新框中原先没盖住的像素”的旧裁图
# ---------------------------------------------------------------------------

def _covered_mask(size: tuple[int, int], boxes: list[tuple[int, int, int, int]]) -> Image.Image:
    """根据框列表生成单通道覆盖掩膜（已盖住像素 = 255）。"""
    from PIL import ImageDraw

    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    for x, y, w, h in boxes:
        draw.rectangle([x, y, x + w - 1, y + h - 1], fill=255)
    return mask


def find_newly_covered_pixels(image_size: tuple[int, int],
                              existing_boxes: list[tuple[int, int, int, int]],
                              new_box: tuple[int, int, int, int]) -> Image.Image:
    """返回单通道掩膜：新框里原先没被任何旧遮挡框盖住的像素（即本次“新盖住”的像素）。"""
    old_covered = _covered_mask(image_size, existing_boxes)
    new_mask = _covered_mask(image_size, [new_box])
    # 新框像素 - 旧已覆盖像素
    from PIL import ImageChops

    return ImageChops.subtract(new_mask, old_covered)


def crop_intersects_mask(crop: dict, newly_mask: Image.Image) -> bool:
    """判断某旧裁图的裁切区域（原图像素）是否包含任一“新盖住”的像素。"""
    region = newly_mask.crop((crop["x"], crop["y"],
                              crop["x"] + crop["width"], crop["y"] + crop["height"]))
    return region.getbbox() is not None


def deactivate_affected_crops(conn, image_id: str,
                              newly_mask: Image.Image) -> list[str]:
    """停用受影响的 active 裁图，返回被停用的 crop_id 列表。"""
    rows = conn.execute(
        "SELECT id, x, y, width, height FROM crops WHERE image_id = ? AND active = 1",
        (image_id,),
    ).fetchall()
    deactivated: list[str] = []
    for row in rows:
        crop = {"x": row["x"], "y": row["y"], "width": row["width"], "height": row["height"]}
        if crop_intersects_mask(crop, newly_mask):
            conn.execute(
                "UPDATE crops SET active = 0, deactivated_at = ?, "
                "deactivate_reason = 'new_occlusion_uncovered_pixels' WHERE id = ?",
                (utcnow_iso(), row["id"]),
            )
            deactivated.append(row["id"])
    return deactivated


def render_crop_image(image_id: str,
                      occlusions: list[tuple],
                      crop_box: tuple[int, int, int, int],
                      out_size: tuple[int, int]) -> tuple[str, Path]:
    """完整出图管线并写入 PNG 文件，返回 (crop_id, 文件路径)。"""
    x, y, w, h = crop_box
    out_w, out_h = out_size

    original = open_original(image_id)
    occluded = render_with_occlusions(original, occlusions)
    cropped = occluded.crop((x, y, x + w, y + h))
    # LANCZOS 适合照片缩放；输出尺寸与裁切尺寸相同时等比例拷贝
    if (out_w, out_h) != (w, h):
        cropped = cropped.resize((out_w, out_h), Image.Resampling.LANCZOS)

    crop_id = new_id()
    path = crop_path(crop_id)
    cropped.save(path, format="PNG")
    return crop_id, path


# ---------------------------------------------------------------------------
# 反查：拿一张裁图（或其矩形片段）按原图编号找出它来自哪张裁图
# ---------------------------------------------------------------------------

# 每张裁图最多记录这么多处命中：判定“唯一 / 多处”只需知道是否达到 2 处，
# 提前截断可避免纯色裁图上无意义的全图枚举。
MATCH_POSITION_LIMIT = 2


def decode_png_rgba(raw: bytes) -> tuple[int, int, bytes]:
    """按 PNG 解码为 RGBA 像素，返回 (宽, 高, 紧凑字节)。

    统一转 RGBA 后再取 tobytes()，保证与裁图文件解码后的像素字节一一对应。
    """
    import io

    with Image.open(io.BytesIO(raw)) as im:
        im.load()
        rgba = im.convert("RGBA")
        return rgba.width, rgba.height, rgba.tobytes()


def load_crop_rgba(path: Path) -> tuple[int, int, bytes]:
    """读取一张已提交裁图的解码后 RGBA 像素（宽, 高, 字节）。"""
    with Image.open(path) as im:
        im.load()
        rgba = im.convert("RGBA")
        return rgba.width, rgba.height, rgba.tobytes()


def find_fragment_positions(crop_w: int, crop_h: int, crop_bytes: bytes,
                            frag_w: int, frag_h: int, frag_bytes: bytes,
                            limit: int = MATCH_POSITION_LIMIT) -> list[tuple[int, int]]:
    """在裁图像素中精确查找片段左上角的所有位置（像素坐标）。

    纯字节比较：先把片段首行当成 needle 在裁图每一行里找候选，再逐行核对剩余部分，
    因此完全按解码后的 RGBA 像素做精确匹配，不做任何容差或缩放。
    找到 `limit` 处即停止（判定多处命中足够）。
    """
    if frag_w > crop_w or frag_h > crop_h:
        return []

    stride = crop_w * 4
    fstride = frag_w * 4
    first_row = frag_bytes[:fstride]
    positions: list[tuple[int, int]] = []

    for y in range(crop_h - frag_h + 1):
        row_start = y * stride
        row = crop_bytes[row_start:row_start + stride]
        search_from = 0
        while True:
            byte_x = row.find(first_row, search_from)
            if byte_x < 0:
                break
            search_from = byte_x + 1
            if byte_x % 4 != 0:  # 必须落在像素边界上
                continue
            x = byte_x // 4
            if x > crop_w - frag_w:
                continue
            if frag_h > 1:
                matched = True
                for dy in range(1, frag_h):
                    c_off = (y + dy) * stride + byte_x
                    f_off = dy * fstride
                    if crop_bytes[c_off:c_off + fstride] != frag_bytes[f_off:f_off + fstride]:
                        matched = False
                        break
                if not matched:
                    continue
            positions.append((x, y))
            if len(positions) >= limit:
                return positions
    return positions
