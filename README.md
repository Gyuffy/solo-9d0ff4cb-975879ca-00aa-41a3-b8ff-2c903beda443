# Android Sparse 镜像工位工具

装机工位单次传输有字节上限，而 Android sparse 镜像常常超限。本工具提供一个网页，
包含两套配套功能：

1. **镜像拆分**（原有功能，保持不变）：上传镜像、填写单片字节上限，把镜像拆成一组
   分片下载；整组写入同一目标盘后与原镜像逐字节一致。
2. **合包单**（新增）：工位分批回传的分片或未加密 ZIP 常乱序且含重传片，现有网页
   无法验冲突并合回母包。合包单支持分批上传符合 v1.0 限定的分片 / ZIP，可撤片或清空；
   多片同写一块时按内容去重（RAW/FILL 跨类型），冲突时报块号与分片名并整批退回；
   可查看已写块、去重块与空洞区间，并下载单份规范化 v1.0 母包，合回写盘与原件
   逐字节一致。

## 输入限定（拆分与合包相同）

只接受满足以下条件的 Android sparse **v1.0** 数据，否则页面/接口给出具体原因：

- 主版本 1、次版本 0，文件头 28 字节、块头 12 字节；
- 块大小 **4 KiB**（4096 字节）；
- 文件头校验和为 **0**；
- 只含 **RAW / FILL / DONT_CARE** 三种块（不含 CRC32 块）。

合包时同一合包单内所有分片声明的逻辑盘大小（`total_blks`）必须一致。

## 一、镜像拆分

上传镜像、填写单片字节上限即可出片。分片规则：

- 每片都是**可单独读取**的合法 v1.0 sparse 镜像，逻辑盘大小与原件相同；
- 每片实际文件大小不超过设定上限；
- 每片内部用首尾 DONT_CARE 块定位，各片覆盖的写入区间互不重叠；
- 数据完全是重复 4 字节图案的 RAW 段会**无损改写为 FILL**。

错误（坏魔数、版本/头长度/块大小/校验和不符、块长不符、未知块类型、截断、尾字节、
块数不符、限额装不下）都会指明原因且整组不出片。

## 二、合包单（分片 / ZIP 合并）

### 网页流程

访问 <http://localhost:8080/merge>：

1. 点**新建合包单**，进入工作台（地址为 `/merge/<32位单号>`）；
2. 在“分批上传”中一次多选若干 `.sparse` 分片和 / 或 `.zip`（未加密），点**上传本批**；
   也支持把文件拖入上传区。可以无限分多批上传，乱序、重传均可；
3. 工作台实时显示：已收分片清单（名称、大小、块段数、写入块数、时间）、
   **已写块**（去重后的不同逻辑块数）、**去重块**（被 ≥2 个分片同内容写入的块，
   及额外重复块次）、**空洞区间**（未写的连续逻辑块号与块数）；
4. 对单个分片点**撤片**，或点**清空合包单**；
5. 点**下载母包**得到单一 v1.0 sparse 镜像。

### 合并与冲突语义

- 每个分片按块顺序把 RAW/FILL 展开为 4096 字节块内容，DONT_CARE 只推进位置、不写内容；
- 同一逻辑块被多个分片写入时，按展开后的**字节内容**比较：
  - 内容相同 → 去重。即使一片是 RAW、另一片是 FILL（如全 0 RAW 对 FILL 值 0），
    也算同一内容；重传片（同文件再次上传、改名副本）同样去重；
  - 内容不同 → **冲突**，返回冲突块号（逻辑块号从 0 开始）与涉及的分片名；
- 一个上传批（可含多个散文件、多个 ZIP、ZIP 内多个成员）先全部解析比对，再在
  文件锁 + SQLite 事务内一次性提交。遇到下列任一情况，**整批退回、当批不加入任何分片**，
  此前已收分片不变，服务不中断：
  - 块内容冲突；
  - 坏魔数 / 版本 / 头长 / 块大小 / 校验和不符 / 未知块类型；
  - ZIP 损坏（含中央目录丢失、成员 CRC/解压失败、加密 ZIP）；
  - 块长（`total_sz`）或块数（覆盖块合计 vs `total_blks`）不符；
  - 文件或块数据截断（含 ZIP 内层成员截断，错误项显示为 `ZIP名!成员名`）；
  - 块列表后多出尾字节；
  - 空包（0 字节文件、没有成员的空 ZIP、空批次）；
  - 盘大小不一（分片 `total_blks` 与合包单已确定值或同批其它分片不同）；
- **撤片**只删除该分片的写入关系：其独占的块一并移除；仍被其它保留分片写过的块
  （含跨类型同内容去重块）原样保留。撤掉最后一个分片后合包单回到空状态；
- **清空**删除全部分片与块图。

### 母包规范化与逐字节一致

下载的母包是单一合法 v1.0 镜像，按合并后的块图重新生成：

- 未写块区间输出为合并后的相邻 **DONT_CARE**（写盘时跳过、保留盘上原值）；
- 整块是重复 4 字节图案的 **RAW 无损改用 FILL**；
- 相邻且同值的 **FILL 合并**、相邻**空洞（DONT_CARE）合并**、连续 RAW 归并为一个 RAW 段；
- 因此原拆分器产出的各片（或任意符合限定的分片组）合回母包后，用
  `simg2img`/按块写盘与原镜像在相同初始盘上**逐字节一致**（测试
  `tests/test_merge.py` 含多种上限与 64 GiB 样本的回环校验）。

母包通过 SQLite WAL 固定读快照流式生成（1 MiB 缓冲、单块读取），下载过程中
补传、撤片或清空都不会改变当次输出；下载响应本身即不可变字节流。

### JSON API

页面脚本使用同一套接口，也可用 curl / 测试调用（返回 JSON；错误时 HTTP 400/404/409）：

| 方法与路径 | 说明 |
| --- | --- |
| `POST /merge/api/orders` | 新建合包单，返回 `{"ok":true,"order_id":"<32hex>"}`（201） |
| `POST /merge/api/upload` | 一步式：新建合包单并处理本批（返回含 `order_id` 与 `state`；错误响应同批次接口） |
| `POST /merge/api/orders/<oid>/batches` | 上传一批；multipart 字段名任意（多个文件/同名 `files` 均可），每个文件可为 `.sparse` 或 `.zip`。成功返回 `{"ok":true,"state":{...},"added_labels":[...]}`；冲突返回 409 且带 `conflicts:[{bn,names}]`，其它错误返回 400 与 `error`/`item`，响应均附带当前 `state` |
| `GET /merge/api/orders/<oid>` | 状态：分片列表、`total_blks`、`written_blocks`、`dedup_blocks`、`duplicate_writes`、`hole_ranges` 等 |
| `POST /merge/api/orders/<oid>/shards/<sid>/withdraw` | 撤片，返回最新 `state` |
| `POST /merge/api/orders/<oid>/clear` | 清空，返回空 `state` |
| `GET /merge/api/orders/<oid>/master` | 下载母包（`attachment`，文件名含单号与块数） |

不带 JS 的表单路由同样可用：`POST /merge/create`（303 到工作台）、
`GET /merge/<oid>`（服务端渲染工作台）、`POST /merge/<oid>/upload`、
`POST /merge/<oid>/withdraw/<sid>`、`POST /merge/<oid>/clear`。

状态 JSON 关键字段：

```json
{
  "order_id": "…", "total_blks": 16777216, "logical_bytes": 68719476736,
  "shard_count": 15, "written_blocks": 24677,
  "dedup_blocks": 4194, "duplicate_writes": 4194,
  "hole_blocks": 68719476736 - 24677 * 4096,
  "hole_range_count": 5,
  "hole_ranges": [{"start": 0, "end": 999999, "blocks": 1000000}],
  "shards": [{"id": "…", "name": "raw-96m-retrans.zip!disk-64g.part-001-of-013.sparse",
              "size": 8388…, "chunks": 3, "writes": 2040, "added_at": 1733…}]
}
```

### 内存与磁盘

合包单状态存于 `MERGE_DIR/<oid>/order.db`（SQLite，块内容以 4096 字节 BLOB 存放，
只存已写块，不分配逻辑大盘），上传解析与母包生成均为流式：单块缓冲 4 KiB、
写出合并缓冲 1 MiB，ZIP 成员先流式落临时文件再校验。实测用 gunicorn（2 workers ×
4 threads，与 Compose 相同参数）接收 117 MiB 的 96 MiB RAW 重传 ZIP、下载
约 96 MiB 母包时，处理 worker 的峰值 RSS 较空载最多增加约 **14 MiB**（要求 ≤ 32 MiB）。

## 启动（Docker Compose）

```bash
docker compose up --build
```

然后访问 <http://localhost:8080>：拆分在首页 `/`，合包单在 <http://localhost:8080/merge>。

可用环境变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MAX_UPLOAD_MB` | `4096` | 单个 HTTP 请求上传大小上限（MiB；整批所有文件合计） |
| `JOB_TTL_SEC` | `3600` | 拆分分片任务目录保留时间（秒） |
| `JOBS_DIR` | `/tmp/sparse-splitter-jobs` | 拆分任务目录 |
| `MERGE_DIR` | `/tmp/sparse-merge-orders` | 合包单 SQLite / 暂存目录 |
| `MERGE_TTL_SEC` | `3600` | 合包单保留时间（秒，过期目录清理） |
| `MERGE_MAX_MEMBER_MB` | `4096` | 单个 ZIP 成员解压后大小上限（MiB，防解压炸弹） |
| `PORT` | `8080` | 直接 `python app/app.py` 时的监听端口 |

Compose 给 `/tmp` 挂了 tmpfs，两类任务目录都在其中；容器重启后任务清空。

## 本地开发

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python app/app.py        # 开发服务器，监听 8080
```

运行测试（核心逻辑只依赖标准库，Web 测试需要 Flask）：

```bash
python3 -m unittest discover -s tests -v
```

## 样本文件

基础拆分样本（`samples/`，可用 `python3 tools/make_samples.py` 重新生成）：

- `good.sparse` — 完好 v1.0 镜像（14 逻辑块、6 块，20584 字节）：含 DONT_CARE 空洞、
  普通 RAW 段，以及两段可 FILL 无损表示的 RAW（全 0 与重复 `0x11223344`）；
- `good.truncated.sparse` — 同一镜像的截断副本，在第 4 个块数据中部切断。

合包样本在 `samples/merge/`（运行 `python3 tools/make_merge_samples.py` 生成；
运行 `tools/make_samples.py` 也会一并生成）：

- `disk-64g.sparse` — **64 GiB 逻辑盘**（16,777,216 块）合法 v1.0 镜像，
  实际 RAW 恰好 **96 MiB**（24,576 块三段确定性伪随机数据）+ 101 个 FILL 块 +
  多个 GB 级空洞，文件约 96 MiB；
- `raw-96m-retrans.zip` — **96 MiB RAW 重传好包**：`disk-64g` 按 ≤8 MiB 拆出的
  13 个分片 + `retrans/` 下两片重传副本（未加密、STORED）；
- `conflict-a.sparse` / `conflict-b.sparse` / `conflict.zip` — 第 2 块内容冲突对；
- `bad.zip` — 截断到 1/3 的坏 ZIP（中央目录丢失）；
- `inner-truncated.sparse` / `inner-truncated.zip` — 内层 RAW 数据中部截断样本；
- `empty.zip` — 空 ZIP；
- `manifest.json` / `README.md` — 预期事实与样本说明。

## 写入目标盘

拆分片或合包母包都可写入同一目标盘，例如：

```bash
simg2img good.part-001-of-002.sparse /dev/sdX
simg2img good.part-002-of-002.sparse /dev/sdX
# 或直接使用合包单下载的母包
simg2img merge-master-xxxxxxxx-16777216blk.sparse /dev/sdX
```

## 目录结构

```
app/
  app.py                 Flask 入口：拆分路由 + 合包单页面/表单/JSON API/母包下载
  sparse.py              v1.0 解析校验、RAW→FILL、贪心装片、拆分写片（原有）
  merge.py               合包单存储(SQLite)、批处理事务、块去重/冲突、撤清、母包流式合成
  templates/
    index.html           拆分页（含合包单入口导航）
    merge.html           合包单工作台（服务端渲染 + fetch 渐进增强）
samples/
  good.sparse / good.truncated.sparse     基础样本
  merge/                                  64G/96M/冲突/坏ZIP/内层截断等大样本（工具生成）
tests/
  test_sparse.py         拆分核心与回环测试（原有）
  test_app.py            拆分 Web 测试（原有）
  test_merge.py          合包核心 / Web / 大样本测试
tools/
  make_samples.py        生成基础样本（并调用合包样本生成）
  make_merge_samples.py  生成 samples/merge 全部样本
Dockerfile / docker-compose.yml / requirements.txt
```
