"""合包单：分批接收 v1.0 sparse 分片 / 未加密 ZIP，块级去重、冲突校验与母包合成。

与 ``sparse.py``（镜像拆分）配套：拆分功能保持不变，本模块负责把工位分批回传、
乱序且含重传片的分片/ZIP 合并回单份 v1.0 母包。

设计要点：
  * 每个合包单一个目录 + 一个 SQLite 库；块内容按逻辑块号存放（每块固定 4096 字节），
    接收、校验、下载全程流式、单块缓冲，服务端 RSS 与 64 GiB 逻辑盘大小无关；
  * 一批文件先全部解析并比对，再在文件锁 + 事务内一次性提交：任一出错（冲突、坏魔数、
    坏 ZIP、块长/块数不符、截断、尾字节、空包、盘大小不一）则整批退回，
    已收分片不变，服务不中断；
  * 同一逻辑块被多个分片写入时按 4096 字节内容判定：内容相同则去重
    （RAW 与 FILL 跨块类型同样按展开后的字节比较）；内容不同则报冲突块号与分片名；
  * 撤片只移除该分片的写入关系；仍被其它分片写过的块原样保留；
  * 母包按合并后的块图重新规范化：未写区输出 DONT_CARE 跳过，可转 FILL 的 RAW
    改用 FILL，相邻同值 FILL 合并、相邻空洞合并；
  * 母包下载基于 SQLite WAL 的固定读快照流式生成，下载期间补传/撤片/清空不影响当次输出。
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import re
import shutil
import sqlite3
import struct
import time
import uuid
import zipfile
import zlib
from dataclasses import dataclass
from typing import Iterator

from sparse import (
    BLK_SZ,
    CHUNK_HDR_SZ,
    CHUNK_TYPE_DONT_CARE,
    CHUNK_TYPE_FILL,
    CHUNK_TYPE_RAW,
    FILE_HDR_SZ,
    KIND_CARE,
    KIND_FILL,
    KIND_RAW,
    MAGIC,
    MAJOR_VERSION,
    MINOR_VERSION,
    SparseError,
    _CHUNK_HDR,
    _FILE_HDR,
    _U32,
    load_image,
)

_COPY_BUF = 1024 * 1024
_OID_RE = re.compile(r"[0-9a-f]{32}")

# 合包单在服务器上的默认保留时间（秒）。
MERGE_TTL_DEFAULT = 3600

# 单个 ZIP 成员解压后的安全上限（MiB），防止解压炸弹；正常分片远小于此。
MAX_MEMBER_BYTES = int(os.environ.get("MERGE_MAX_MEMBER_MB", "4096")) * 1024 * 1024


class MergeError(Exception):
    """合包过程中的可展示错误；``item`` 指明出错项（文件名 / ZIP!成员名）。"""

    def __init__(self, message: str, item: str | None = None):
        super().__init__(message)
        self.item = item


class MergeConflict(MergeError):
    """同一块被不同内容写入。``conflicts`` 为 [{bn, names:[...]}]。"""

    def __init__(self, conflicts: list[dict]):
        self.conflicts = conflicts
        lines = ["检测到块内容冲突，本批已整体退回（已收分片保持不变）："]
        for c in conflicts[:10]:
            lines.append(f"  · 第 {c['bn']} 块（逻辑块号从 0 开始）：{'、'.join(c['names'])} "
                         "写入的内容不一致")
        if len(conflicts) > 10:
            lines.append(f"  ……另有 {len(conflicts) - 10} 处冲突")
        super().__init__("\n".join(lines), item="冲突块 " + ",".join(str(c["bn"]) for c in conflicts[:10]))


@dataclass
class Candidate:
    """本批中一个待提交分片（ZIP 的每个成员也算一个）。"""

    label: str          # 展示名：上传文件名，或 ``zip名!成员名``
    path: str           # 已落盘的合法 sparse 文件路径
    size: int
    total_blks: int
    chunks: int
    writes: int         # 实际写入的逻辑块数（RAW/FILL，不含 DONT_CARE）
    hashes: dict        # {逻辑块号: sha256 hex}
    parsed: object      # sparse.ParsedImage


def fill_value_of(buf: bytes) -> int | None:
    """若 4096 字节整块是同一个 4 字节图案的重复，返回该填充值，否则 None。"""
    word = buf[:4]
    if len(buf) == BLK_SZ and buf == word * (BLK_SZ // 4):
        return _U32.unpack(word)[0]
    return None


def coalesce_chunks(chunks: Iterator[bytes], limit: int = _COPY_BUF) -> Iterator[bytes]:
    """把小块字节流合并成至多 ``limit`` 字节的大块，降低 WSGI 写出次数。"""
    buf = bytearray()
    for chunk in chunks:
        buf.extend(chunk)
        while len(buf) >= limit:
            yield bytes(buf[:limit])
            del buf[:limit]
    if buf:
        yield bytes(buf)


class MergeStore:
    """合包单根目录管理：创建 / 打开 / TTL 清理。"""

    def __init__(self, root: str):
        self.root = root
        os.makedirs(root, exist_ok=True)

    def create_order(self) -> str:
        oid = uuid.uuid4().hex
        order_dir = os.path.join(self.root, oid)
        os.makedirs(order_dir, exist_ok=False)
        db_path = os.path.join(order_dir, "order.db")
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('created_at', ?)",
                (repr(time.time()),),
            )
            conn.commit()
        finally:
            conn.close()
        with open(os.path.join(order_dir, "lock"), "a"):
            pass
        return oid

    def get(self, oid: str | None):
        if not oid or not _OID_RE.fullmatch(oid):
            return None
        order_dir = os.path.join(self.root, oid)
        if not os.path.isdir(order_dir) or not os.path.isfile(os.path.join(order_dir, "order.db")):
            return None
        return MergeOrder(self, oid, order_dir)

    def cleanup(self, ttl_sec: int) -> None:
        cleanup_orders(self.root, ttl_sec)


def cleanup_orders(root: str, ttl_sec: int) -> None:
    """删除超过 TTL 且不再活动的合包单目录。"""
    now = time.time()
    try:
        entries = os.listdir(root)
    except OSError:
        return
    for entry in entries:
        if not _OID_RE.fullmatch(entry):
            continue
        order_dir = os.path.join(root, entry)
        try:
            mtimes = [os.path.getmtime(order_dir)]
            for name in ("order.db", "order.db-wal"):
                p = os.path.join(order_dir, name)
                if os.path.exists(p):
                    mtimes.append(os.path.getmtime(p))
            if now - max(mtimes) > ttl_sec:
                shutil.rmtree(order_dir, ignore_errors=True)
        except OSError:
            pass


_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shards (
    id        TEXT PRIMARY KEY,
    name      TEXT NOT NULL,
    size      INTEGER NOT NULL,
    chunks    INTEGER NOT NULL,
    writes    INTEGER NOT NULL,
    added_at  REAL NOT NULL,
    batch     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS blocks (
    bn   INTEGER PRIMARY KEY,   -- 逻辑块号（从 0 开始）
    data BLOB NOT NULL,         -- 展开后的 4096 字节块内容
    hash TEXT NOT NULL,         -- sha256(data) hex
    fill INTEGER                -- 可无损转 FILL 时的 4 字节值，否则 NULL
);
CREATE TABLE IF NOT EXISTS writers (
    bn       INTEGER NOT NULL,
    shard_id TEXT NOT NULL,
    PRIMARY KEY (bn, shard_id)
) WITHOUT ROWID;
"""


class MergeOrder:
    """单个合包单的状态与操作。"""

    def __init__(self, store: MergeStore, oid: str, order_dir: str):
        self.store = store
        self.oid = oid
        self.dir = order_dir
        self.db_path = os.path.join(order_dir, "order.db")
        self.lock_path = os.path.join(order_dir, "lock")

    # ---------- 基础设施 ----------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.execute("PRAGMA busy_timeout=30000")
        conn.row_factory = sqlite3.Row
        return conn

    def _lock(self):
        return _FileLock(self.lock_path)

    def _meta_total(self, conn: sqlite3.Connection) -> int | None:
        row = conn.execute("SELECT value FROM meta WHERE key='total_blks'").fetchone()
        return int(row["value"]) if row and row["value"] not in (None, "") else None

    # ---------- 状态 ----------

    def status(self) -> dict:
        conn = self._connect()
        try:
            total = self._meta_total(conn)
            meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta")}
            shards = [
                {
                    "id": r["id"],
                    "name": r["name"],
                    "size": r["size"],
                    "chunks": r["chunks"],
                    "writes": r["writes"],
                    "added_at": r["added_at"],
                }
                for r in conn.execute(
                    "SELECT id, name, size, chunks, writes, added_at "
                    "FROM shards ORDER BY rowid"
                )
            ]
            written = conn.execute("SELECT COUNT(*) AS c FROM blocks").fetchone()["c"]
            dedup = conn.execute(
                "SELECT COUNT(*) AS c FROM (SELECT bn FROM writers GROUP BY bn HAVING COUNT(*)>1)"
            ).fetchone()["c"]
            writer_rows = conn.execute("SELECT COUNT(*) AS c FROM writers").fetchone()["c"]
            bns = [r["bn"] for r in conn.execute("SELECT bn FROM blocks ORDER BY bn")]
        finally:
            conn.close()

        ranges: list[dict] = []
        if total:
            prev = -1
            for bn in bns:
                if bn > prev + 1:
                    ranges.append({"start": prev + 1, "end": bn - 1, "blocks": bn - prev - 1})
                prev = bn
            if prev + 1 < total:
                ranges.append({"start": prev + 1, "end": total - 1, "blocks": total - prev - 1})
        hole_blocks = sum(r["blocks"] for r in ranges)
        return {
            "order_id": self.oid,
            "total_blks": total,
            "logical_bytes": total * BLK_SZ if total else 0,
            "created_at": float(meta.get("created_at", time.time())),
            "updated_at": float(meta.get("updated_at", meta.get("created_at", time.time()))),
            "shard_count": len(shards),
            "shards": shards,
            "written_blocks": written,
            "dedup_blocks": dedup,
            "duplicate_writes": max(writer_rows - written, 0),
            "hole_blocks": hole_blocks,
            "hole_range_count": len(ranges),
            "hole_ranges": ranges,
        }

    # ---------- 批次接收 ----------

    def process_files(self, entries: list[tuple[str, str]]) -> dict:
        """处理一个上传批：``entries`` 为 ``[(展示文件名, 服务器上已保存路径), ...]``。

        整批成功才提交；任何错误抛 ``MergeError`` / ``MergeConflict``，状态不变。
        返回 ``{"state": status, "added_labels": [...], "write_occurrences": n}``。
        """
        if not entries:
            raise MergeError("本批没有可处理的文件（空批）")
        batch_id = uuid.uuid4().hex
        batch_dir = os.path.join(self.dir, "stage", batch_id)
        os.makedirs(batch_dir, exist_ok=True)
        try:
            candidates: list[Candidate] = []
            for idx, (name, path) in enumerate(entries):
                candidates.extend(self._expand_input(name, path, batch_dir, idx))
            if not candidates:
                raise MergeError("空包：本批没有解析出任何分片")

            with self._lock():
                conn = self._connect()
                try:
                    total = self._meta_total(conn)
                    for c in candidates:
                        if total is None:
                            total = c.total_blks
                        elif c.total_blks != total:
                            raise MergeError(
                                f"盘大小不一：分片「{c.label}」声明 {c.total_blks} 个逻辑块"
                                f"（{c.total_blks * BLK_SZ:,} 字节），本合包单已确定为 "
                                f"{total} 个逻辑块（{total * BLK_SZ:,} 字节）；"
                                "本批已整体退回，已收分片不变",
                                item=c.label,
                            )
                    conflicts = self._find_conflicts(conn, candidates)
                    if conflicts:
                        raise MergeConflict(conflicts)
                    self._commit(conn, candidates, total, batch_id)
                    conn.commit()
                    conn.execute(
                        "INSERT INTO meta(key, value) VALUES('updated_at', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (repr(time.time()),),
                    )
                    conn.commit()
                finally:
                    conn.close()

            state = self.status()
            return {
                "state": state,
                "added_labels": [c.label for c in candidates],
                "write_occurrences": sum(c.writes for c in candidates),
            }
        finally:
            shutil.rmtree(batch_dir, ignore_errors=True)

    def _expand_input(self, name: str, path: str, batch_dir: str, idx: int) -> list[Candidate]:
        if self._looks_like_zip(name, path):
            return self._read_zip(name, path, batch_dir, idx)
        return [self._parse_shard(name, path)]

    @staticmethod
    def _looks_like_zip(name: str, path: str) -> bool:
        if (name or "").lower().endswith(".zip"):
            return True
        try:
            with open(path, "rb") as f:
                head = f.read(4)
        except OSError:
            return False
        return head in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")

    def _read_zip(self, name: str, path: str, batch_dir: str, idx: int) -> list[Candidate]:
        try:
            zf = zipfile.ZipFile(path)
        except (zipfile.BadZipFile, OSError) as e:
            raise MergeError(f"ZIP 损坏：上传项「{name}」无法作为未加密 ZIP 打开（{e}）", item=name)

        try:
            infos = [zi for zi in zf.infolist() if not zi.is_dir()]
            if not infos:
                raise MergeError(f"空包：ZIP「{name}」内没有任何分片文件", item=name)
            candidates: list[Candidate] = []
            for mi, zi in enumerate(infos):
                label = f"{name}!{zi.filename}"
                dst = os.path.join(batch_dir, f"z{idx}-m{mi}.sparse")
                copied = 0
                try:
                    with zf.open(zi) as src, open(dst, "wb") as out:
                        while True:
                            chunk = src.read(_COPY_BUF)
                            if not chunk:
                                break
                            copied += len(chunk)
                            if copied > MAX_MEMBER_BYTES:
                                raise MergeError(
                                    f"ZIP 成员「{label}」解压后超过单成员上限 "
                                    f"{MAX_MEMBER_BYTES // (1024 * 1024)} MiB，已拒绝",
                                    item=label,
                                )
                            out.write(chunk)
                except MergeError:
                    raise
                except (zipfile.BadZipFile, zlib.error, EOFError, OSError, ValueError, RuntimeError) as e:
                    raise MergeError(
                        f"ZIP 损坏：读取「{name}」内成员「{zi.filename}」失败（{e}）；"
                        "加密 ZIP 不在支持范围内",
                        item=label,
                    )
                candidates.append(self._parse_shard(label, dst))
            return candidates
        finally:
            zf.close()

    def _parse_shard(self, label: str, path: str) -> Candidate:
        try:
            size = os.path.getsize(path)
        except OSError as e:
            raise MergeError(f"分片「{label}」无法读取（{e}）", item=label)
        if size == 0:
            raise MergeError(f"空包：分片「{label}」是 0 字节文件", item=label)
        try:
            parsed = load_image(path)
        except SparseError as e:
            raise MergeError(f"分片「{label}」不符合 v1.0 限定：{e}", item=label)

        hashes: dict[int, str] = {}
        try:
            with open(path, "rb") as f:
                pos = 0
                for it in parsed.items:
                    if it.kind == KIND_RAW:
                        for b in range(it.blocks):
                            f.seek(it.off + b * BLK_SZ)
                            buf = f.read(BLK_SZ)
                            if len(buf) != BLK_SZ:
                                raise MergeError(
                                    f"分片「{label}」内层截断：第 {pos + b} 块数据不完整",
                                    item=label,
                                )
                            hashes[pos + b] = hashlib.sha256(buf).hexdigest()
                    elif it.kind == KIND_FILL:
                        digest = hashlib.sha256(
                            _U32.pack(it.fill) * (BLK_SZ // 4)
                        ).hexdigest()
                        for b in range(it.blocks):
                            hashes[pos + b] = digest
                    pos += it.blocks
        except OSError as e:
            raise MergeError(f"分片「{label}」读取失败：{e}", item=label)

        writes = sum(it.blocks for it in parsed.items if it.kind != KIND_CARE)
        return Candidate(
            label=label, path=path, size=size, total_blks=parsed.total_blks,
            chunks=parsed.total_chunks, writes=writes, hashes=hashes, parsed=parsed,
        )

    def _find_conflicts(self, conn: sqlite3.Connection, candidates: list[Candidate]) -> list[dict]:
        committed = {r["bn"]: r["hash"] for r in conn.execute("SELECT bn, hash FROM blocks")}
        owners: dict[int, list[str]] = {}
        for r in conn.execute(
            "SELECT w.bn AS bn, s.name AS name "
            "FROM writers w JOIN shards s ON s.id = w.shard_id"
        ):
            owners.setdefault(r["bn"], []).append(r["name"])

        conflicts: list[dict] = []
        seen = dict(committed)
        for c in candidates:
            for bn, h in c.hashes.items():
                if bn in seen and seen[bn] != h:
                    names = owners.get(bn, []) + [c.label]
                    conflicts.append({
                        "bn": bn,
                        "names": list(dict.fromkeys(names)),
                    })
                else:
                    seen[bn] = h
                    owners.setdefault(bn, []).append(c.label)
        return conflicts

    def _commit(self, conn: sqlite3.Connection, candidates: list[Candidate],
                total: int, batch_id: str) -> list[str]:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('total_blks', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(total),),
        )
        added: list[str] = []
        now = time.time()
        for c in candidates:
            sid = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO shards(id, name, size, chunks, writes, added_at, batch) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sid, c.label, c.size, c.chunks, c.writes, now, batch_id),
            )
            added.append(c.label)
            with open(c.path, "rb") as f:
                pos = 0
                for it in c.parsed.items:
                    if it.kind == KIND_RAW:
                        for b in range(it.blocks):
                            bn = pos + b
                            f.seek(it.off + b * BLK_SZ)
                            buf = f.read(BLK_SZ)
                            h = hashlib.sha256(buf).hexdigest()
                            conn.execute(
                                "INSERT INTO blocks(bn, data, hash, fill) "
                                "VALUES (?, ?, ?, ?) ON CONFLICT(bn) DO NOTHING",
                                (bn, sqlite3.Binary(buf), h, fill_value_of(buf)),
                            )
                            conn.execute(
                                "INSERT OR IGNORE INTO writers(bn, shard_id) VALUES (?, ?)",
                                (bn, sid),
                            )
                    elif it.kind == KIND_FILL:
                        buf = _U32.pack(it.fill) * (BLK_SZ // 4)
                        h = hashlib.sha256(buf).hexdigest()
                        for b in range(it.blocks):
                            bn = pos + b
                            conn.execute(
                                "INSERT INTO blocks(bn, data, hash, fill) "
                                "VALUES (?, ?, ?, ?) ON CONFLICT(bn) DO NOTHING",
                                (bn, sqlite3.Binary(buf), h, it.fill),
                            )
                            conn.execute(
                                "INSERT OR IGNORE INTO writers(bn, shard_id) VALUES (?, ?)",
                                (bn, sid),
                            )
                    pos += it.blocks
        return added

    # ---------- 撤片 / 清空 ----------

    def withdraw(self, sid: str) -> dict:
        with self._lock():
            conn = self._connect()
            try:
                row = conn.execute("SELECT id, name FROM shards WHERE id=?", (sid,)).fetchone()
                if row is None:
                    raise MergeError("分片不存在或已被撤下，无法撤片", item=sid)
                bns = [r["bn"] for r in conn.execute(
                    "SELECT bn FROM writers WHERE shard_id=?", (sid,)
                )]
                for bn in bns:
                    conn.execute(
                        "DELETE FROM writers WHERE bn=? AND shard_id=?", (bn, sid)
                    )
                    still = conn.execute(
                        "SELECT 1 FROM writers WHERE bn=? LIMIT 1", (bn,)
                    ).fetchone()
                    if still is None:
                        conn.execute("DELETE FROM blocks WHERE bn=?", (bn,))
                conn.execute("DELETE FROM shards WHERE id=?", (sid,))
                remaining = conn.execute("SELECT COUNT(*) AS c FROM shards").fetchone()["c"]
                if remaining == 0:
                    conn.execute("DELETE FROM meta WHERE key='total_blks'")
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES('updated_at', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (repr(time.time()),),
                )
                conn.commit()
            finally:
                conn.close()
        return self.status()

    def clear(self) -> dict:
        with self._lock():
            conn = self._connect()
            try:
                conn.execute("DELETE FROM writers")
                conn.execute("DELETE FROM blocks")
                conn.execute("DELETE FROM shards")
                conn.execute("DELETE FROM meta WHERE key='total_blks'")
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES('updated_at', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (repr(time.time()),),
                )
                conn.commit()
            finally:
                conn.close()
        return self.status()

    # ---------- 母包合成 ----------

    def build_plan(self, conn: sqlite3.Connection, total: int) -> list[tuple]:
        """把已写块图规范化为输出段计划。

        段元组：``("care", n)`` / ``("fill", value, n)`` / ``("raw", start_bn, n)``。
        """
        rows = conn.execute("SELECT bn, fill FROM blocks ORDER BY bn").fetchall()
        plan: list[tuple] = []

        def add_care(n: int) -> None:
            if plan and plan[-1][0] == "care":
                plan[-1] = ("care", plan[-1][1] + n)
            else:
                plan.append(("care", n))

        def add_fill(value: int, n: int) -> None:
            if plan and plan[-1][0] == "fill" and plan[-1][1] == value:
                plan[-1] = ("fill", value, plan[-1][2] + n)
            else:
                plan.append(("fill", value, n))

        i = 0
        cur = 0
        while i < len(rows):
            bn = rows[i]["bn"]
            if bn > cur:
                add_care(bn - cur)
            j = i
            while j + 1 < len(rows) and rows[j + 1]["bn"] == rows[j]["bn"] + 1:
                j += 1
            run = rows[i:j + 1]
            k = 0
            while k < len(run):
                fv = run[k]["fill"]
                if fv is not None:
                    value = fv
                    m = 1
                    while k + m < len(run) and run[k + m]["fill"] == value:
                        m += 1
                    add_fill(value, m)
                    k += m
                else:
                    m = 1
                    while k + m < len(run) and run[k + m]["fill"] is None:
                        m += 1
                    plan.append(("raw", run[k]["bn"], m))
                    k += m
            cur = run[-1]["bn"] + 1
            i = j + 1
        if cur < total:
            add_care(total - cur)
        return plan

    def master_pieces(self) -> Iterator[bytes]:
        """流式生成单份 v1.0 母包的字节片段。

        使用独立连接并显式开启只读快照事务（WAL），生成期间其它请求对合包单的
        补传/撤片/清空不会改变本次输出。
        """
        state = self.status()
        total = state["total_blks"]
        if not total or state["written_blocks"] == 0:
            raise MergeError("合包单还没有已写块，无法生成母包")

        conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("BEGIN")  # 固定读快照
        try:
            plan = self.build_plan(conn, total)
            yield _FILE_HDR.pack(
                MAGIC, MAJOR_VERSION, MINOR_VERSION, FILE_HDR_SZ, CHUNK_HDR_SZ,
                BLK_SZ, total, len(plan), 0,
            )
            for seg in plan:
                kind = seg[0]
                if kind == "care":
                    n = seg[1]
                    yield _CHUNK_HDR.pack(CHUNK_TYPE_DONT_CARE, 0, n, CHUNK_HDR_SZ)
                elif kind == "fill":
                    _kind, value, n = seg
                    yield _CHUNK_HDR.pack(CHUNK_TYPE_FILL, 0, n, CHUNK_HDR_SZ + 4)
                    yield _U32.pack(value)
                else:
                    _kind, start, n = seg
                    yield _CHUNK_HDR.pack(
                        CHUNK_TYPE_RAW, 0, n, CHUNK_HDR_SZ + n * BLK_SZ
                    )
                    for bn in range(start, start + n):
                        row = conn.execute(
                            "SELECT data FROM blocks WHERE bn=?", (bn,)
                        ).fetchone()
                        yield bytes(row["data"])
        finally:
            conn.close()

    def write_master(self, path: str) -> int:
        """把母包写入指定路径（供工具/测试使用），返回文件大小。"""
        with open(path, "wb") as out:
            for piece in self.master_pieces():
                out.write(piece)
        return os.path.getsize(path)


class _FileLock:
    """order 目录下 lock 文件的排他锁，跨线程/进程串行化提交与撤清。"""

    def __init__(self, path: str):
        self.path = path
        self._f = None

    def __enter__(self):
        self._f = open(self.path, "a+")
        fcntl.flock(self._f.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            fcntl.flock(self._f.fileno(), fcntl.LOCK_UN)
        finally:
            self._f.close()
            self._f = None
        return False
