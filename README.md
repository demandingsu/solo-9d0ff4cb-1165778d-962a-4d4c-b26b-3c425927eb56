# 活动合照遮挡裁图服务

FastAPI + Pillow + SQLite。上传 PNG 活动合照，按**原图像素坐标**画不透明遮挡框盖住人脸，
再提交裁切框与输出尺寸，生成横幅 / 缩略图 PNG 下载链接。补画遮挡框后，受影响的旧裁图链接自动停用。

## 业务规则

1. **坐标全部基于原图像素**：遮挡框、裁切框的 `x/y/width/height` 都是原图坐标系，与输出尺寸无关。
2. **遮挡是不透明纯色块**：`ImageDraw.rectangle` 实心填充（alpha=255），颜色 `#RRGGBB`，缺省黑色。
3. **出图顺序固定**：先把当前全部遮挡框画到原图上 → 再按裁切框裁 → 再 LANCZOS 缩放到输出尺寸 → 存 PNG。
   因此**裁切边缘只留下一部分人脸（遮挡框比裁切框宽）时，框内像素在缩放前已被色块覆盖**，不会有原始像素泄漏。
4. **补画遮挡框的停用判定**：计算新框中「原先没被任何旧遮挡框盖住的像素」（掩膜相减）。
   - 某张 active 旧裁图的裁切区域只要与这些新像素有交集 → 下载链接停用，下载返回 `410 Gone`；
   - 与新像素不相交（完全没被新框碰到、或新框在它区域内只是重复盖旧像素）→ 照常 `200` 下载；
   - 停用记录写入 `crops.deactivated_at / deactivate_reason`，文件保留在磁盘但不再可下载。
5. **新裁图始终对齐当前全部遮挡框**：出图时实时重绘遮挡，不依赖历史裁图。

## 接口（详见 `/docs` Swagger UI）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/images` | multipart 上传 PNG（Pillow 校验真实格式），返回图片 id 与原图像素尺寸 |
| POST | `/images/{image_id}/occlusions` | 按原图像素补画一个遮挡框；返回新盖住像素数与本次停用的裁图 id 列表 |
| GET  | `/images/{image_id}/occlusions` | 查看当前全部遮挡框 |
| POST | `/images/{image_id}/crops` | 提交裁切框 + `out_width/out_height`，生成 PNG，返回下载链接 |
| GET  | `/images/{image_id}/crops` | 该图全部裁图（含已停用状态） |
| GET  | `/crops/{crop_id}` | 单张裁图元数据与状态 |
| GET  | `/crops/{crop_id}/download` | 下载 PNG；已停用返回 `410`，body 含停用时间与原因 |
| POST | `/images/{image_id}/crop-lookup` | **反查**：上传整张裁图或其矩形片段，按 RGBA 像素找出对应裁图 |
| GET  | `/health` | 健康检查（compose healthcheck 用） |

### 反查：这张 PNG 截自哪张裁图

活动编辑拿到渠道转来的一张 PNG，可以按原图编号反查它来自哪张裁图、链接是否还有效。

```
POST /images/{image_id}/crop-lookup     multipart: file=<整张裁图或矩形片段 PNG>
```

- **比对口径**：上传 PNG 与每张已提交裁图都按 Pillow 解码成 RGBA，再逐字节精确比对；
  不做缩放、不做容差。整张裁图与从裁图上**原样截出**的矩形片段都能命中。
- **范围**：只查该原图编号下的全部裁图，**已停用（410）的裁图同样参与查询**。
- **结论 `status`**：
  - `unique`：只命中一处。返回 `crop_id`、命中区域左上角在**裁图中**的像素坐标
    `offset_x/offset_y`（整张裁图命中即 `0,0`；裁图经过缩放时也是裁图 PNG 内坐标），
    以及 `link_status`（`active` 可下载 / `inactive` 已停用，需要换图）。
  - `ambiguous`：同一张裁图内多处命中，或命中多张裁图 -> 无法唯一定位，
    `candidates` 给出全部命中裁图 id。
  - `not_found`：零处命中。
- **并发约定**：
  - 比对过程**不持有写锁**，出图与补画遮挡无需等比对结束；
  - 比对期间新增的裁图会被后续快照纳入判断，必要时重新比对（最多 10 轮，
    防止写入不断时被无限拖住）；
  - 匹配结论与 `link_status` 都取自**返回前最后一次快照**，即同一次核对到的已提交记录，
    不会出现“按旧状态命中、新状态已停用”的撕裂结果。

示例响应：

```json
{
  "image_id": "…",
  "status": "unique",
  "crop_id": "…",
  "offset_x": 12,
  "offset_y": 0,
  "link_status": "inactive",
  "candidates": [],
  "message": "唯一命中裁图 …，命中区域在裁图中左上角为 (12, 0)；该裁图链接已停用，需要换图。"
}
```

### 典型流程（`/docs` 里可直接试）

1. `POST /images` 传 PNG，记下返回的 `id`；
2. `POST /images/{id}/occlusions` 填人脸框原图像素坐标（可反复补画）；
3. `POST /images/{id}/crops` 填裁切框与输出尺寸，拿 `download_url`；
4. `GET /crops/{crop_id}/download` 下载；补画遮挡后再下载受影响的旧链接会得到 `410`。
5. 拿到一张来源不明的裁图 PNG 时，`POST /images/{id}/crop-lookup` 上传它（或它的矩形片段），
   看 `status` / `crop_id` / `offset_x,offset_y` / `link_status` 决定是否换图。

## Docker Compose 运行

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

SQLite 库、原图、裁图都放在命名卷 `crop-data`（容器内 `/data`，可用环境变量 `APP_DATA_DIR` 改）。

## 本地开发运行（无 Docker 时）

```bash
python3 -m venv --without-pip .venv        # 本机若没有 pip，可先用 get-pip.py 装进 venv
.venv/bin/pip install -r requirements-dev.txt
APP_DATA_DIR=./data .venv/bin/uvicorn app.main:app --reload
```

## 数据模型（SQLite，WAL 模式）

- `images(id, filename, width, height, created_at)`
- `occlusions(id, image_id, x, y, width, height, color, created_at)`
- `crops(id, image_id, 裁切框4字段, out_width, out_height, file_path, active, deactivated_at, deactivate_reason, created_at)`

写操作（补遮挡 + 停用旧裁图、出图 + 登记）在进程内写锁下走单事务，保证原子性；
每个请求一条 SQLite 连接（`check_same_thread=False`，适配 FastAPI 同步路由线程池）。

## 自测

```bash
.venv/bin/python -m pytest tests/ -q
```

- `tests/test_upload_validation.py`：PNG 校验、伪装 content-type 拒绝、框越界 / 颜色非法 / 404。
- `tests/test_crop_pipeline.py`：输出尺寸、不透明色块、**裁切边缘半张脸先盖后缩**、框外遮挡不串图、多框叠加。
- `tests/test_occlusion_lifecycle.py`：补画只停用受影响裁图、重复覆盖旧像素不停用、部分重叠仅新像素触发、
  边缘相交停用、`410` 响应体、停用后重出图可用、列表状态。
- `tests/test_crop_lookup.py`：反查的唯一命中 / 片段偏移（含缩放后坐标）/ 停用裁图仍可查 /
  同图多处与多图命中判 ambiguous / 零命中 / alpha 精确比对 / 跨原图隔离 / 请求交错。
- `tests/manual/`：生成模拟合照的脚本与对运行中服务的端到端冒烟脚本（httpx + 像素断言 + 图片目检）；
  `lookup_e2e.py` 额外做写入 / 反查真并发交错压测。

## 已知边界 / 未完成项

- 运行环境未安装 Docker，**compose 配置只做了 YAML 与 Dockerfile 静态核对，未实际 `docker compose up` 验证**；
  容器外已用 uvicorn 完整跑通同一应用与同一数据目录布局（`/data` 等价路径）。
- 未做用户鉴权 / 多租户隔离，下载链接是可猜测的随机 id（知道 id 即可下载）。
- 未限制上传文件大小与并发数；超大图依赖 `MAX_OUTPUT_DIM`（单边 10000px）兜底输出尺寸。
- 遮挡框只支持矩形纯色块，不支持多边形 / 马赛克 / 模糊。
- 停用的裁图文件不会自动删除（保留审计痕迹），也没有垃圾回收与分页接口。
- 反查是**逐像素精确匹配**：片段只要被重新编码、缩放、裁切偏移非整数，或有损处理，就不会命中；
  纯色区域会天然产生多处命中，此时按设计返回 `ambiguous` 而不是任选一张。
  比对复杂度与裁图数量和面积线性相关，暂无索引 / 缓存，超大图集时单次反查可能较慢。
- 反查也会读取已停用裁图的文件；若记录存在但文件被外部删除，该记录跳过、不参与命中。
