# Android Sparse 镜像分片工具

装机工位单次传输有字节上限，而 Android sparse 镜像常常超限。本工具提供一个网页：
上传镜像、填写单片字节上限，即可把镜像拆成一组分片下载；整组写入同一目标盘后，
效果与原镜像逐字节一致。

## 输入限定

只接受满足以下条件的镜像，否则页面给出具体原因且整组不出片：

- Android sparse **v1.0**（主版本 1、次版本 0，文件头 28 字节、块头 12 字节）
- 块大小 **4 KiB**（4096 字节）
- 文件头校验和为 **0**
- 只含 **RAW / FILL / DONT_CARE** 三种块（不含 CRC32 块）

## 分片规则

- 每片都是**可单独读取**的合法 v1.0 sparse 镜像，逻辑盘大小（`total_blks`）与原件相同；
- 每片**实际文件大小**不超过设定上限；
- 每片内部用首尾 DONT_CARE 块定位，整组写入同一盘后：
  - 原镜像指定的数据写在**原位置**，逐字节一致；
  - 每个逻辑块**只写一次**（各片覆盖的写入区间互不重叠）；
  - 跳过的位置（DONT_CARE）**保留盘上原值**；
- 数据完全是重复 4 字节图案的 RAW 段会被**无损改写为 FILL**，因此当上限低于一个
  RAW 块（4108 字节）时，能用 FILL 装下的镜像仍可出片（此时单片中一个 FILL 块连
  文件头与定位块最小需 68 字节）。

## 错误处理

以下情况页面会指出具体原因，整组不给下载，更换文件或调整上限即可重试：

- 坏魔数、版本/头长度/块大小/校验和不符合输入限定；
- 块长不符（`total_sz` 与类型、块数不一致）、未知块类型；
- 文件截断（文件头、块头或块数据不完整）、尾部多余数据、块数总计不符；
- 限额确实装不下（页面给出该处最小所需字节数）。

## 启动（Docker Compose）

```bash
docker compose up --build
```

然后访问 <http://localhost:8080>。可用环境变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MAX_UPLOAD_MB` | `4096` | 上传文件大小上限（MiB） |
| `JOB_TTL_SEC` | `3600` | 分片文件在服务器上的保留时间（秒） |
| `JOBS_DIR` | `/tmp/sparse-splitter-jobs` | 分片任务目录 |

## 本地开发

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python app/app.py        # 开发服务器，监听 8080
```

运行测试（核心逻辑测试只依赖标准库，Web 测试需要 Flask）：

```bash
python3 -m unittest discover -s tests -v
```

## 样本文件

`samples/` 下附带演示镜像，可用 `python3 tools/make_samples.py` 重新生成：

- `good.sparse` — 完好的 v1.0 镜像（14 个逻辑块、6 个块，20584 字节）：
  含 DONT_CARE 空洞、普通 RAW 段，以及两段可用 FILL 无损表示的 RAW 段
  （全 0 与重复 `0x11223344`）；
- `good.truncated.sparse` — 同一镜像的截断副本，在第 4 个块的数据中部切断，
  用于演示页面的截断报错。

## 写入目标盘

各片可按任意顺序写入同一目标盘，例如：

```bash
simg2img good.part-001-of-002.sparse /dev/sdX
simg2img good.part-002-of-002.sparse /dev/sdX
```

## 目录结构

```
app/
  app.py            Flask Web 入口（上传、出片、下载）
  sparse.py         解析校验、RAW→FILL 无损转换、贪心装片、写片
  templates/        页面模板
samples/            演示镜像（完好 + 截断副本）
tests/              单元测试（含整组写入回环校验）
tools/make_samples.py  样本生成脚本
Dockerfile / docker-compose.yml / requirements.txt
```
