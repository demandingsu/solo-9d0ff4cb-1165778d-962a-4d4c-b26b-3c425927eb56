"""反查接口测试：整张裁图 / 矩形片段 -> 裁图编号、命中偏移、链接状态。

覆盖唯一命中、停用裁图、同图多处命中、多图命中、未找到、RGBA 精确性、
跨原图隔离，以及“比对期间新增裁图也要纳入判断”的交错场景。
"""
import io
from datetime import datetime, timezone

from PIL import Image

from .conftest import make_png, upload


def _gradient_png(tmp_path, name="grad.png", size=(60, 40)):
    img = Image.new("RGBA", size)
    px = img.load()
    for y in range(size[1]):
        for x in range(size[0]):
            px[x, y] = ((x * 7) % 256, (y * 11) % 256, (x * y) % 256, 255)
    p = tmp_path / name
    img.save(p, format="PNG")
    return p


def _new_crop(client, img_id, box, out=None):
    x, y, w, h = box
    out = out or (w, h)
    r = client.post(f"/images/{img_id}/crops",
                    json={"x": x, "y": y, "width": w, "height": h,
                          "out_width": out[0], "out_height": out[1]})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _crop_png(client, crop_id) -> Image.Image:
    r = client.get(f"/crops/{crop_id}/download")
    assert r.status_code == 200, r.text
    return Image.open(io.BytesIO(r.content)).convert("RGBA")


def _png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _lookup(client, img_id, img: Image.Image | bytes):
    data = _png_bytes(img) if isinstance(img, Image.Image) else img
    return client.post(f"/images/{img_id}/crop-lookup",
                       files={"file": ("probe.png", data, "image/png")})


def test_full_crop_hits_unique(client, tmp_path):
    img_id = upload(client, _gradient_png(tmp_path)).json()["id"]
    crop_id = _new_crop(client, img_id, (5, 3, 20, 10))
    crop_png = _crop_png(client, crop_id)

    body = _lookup(client, img_id, crop_png).json()
    assert body["status"] == "unique"
    assert body["crop_id"] == crop_id
    assert (body["offset_x"], body["offset_y"]) == (0, 0)
    assert body["link_status"] == "active"
    assert body["candidates"] == []


def test_fragment_hits_unique_with_offset(client, tmp_path):
    img_id = upload(client, _gradient_png(tmp_path)).json()["id"]
    crop_id = _new_crop(client, img_id, (0, 0, 30, 20), out=(30, 20))
    crop_png = _crop_png(client, crop_id)
    fragment = crop_png.crop((4, 2, 10, 7))  # 片段左上角在裁图内 (4, 2)

    body = _lookup(client, img_id, fragment).json()
    assert body["status"] == "unique"
    assert body["crop_id"] == crop_id
    assert (body["offset_x"], body["offset_y"]) == (4, 2)
    assert body["link_status"] == "active"


def test_offset_is_in_crop_pixels_after_resize(client, tmp_path):
    """裁图经过缩放时，偏移是裁图 PNG 内的像素坐标，不是原图坐标。"""
    img_id = upload(client, _gradient_png(tmp_path)).json()["id"]
    crop_id = _new_crop(client, img_id, (0, 0, 20, 10), out=(40, 20))
    crop_png = _crop_png(client, crop_id)
    fragment = crop_png.crop((30, 15, 36, 19))

    body = _lookup(client, img_id, fragment).json()
    assert body["status"] == "unique"
    assert body["crop_id"] == crop_id
    assert (body["offset_x"], body["offset_y"]) == (30, 15)


def test_deactivated_crop_is_still_searched(client, tmp_path):
    img_id = upload(client, _gradient_png(tmp_path)).json()["id"]
    crop_id = _new_crop(client, img_id, (0, 0, 20, 20))
    crop_png = _crop_png(client, crop_id)

    # 补画遮挡框 -> 该裁图停用
    r = client.post(f"/images/{img_id}/occlusions",
                    json={"x": 2, "y": 2, "width": 4, "height": 4})
    assert r.json()["deactivated_crop_ids"] == [crop_id]
    assert client.get(f"/crops/{crop_id}/download").status_code == 410

    body = _lookup(client, img_id, crop_png).json()
    assert body["status"] == "unique"
    assert body["crop_id"] == crop_id
    assert body["link_status"] == "inactive"


def test_multiple_positions_in_same_crop_is_ambiguous(client, tmp_path):
    # 纯色裁图上同一 2x2 片段出现多处
    img_id = upload(client, make_png(tmp_path, "s.png", size=(40, 20),
                                     color=(9, 8, 7, 255))).json()["id"]
    crop_id = _new_crop(client, img_id, (0, 0, 10, 10))
    fragment = Image.new("RGBA", (2, 2), (9, 8, 7, 255))

    body = _lookup(client, img_id, fragment).json()
    assert body["status"] == "ambiguous"
    assert body["candidates"] == [crop_id]
    assert "同一张裁图内" in body["message"]


def test_multiple_crops_is_ambiguous(client, tmp_path):
    # 纯色原图上的同一片段同时出现在两张裁图里
    img_id = upload(client, make_png(tmp_path, "s.png", size=(40, 20),
                                     color=(9, 8, 7, 255))).json()["id"]
    c1 = _new_crop(client, img_id, (0, 0, 10, 10))
    c2 = _new_crop(client, img_id, (20, 0, 10, 10))
    fragment = Image.new("RGBA", (2, 2), (9, 8, 7, 255))

    body = _lookup(client, img_id, fragment).json()
    assert body["status"] == "ambiguous"
    # 同秒创建时 created_at 相同，候选顺序在 id 上退化，按集合断言
    assert set(body["candidates"]) == {c1, c2}
    assert "2 张裁图" in body["message"]


def test_zero_hits_not_found(client, tmp_path):
    img_id = upload(client, _gradient_png(tmp_path)).json()["id"]
    _new_crop(client, img_id, (0, 0, 20, 10))
    missing = Image.new("RGBA", (4, 4), (1, 2, 3, 255))

    body = _lookup(client, img_id, missing).json()
    assert body["status"] == "not_found"
    assert body["crop_id"] is None
    assert body["candidates"] == []


def test_fragment_larger_than_any_crop_not_found(client, tmp_path):
    img_id = upload(client, _gradient_png(tmp_path)).json()["id"]
    _new_crop(client, img_id, (0, 0, 10, 10))
    oversized = Image.new("RGBA", (11, 11), (0, 0, 0, 255))

    assert _lookup(client, img_id, oversized).json()["status"] == "not_found"


def test_rgba_alpha_is_compared_exactly(client, tmp_path):
    img_id = upload(client, _gradient_png(tmp_path)).json()["id"]
    crop_id = _new_crop(client, img_id, (0, 0, 20, 10))
    crop_png = _crop_png(client, crop_id)
    fragment = crop_png.crop((2, 2, 8, 8))

    # 同 RGB、改一个像素的 alpha -> 不应命中
    mutated = fragment.copy()
    px = mutated.load()
    r, g, b, _ = px[3, 3]
    px[3, 3] = (r, g, b, 254)
    assert _lookup(client, img_id, mutated).json()["status"] == "not_found"

    # 原始片段仍唯一命中
    assert _lookup(client, img_id, fragment).json()["status"] == "unique"


def test_lookup_is_scoped_to_one_image(client, tmp_path):
    """另一张原图下像素完全相同的裁图不应被反查命中。"""
    p1 = _gradient_png(tmp_path, "one.png")
    p2 = _gradient_png(tmp_path, "two.png")
    img1 = upload(client, p1).json()["id"]
    img2 = upload(client, p2).json()["id"]
    _new_crop(client, img2, (0, 0, 20, 10))
    crop_png = _crop_png(client, _new_crop(client, img2, (0, 0, 20, 10)))

    body = _lookup(client, img1, crop_png).json()
    assert body["status"] == "not_found"


def test_lookup_unknown_image_404(client, tmp_path):
    probe = Image.new("RGBA", (2, 2), (0, 0, 0, 255))
    assert _lookup(client, "nope", probe).status_code == 404


def test_lookup_rejects_non_png(client, tmp_path):
    img_id = upload(client, _gradient_png(tmp_path)).json()["id"]
    r = client.post(f"/images/{img_id}/crop-lookup",
                    files={"file": ("x.txt", b"hello", "text/plain")})
    assert r.status_code == 400

    jpg = io.BytesIO()
    Image.new("RGB", (4, 4), (1, 2, 3)).save(jpg, format="JPEG")
    r = client.post(f"/images/{img_id}/crop-lookup",
                    files={"file": ("fake.png", jpg.getvalue(), "image/png")})
    assert r.status_code == 400


def _insert_crop_directly(image_id: str, copy_from_crop_id: str) -> str:
    """模拟“比对进行中”另一个请求提交了一张新裁图（独立连接、独立事务）。"""
    import shutil

    import app.database as database
    import app.services as services

    new_crop_id = services.new_id()
    shutil.copyfile(services.crop_path(copy_from_crop_id), services.crop_path(new_crop_id))
    conn = database.get_conn()
    try:
        conn.execute(
            "INSERT INTO crops (id, image_id, x, y, width, height, out_width, out_height, "
            "file_path, active, created_at) VALUES (?, ?, 0, 0, 1, 1, 1, 1, ?, 1, ?)",
            (new_crop_id, image_id, str(services.crop_path(new_crop_id)),
             datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")),
        )
        conn.commit()
    finally:
        conn.close()
    return new_crop_id


def test_crop_committed_during_comparison_is_considered(client, tmp_path, monkeypatch):
    """比对第一轮快照后、返回前，另一请求提交了同像素裁图 -> 必须判为多处命中。"""
    img_id = upload(client, _gradient_png(tmp_path)).json()["id"]
    crop_id = _new_crop(client, img_id, (0, 0, 20, 10))
    crop_png = _crop_png(client, crop_id)

    import app.services as services

    original = services.find_fragment_positions
    inserted: list[str] = []
    calls = {"n": 0}

    def interleaving(*args, **kwargs):
        positions = original(*args, **kwargs)
        if calls["n"] == 0 and positions:
            calls["n"] += 1
            inserted.append(_insert_crop_directly(img_id, crop_id))
        return positions

    monkeypatch.setattr(services, "find_fragment_positions", interleaving)

    body = _lookup(client, img_id, crop_png).json()
    assert len(inserted) == 1
    assert body["status"] == "ambiguous"
    assert set(body["candidates"]) == {crop_id, inserted[0]}


def test_link_status_comes_from_latest_completed_snapshot(client, tmp_path, monkeypatch):
    """比对期间提交的“停用”被最后一轮快照看到 -> link_status 为 inactive。"""
    img_id = upload(client, _gradient_png(tmp_path)).json()["id"]
    crop_id = _new_crop(client, img_id, (0, 0, 20, 10))
    crop_png = _crop_png(client, crop_id)
    # 先提交一张无关裁图，保证至少有两轮快照
    other_id = _new_crop(client, img_id, (30, 10, 20, 20))

    import app.database as database
    import app.services as services

    original = services.find_fragment_positions
    calls = {"n": 0}

    def interleaving(*args, **kwargs):
        positions = original(*args, **kwargs)
        if calls["n"] == 0:
            calls["n"] += 1
            conn = database.get_conn()
            try:
                conn.execute(
                    "UPDATE crops SET active = 0, deactivated_at = ?, "
                    "deactivate_reason = 'new_occlusion_uncovered_pixels' WHERE id = ?",
                    ("2026-01-01T00:00:00Z", crop_id),
                )
                conn.commit()
            finally:
                conn.close()
        return positions

    monkeypatch.setattr(services, "find_fragment_positions", interleaving)

    body = _lookup(client, img_id, crop_png).json()
    assert other_id  # 仅用于说明存在第二轮快照
    assert body["status"] == "unique"
    assert body["crop_id"] == crop_id
    assert body["link_status"] == "inactive"
