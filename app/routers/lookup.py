"""反查：按原图编号，用一张裁图或其矩形片段找回对应的已提交裁图。

比对规则（详见 /docs）：
- 输入 PNG 按 Pillow 解码为 RGBA 像素，与每张已提交裁图**解码后的 RGBA 像素**逐字节精确比对；
  不做缩放、不做容差，因此整张裁图或从裁图上原样截出的矩形片段都能命中。
- 停用（410）的裁图同样参与比对。
- 匹配范围是该原图下的全部裁图；裁图之间同为逐像素比对。
- 只命中一处 -> 返回裁图编号、命中区域左上角在裁图中的像素坐标、链接状态；
  同一张裁图内多处命中，或命中多张裁图 -> 无法唯一定位；零处 -> 未找到。

并发约定：
- 比对过程**不持有写锁**，出图与补画遮挡不必等比对结束；
- 比对期间新提交的裁图会被下一轮快照纳入；
- 匹配结论与链接状态取自返回前最后一次快照（同一次核对的已提交记录）。
"""
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile

from .. import services
from ..database import get_db
from ..schemas import CropMatchOut

router = APIRouter(tags=["lookup"])

# 比对期间持续有新裁图提交时，最多重新取快照的轮数；超过后以最后一轮快照为准，
# 保证结果始终对应“返回前同一次核对到的已提交记录”，不会被无限写入拖住。
MAX_SNAPSHOT_PASSES = 10


def _snapshot_crops(conn, image_id: str) -> list:
    """取该原图全部裁图（含停用）的一致快照。

    SQLite 的单条 SELECT 本身就在一个读事务里执行，看到的是同一时刻的已提交记录；
    这里不显式 BEGIN，避免与连接上可能存在的隐式事务冲突。
    """
    return conn.execute(
        "SELECT id, file_path, active, created_at FROM crops "
        "WHERE image_id = ? ORDER BY created_at, rowid",
        (image_id,),
    ).fetchall()


def _signature(rows) -> tuple:
    """快照指纹：裁图 id 集合与各自的链接状态。指纹不变即认为核对已稳定。"""
    return tuple((row["id"], row["active"]) for row in rows)


def _decode_upload(file: UploadFile) -> tuple[int, int, bytes]:
    """校验并解码上传的 PNG 片段，返回 (宽, 高, RGBA 字节)。"""
    if (file.content_type or "").lower() not in ("image/png", "application/octet-stream"):
        raise HTTPException(status_code=400, detail="只接受 PNG（content-type 应为 image/png）")

    raw = file.file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="上传文件为空")

    import io

    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(raw)) as probe:
            probe.verify()
        with Image.open(io.BytesIO(raw)) as probe:
            if probe.format != "PNG":
                raise HTTPException(status_code=400, detail="文件内容不是 PNG 格式")
            width, height = probe.size
        _, _, frag_bytes = services.decode_png_rgba(raw)
    except UnidentifiedImageError:
        raise HTTPException(status_code=400, detail="无法识别的图片文件，要求 PNG")

    return width, height, frag_bytes


def _match_positions(row, frag_w: int, frag_h: int, frag_bytes: bytes) -> list[tuple[int, int]]:
    """读取一张已提交裁图的像素并返回片段命中的全部位置（最多判定到 2 处）。"""
    try:
        crop_w, crop_h, crop_bytes = services.load_crop_rgba(services.crop_path(row["id"]))
    except (FileNotFoundError, OSError):
        # 已提交记录但文件缺失：无法比对，不参与命中
        return []
    return services.find_fragment_positions(
        crop_w, crop_h, crop_bytes, frag_w, frag_h, frag_bytes
    )


@router.post(
    "/images/{image_id}/crop-lookup",
    response_model=CropMatchOut,
    summary="按原图编号反查：这张 PNG 截自哪张裁图",
    description=(
        "上传整张裁图或从裁图上原样截出的矩形片段（PNG），"
        "按解码后的 RGBA 像素与该原图下**全部裁图（含已停用）**精确比对。\n\n"
        "- `unique`：只命中一处，返回 `crop_id`、命中区域左上角在裁图中的像素坐标 `offset_x/offset_y`、"
        "以及该裁图当前的下载链接状态 `link_status`；\n"
        "- `ambiguous`：同一张裁图内多处命中，或命中多张裁图，返回全部候选 `candidates`；\n"
        "- `not_found`：零处命中。\n\n"
        "比对不持有写锁，出图 / 补画遮挡无需等比对结束；"
        "比对期间新提交的裁图会纳入判断，结论与链接状态以返回前同一次核对的记录快照为准。"
    ),
)
def lookup_crop(image_id: str, file: UploadFile = File(..., description="整张裁图或其矩形片段（PNG）"),
                conn=Depends(get_db)):
    image = conn.execute("SELECT id FROM images WHERE id = ?", (image_id,)).fetchone()
    if image is None:
        raise HTTPException(status_code=404, detail=f"图片 {image_id} 不存在")

    frag_w, frag_h, frag_bytes = _decode_upload(file)

    # crop_id -> 命中位置列表（每张裁图最多记 2 处，足以区分“唯一 / 多处”）
    compared: dict[str, list[tuple[int, int]]] = {}
    rows = []
    for _ in range(MAX_SNAPSHOT_PASSES):
        rows = _snapshot_crops(conn, image_id)
        pending = [r for r in rows if r["id"] not in compared]
        if not pending:
            # 没有新记录需要比对：再取一次快照，确认 id 集合与链接状态都没变才定稿
            if _signature(_snapshot_crops(conn, image_id)) == _signature(rows):
                break
            continue
        for row in pending:
            compared[row["id"]] = _match_positions(row, frag_w, frag_h, frag_bytes)
    else:
        # 写入一直不断：取最终快照，把尚未比对的记录补齐，结论仍以这份快照为准
        rows = _snapshot_crops(conn, image_id)
        for row in rows:
            if row["id"] not in compared:
                compared[row["id"]] = _match_positions(row, frag_w, frag_h, frag_bytes)

    # 匹配结论与链接状态都取自上面最后一次快照 rows（同一次核对到的已提交记录）
    hits: list[tuple[str, int, int]] = []
    for row in rows:
        for (offset_x, offset_y) in compared.get(row["id"], []):
            hits.append((row["id"], offset_x, offset_y))

    if len(hits) == 1:
        crop_id, offset_x, offset_y = hits[0]
        row = next(r for r in rows if r["id"] == crop_id)
        link_status = "active" if row["active"] else "inactive"
        message = (
            f"唯一命中裁图 {crop_id}，命中区域在裁图中左上角为 ({offset_x}, {offset_y})；"
            + ("链接可用，无需换图。" if row["active"] else "该裁图链接已停用，需要换图。")
        )
        return CropMatchOut(
            image_id=image_id,
            status="unique",
            crop_id=crop_id,
            offset_x=offset_x,
            offset_y=offset_y,
            link_status=link_status,
            message=message,
        )

    if len(hits) > 1:
        candidate_ids: list[str] = []
        for row in rows:
            if compared.get(row["id"]) and row["id"] not in candidate_ids:
                candidate_ids.append(row["id"])
        detail = (
            "同一张裁图内命中多处"
            if len(candidate_ids) == 1
            else f"命中 {len(candidate_ids)} 张裁图"
        )
        return CropMatchOut(
            image_id=image_id,
            status="ambiguous",
            candidates=candidate_ids,
            message=f"{detail}，无法唯一定位。",
        )

    return CropMatchOut(
        image_id=image_id,
        status="not_found",
        message="该原图的全部裁图（含已停用）中均未找到相同像素区域。",
    )
