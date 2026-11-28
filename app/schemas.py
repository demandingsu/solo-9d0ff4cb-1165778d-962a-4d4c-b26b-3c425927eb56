"""Pydantic 请求与响应模型（坐标全部基于原图像素）。"""
from typing import Literal

from pydantic import BaseModel, Field


class OcclusionIn(BaseModel):
    x: int = Field(..., ge=0, description="遮挡框左上角 X（原图像素）")
    y: int = Field(..., ge=0, description="遮挡框左上角 Y（原图像素）")
    width: int = Field(..., gt=0, description="遮挡框宽（像素，正整数）")
    height: int = Field(..., gt=0, description="遮挡框高（像素，正整数）")
    color: str | None = Field(None, description="#RRGGBB 不透明色块颜色，缺省黑色")


class CropIn(BaseModel):
    x: int = Field(..., ge=0, description="裁切框左上角 X（原图像素）")
    y: int = Field(..., ge=0, description="裁切框左上角 Y（原图像素）")
    width: int = Field(..., gt=0, description="裁切框宽（原图像素）")
    height: int = Field(..., gt=0, description="裁切框高（原图像素）")
    out_width: int = Field(..., gt=0, description="输出 PNG 宽（像素）")
    out_height: int = Field(..., gt=0, description="输出 PNG 高（像素）")


class ImageOut(BaseModel):
    id: str
    filename: str
    width: int
    height: int
    created_at: str


class OcclusionOut(BaseModel):
    id: int
    image_id: str
    x: int
    y: int
    width: int
    height: int
    color: str
    created_at: str
    newly_covered_pixels: int = Field(..., description="本次新框中原先没被盖住的像素数")
    deactivated_crop_ids: list[str] = Field(..., description="因此停用下载链接的旧裁图")


class CropOut(BaseModel):
    id: str
    image_id: str
    x: int
    y: int
    width: int
    height: int
    out_width: int
    out_height: int
    active: bool
    deactivate_reason: str | None
    created_at: str
    download_url: str


class CropListItem(BaseModel):
    id: str
    x: int
    y: int
    width: int
    height: int
    out_width: int
    out_height: int
    active: bool
    deactivate_reason: str | None
    created_at: str
    download_url: str


class CropMatchOut(BaseModel):
    """按原图反查裁图的命中结果：唯一命中 / 多处命中 / 未找到。"""

    image_id: str = Field(..., description="被反查的原图 id")
    status: Literal["unique", "ambiguous", "not_found"] = Field(
        ..., description="unique=唯一命中；ambiguous=同图多处或多图命中，无法唯一定位；not_found=未找到"
    )
    crop_id: str | None = Field(None, description="status=unique 时命中的裁图 id")
    offset_x: int | None = Field(
        None, description="status=unique 时，片段左上角在裁图中的像素坐标 X（整张裁图命中为 0）"
    )
    offset_y: int | None = Field(
        None, description="status=unique 时，片段左上角在裁图中的像素坐标 Y（整张裁图命中为 0）"
    )
    link_status: Literal["active", "inactive"] | None = Field(
        None, description="status=unique 时该裁图下载链接状态：active 可下载，inactive 已停用（410）"
    )
    candidates: list[str] = Field(
        default_factory=list, description="status=ambiguous 时所有命中的裁图 id（按创建时间、登记顺序）"
    )
    message: str = Field(..., description="人读结论")
