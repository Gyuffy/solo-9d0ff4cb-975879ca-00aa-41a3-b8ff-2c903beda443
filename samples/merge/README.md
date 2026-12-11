# 合包单样本

由 `python3 tools/make_merge_samples.py` 生成本目录全部文件（确定性布局，可重复生成）。
这些样本配合网页“合包回传”（`/merge`）或 `tests/test_merge.py` 使用。

| 文件 | 说明 |
| --- | --- |
| `disk-64g.sparse` | 64 GiB 逻辑盘（16,777,216 个 4 KiB 块）的合法 v1.0 镜像；实际 RAW 恰好 96 MiB（24,576 块三段），另有 101 个 FILL 块与多个 GB 级 DONT_CARE 空洞，文件约 96 MiB。 |
| `raw-96m-retrans.zip` | 未加密回传好包：`disk-64g` 经拆分器按 ≤8 MiB 切成的全部分片，外加 `retrans/` 下两片重传副本。整包上传后应得到 24,677 个已写块（24,576 RAW + 101 FILL），且重传覆盖的块计入去重块；下载母包合回后与 `disk-64g.sparse` 对应块逐字节一致。 |
| `conflict-a.sparse` / `conflict-b.sparse` | 冲突对：均为 8 逻辑块，第 2 号块（从 0 开始）写入不同 4096 字节内容。 |
| `conflict.zip` | 上述冲突对打包；整批上传应返回冲突：第 2 块 + 两个成员名，且当批退回、合包单不变。 |
| `bad.zip` | 坏 ZIP：合法 ZIP 被截断到 1/3，中央目录缺失，上传报“ZIP 损坏”。 |
| `inner-truncated.sparse` | 内层截断：第 2 个 RAW 块声明 2 块但数据仅写 500 字节。 |
| `inner-truncated.zip` | 内层截断分片的 ZIP；报错项为 `inner-truncated.zip!inner-truncated.sparse`。 |
| `empty.zip` | 不含任何成员的空 ZIP，报“空包”。 |
| `manifest.json` | 预期事实（块数、RAW 字节、冲突块号等）。 |

内存提示：服务端对接收与下载全程流式、按 4 KiB/1 MiB 缓冲并把块内容落 SQLite，
因此处理 64 GiB 逻辑盘 / 96 MiB RAW 时峰值 RSS 增量很小（设计目标 ≤ 32 MiB）。
