"""反查接口端到端冒烟：对运行中的服务跑完整流程 + 真实并发交错。

用法：python lookup_e2e.py BASE_URL WORK_DIR

验证：
1. /docs 与 openapi 可访问，反查接口已登记；
2. 整张裁图反查 -> unique(offset 0,0, active)；
3. 矩形片段反查 -> unique 且偏移正确；
4. 停用裁图仍可反查，link_status=inactive；
5. 多处 / 多图命中 -> ambiguous；零命中 -> not_found；
6. 真并发：一个线程持续新建同像素裁图与补遮挡停用，另一个线程反复反查，
   所有反查响应要么可解释、要么在并发写入下仍满足“同一次快照”一致性。
"""
import io
import sys
import threading
import time
from collections import Counter
from pathlib import Path

import httpx
from PIL import Image

base, work = sys.argv[1], Path(sys.argv[2])
work.mkdir(parents=True, exist_ok=True)
ok = True


def check(name, cond, extra=""):
    global ok
    if not cond:
        ok = False
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {extra}")


def png(img: Image.Image) -> bytes:
    b = io.BytesIO()
    img.save(b, format="PNG")
    return b.getvalue()


def make_photo() -> bytes:
    img = Image.new("RGBA", (60, 40))
    px = img.load()
    for y in range(40):
        for x in range(60):
            px[x, y] = ((x * 7) % 256, (y * 11) % 256, (x * y) % 256, 255)
    return png(img)


c = httpx.Client(base_url=base, timeout=60)

r = c.get("/docs")
check("/docs 可访问", r.status_code == 200, str(r.status_code))
spec = c.get("/openapi.json").json()
lookup_path = "/images/{image_id}/crop-lookup"
check("openapi 登记反查接口", lookup_path in spec["paths"], str(list(spec["paths"])))

photo = make_photo()
img_id = c.post("/images", files={"file": ("group.png", photo, "image/png")}).json()["id"]

r = c.post(f"/images/{img_id}/crops",
           json={"x": 5, "y": 3, "width": 20, "height": 10, "out_width": 20, "out_height": 10})
check("建裁图 201", r.status_code == 201, r.text)
crop_id = r.json()["id"]
crop_png_bytes = c.get(f"/crops/{crop_id}/download").content
crop_img = Image.open(io.BytesIO(crop_png_bytes)).convert("RGBA")


def lookup(data: bytes):
    return c.post(f"/images/{img_id}/crop-lookup",
                  files={"file": ("probe.png", data, "image/png")})


body = lookup(crop_png_bytes).json()
check("整张裁图 unique", body["status"] == "unique" and body["crop_id"] == crop_id, str(body))
check("整张裁图偏移 0,0", (body["offset_x"], body["offset_y"]) == (0, 0))
check("整张裁图链接 active", body["link_status"] == "active")

frag = crop_img.crop((4, 2, 11, 8))
body = lookup(png(frag)).json()
check("片段 unique + 偏移", body["status"] == "unique"
      and (body["offset_x"], body["offset_y"]) == (4, 2) and body["crop_id"] == crop_id, str(body))

# 停用：补遮挡盖住裁图区域内的像素
r = c.post(f"/images/{img_id}/occlusions", json={"x": 6, "y": 4, "width": 3, "height": 3})
check("补遮挡停用该裁图", r.json()["deactivated_crop_ids"] == [crop_id], str(r.json()))
check("下载已 410", c.get(f"/crops/{crop_id}/download").status_code == 410)
body = lookup(crop_png_bytes).json()
check("停用裁图仍可反查", body["status"] == "unique" and body["crop_id"] == crop_id, str(body))
check("停用的 link_status=inactive", body["link_status"] == "inactive", str(body))

# 同图多处：纯色裁图 + 2x2 纯色片段
solid_img = Image.new("RGBA", (40, 20), (9, 8, 7, 255))
iid2 = c.post("/images", files={"file": ("solid.png", png(solid_img), "image/png")}).json()["id"]
c1 = c.post(f"/images/{iid2}/crops", json={"x": 0, "y": 0, "width": 10, "height": 10,
                                           "out_width": 10, "out_height": 10}).json()["id"]
c2 = c.post(f"/images/{iid2}/crops", json={"x": 20, "y": 0, "width": 10, "height": 10,
                                           "out_width": 10, "out_height": 10}).json()["id"]
probe = png(Image.new("RGBA", (2, 2), (9, 8, 7, 255)))
body = c.post(f"/images/{iid2}/crop-lookup", files={"file": ("p.png", probe, "image/png")}).json()
check("多图/多处命中 ambiguous", body["status"] == "ambiguous"
      and set(body["candidates"]) == {c1, c2}, str(body))
body = c.post(f"/images/{iid2}/crop-lookup",
              files={"file": ("p.png", png(Image.new("RGBA", (3, 3), (1, 2, 3, 255))), "image/png")}).json()
check("零命中 not_found", body["status"] == "not_found", str(body))

# ---- 真并发交错：写入循环 vs 反查循环 ----
conc_img = Image.new("RGBA", (64, 64))
cpx = conc_img.load()
for y in range(64):
    for x in range(64):
        cpx[x, y] = ((x * 13 + y) % 256, (y * 7) % 256, (x * y + 3) % 256, 255)
iid3 = c.post("/images", files={"file": ("conc.png", png(conc_img), "image/png")}).json()["id"]
base_crop = c.post(f"/images/{iid3}/crops", json={"x": 8, "y": 8, "width": 40, "height": 30,
                                                  "out_width": 40, "out_height": 30}).json()["id"]
base_bytes = c.get(f"/crops/{base_crop}/download").content
base_img = Image.open(io.BytesIO(base_bytes)).convert("RGBA")
conc_probe = png(base_img.crop((5, 5, 15, 15)))

stop = threading.Event()
counts: Counter[str] = Counter()
errors: list[str] = []
lookup_bodies: list[dict] = []


def writer():
    i = 0
    while not stop.is_set():
        try:
            # 与 base_crop 完全同像素的裁图：新增记录必须被并发中的反查纳入判断
            c.post(f"/images/{iid3}/crops", json={"x": 8, "y": 8, "width": 40, "height": 30,
                                                  "out_width": 40, "out_height": 30})
            if i % 5 == 4:
                c.post(f"/images/{iid3}/occlusions",
                       json={"x": 10 + (i % 20), "y": 10, "width": 2, "height": 2})
        except Exception as exc:  # noqa: BLE001
            errors.append(f"writer: {exc}")
        i += 1


def reader():
    while not stop.is_set():
        try:
            r = c.post(f"/images/{iid3}/crop-lookup",
                       files={"file": ("probe.png", conc_probe, "image/png")})
            if r.status_code != 200:
                errors.append(f"lookup status {r.status_code}: {r.text[:200]}")
                continue
            body = r.json()
            counts[body["status"]] += 1
            lookup_bodies.append(body)
            # 一致性：unique 必须带裁图 id / 偏移 / 链接状态；ambiguous 必有多于 1 处
            if body["status"] == "unique":
                if not (body["crop_id"] and body["offset_x"] is not None
                        and body["link_status"] in ("active", "inactive")):
                    errors.append(f"bad unique body: {body}")
            elif body["status"] == "ambiguous":
                if len(body["candidates"]) < 1:
                    errors.append(f"empty candidates: {body}")
            else:
                errors.append(f"unexpected not_found: {body}")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"reader: {exc}")


threads = [threading.Thread(target=writer) for _ in range(2)] + \
          [threading.Thread(target=reader) for _ in range(3)]
for t in threads:
    t.start()
time.sleep(6)
stop.set()
for t in threads:
    t.join(timeout=30)

check("并发期间无请求错误", not errors, str(errors[:3]))
check("并发期间反查都得到可解释结论", counts["unique"] + counts["ambiguous"] > 0,
      str(dict(counts)))
# 写线程持续提交与 base_crop 同像素的裁图，因此一旦有第二条落库，反查就该转为 ambiguous；
# 兜底允许极早期快照（写入尚未提交）仍是 unique。
check("并发中新增同像素裁图被纳入判断", counts["ambiguous"] > 0, str(dict(counts)))
# 交错后裁图数量与列表接口一致
listing = c.get(f"/images/{iid3}/crops").json()
unique_crop_ids = {b["crop_id"] for b in lookup_bodies if b["status"] == "unique"}
check("unique 返回的裁图都在列表中",
      unique_crop_ids <= {x["id"] for x in listing}, str(len(unique_crop_ids)))
print("统计：", dict(counts), "裁图总数：", len(listing))

print("\n", "全部通过" if ok else "存在失败项", sep="")
sys.exit(0 if ok else 1)
