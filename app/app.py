"""Android sparse 镜像工具的 Web 入口。

包含两套功能：
  * 原有的镜像拆分（``/``、``/split``、``/jobs/...``），保持不变；
  * 新增的合包单（``/merge``）：分批接收分片 / 未加密 ZIP，块级去重、冲突校验、
    撤片 / 清空，并下载重新规范化的单份 v1.0 母包。
"""

import os
import re
import shutil
import tempfile
import time
import uuid
import zipfile

from flask import (
    Flask,
    Response,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)
from werkzeug.utils import secure_filename

from merge import (
    MERGE_TTL_DEFAULT,
    MergeConflict,
    MergeError,
    MergeStore,
    coalesce_chunks,
)
from sparse import SparseError, split_image

JOBS_DIR = os.environ.get("JOBS_DIR", "/tmp/sparse-splitter-jobs")
JOB_TTL_SEC = int(os.environ.get("JOB_TTL_SEC", "3600"))
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "4096"))

MERGE_DIR = os.environ.get("MERGE_DIR", "/tmp/sparse-merge-orders")
MERGE_TTL_SEC = int(os.environ.get("MERGE_TTL_SEC", str(MERGE_TTL_DEFAULT)))

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024

_JOB_RE = re.compile(r"[0-9a-f]{32}")
_NAME_RE = re.compile(r"[\w.\-]+")
_LIMIT_RE = re.compile(r"(\d+)([kKmMgG]?)[iI]?[bB]?")
_LIMIT_MULT = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}

merge_store = MergeStore(MERGE_DIR)


@app.template_filter("datetime")
def _format_datetime(ts):
    """把 epoch 秒格式化为本地时间字符串（服务端首屏渲染用）。"""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except (TypeError, ValueError):
        return ""


def parse_limit(text):
    """解析单片字节上限，支持 4096 / 4K / 4KiB / 16M 等写法。"""
    m = _LIMIT_RE.fullmatch((text or "").strip().replace(" ", "").replace("_", ""))
    if not m:
        raise SparseError(
            "限额格式不正确：请输入正整数字节数，可带 K/M/G 后缀（如 4194304 或 4M）"
        )
    limit = int(m.group(1)) * _LIMIT_MULT[m.group(2).lower()]
    if limit <= 0:
        raise SparseError("限额必须大于 0")
    return limit


def _cleanup_jobs():
    now = time.time()
    try:
        entries = os.listdir(JOBS_DIR)
    except OSError:
        return
    for entry in entries:
        path = os.path.join(JOBS_DIR, entry)
        try:
            if now - os.path.getmtime(path) > JOB_TTL_SEC:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 原有：镜像拆分
# ---------------------------------------------------------------------------


@app.get("/")
def index():
    return render_template("index.html", max_upload_mb=MAX_UPLOAD_MB)


@app.post("/split")
def split():
    _cleanup_jobs()
    limit_text = request.form.get("limit", "")
    try:
        limit = parse_limit(limit_text)
    except SparseError as e:
        return render_template(
            "index.html", error=str(e), limit_value=limit_text,
            max_upload_mb=MAX_UPLOAD_MB,
        )

    upload = request.files.get("image")
    if upload is None or not upload.filename:
        return render_template(
            "index.html", error="请选择要上传的镜像文件", limit_value=limit_text,
            max_upload_mb=MAX_UPLOAD_MB,
        )

    job = uuid.uuid4().hex
    jobdir = os.path.join(JOBS_DIR, job)
    os.makedirs(jobdir)
    src_path = os.path.join(jobdir, "input.sparse")
    upload.save(src_path)

    base = secure_filename(upload.filename) or "image"
    if base.lower().endswith(".sparse"):
        base = base[: -len(".sparse")]

    try:
        result = split_image(src_path, limit, jobdir, base)
    except SparseError as e:
        shutil.rmtree(jobdir, ignore_errors=True)
        return render_template(
            "index.html", error=str(e), limit_value=limit_text,
            max_upload_mb=MAX_UPLOAD_MB,
        )

    zip_name = f"{base}-parts.zip"
    with zipfile.ZipFile(os.path.join(jobdir, zip_name), "w", zipfile.ZIP_DEFLATED) as z:
        for piece in result.pieces:
            z.write(piece.path, arcname=piece.name)
    os.remove(src_path)  # 原件不再保留，节省磁盘

    view = {
        "job": job,
        "zip_name": zip_name,
        "pieces": result.pieces,
        "total_blks": result.total_blks,
        "logical_bytes": result.logical_bytes,
        "total_chunks": result.total_chunks,
        "norm_chunks": result.norm_chunks,
        "converted_runs": result.converted_runs,
        "converted_blocks": result.converted_blocks,
    }
    return render_template(
        "index.html", result=view, limit_value=limit_text, max_upload_mb=MAX_UPLOAD_MB
    )


@app.get("/jobs/<job>/<name>")
def download(job, name):
    if not _JOB_RE.fullmatch(job) or not _NAME_RE.fullmatch(name):
        abort(404)
    jobdir = os.path.join(JOBS_DIR, job)
    if not os.path.isdir(jobdir):
        abort(404)
    return send_from_directory(jobdir, name, as_attachment=True)


# ---------------------------------------------------------------------------
# 新增：合包单（分片 / ZIP 分批合并）
# ---------------------------------------------------------------------------


def _save_request_files():
    """把本次请求中的全部文件字段流式保存到临时目录。

    返回 ``(tmpdir, [(原始文件名, 保存路径), ...])``；不限制字段名，
    这样表单（``files`` / ``file`` / 其它）与程序调用都能工作。
    """
    tmpdir = tempfile.mkdtemp(prefix="merge-upload-")
    entries = []
    for idx, (_field, storage) in enumerate(request.files.items(multi=True)):
        name = storage.filename or f"upload-{idx}"
        if not name:
            continue
        dst = os.path.join(tmpdir, f"input-{idx}.bin")
        storage.save(dst)
        entries.append((name, dst))
    return tmpdir, entries


def _render_workbench(oid, *, error=None, message=None, status_code=200):
    order = merge_store.get(oid)
    if order is None:
        abort(404)
    state = order.status()
    return render_template(
        "merge.html", state=state, error=error, message=message,
        max_upload_mb=MAX_UPLOAD_MB,
    ), status_code


@app.get("/merge")
def merge_landing():
    merge_store.cleanup(MERGE_TTL_SEC)
    return render_template("merge.html", state=None, max_upload_mb=MAX_UPLOAD_MB)


@app.post("/merge/create")
def merge_create_form():
    merge_store.cleanup(MERGE_TTL_SEC)
    oid = merge_store.create_order()
    return redirect(url_for("merge_workbench", oid=oid), code=303)


@app.get("/merge/<oid>")
def merge_workbench(oid):
    order = merge_store.get(oid)
    if order is None:
        abort(404)
    return render_template(
        "merge.html", state=order.status(), error=None, message=None,
        max_upload_mb=MAX_UPLOAD_MB,
    )


@app.post("/merge/<oid>/upload")
def merge_upload_form(oid):
    order = merge_store.get(oid)
    if order is None:
        abort(404)
    tmpdir, entries = _save_request_files()
    try:
        if not entries:
            # 与 /split 一致：表单提交的校验错误以 200 渲染回工作台，便于无 JS 调用方展示
            return _render_workbench(
                oid, error="请选择至少一个分片或 ZIP 文件后再上传（本批为空）"
            )
        try:
            result = order.process_files(entries)
        except MergeError as e:
            return _render_workbench(oid, error=str(e))
        labels = "、".join(result["added_labels"][:5])
        more = f" 等 {len(result['added_labels'])} 项" if len(result["added_labels"]) > 5 else ""
        return _render_workbench(
            oid,
            message=(
                f"本批已接收 {len(result['added_labels'])} 个分片（{labels}{more}），"
                f"新增写入 {result['write_occurrences']} 个块次；重传/同内容块已自动去重。"
            ),
        )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@app.post("/merge/<oid>/withdraw/<sid>")
def merge_withdraw_form(oid, sid):
    order = merge_store.get(oid)
    if order is None:
        abort(404)
    try:
        order.withdraw(sid)
    except MergeError:
        abort(404)
    return redirect(url_for("merge_workbench", oid=oid), code=303)


@app.post("/merge/<oid>/clear")
def merge_clear_form(oid):
    order = merge_store.get(oid)
    if order is None:
        abort(404)
    order.clear()
    return redirect(url_for("merge_workbench", oid=oid), code=303)


# ---- 合包单 JSON API（供页面脚本与程序化调用） ----


@app.post("/merge/api/orders")
def merge_api_create():
    oid = merge_store.create_order()
    return jsonify({"ok": True, "order_id": oid}), 201


@app.post("/merge/api/upload")
def merge_api_upload_one_shot():
    """一步式入口：新建合包单并处理本批文件（适合简单脚本/校验器）。

    需要分批时先用 ``POST /merge/api/orders`` 建单，再多次调用
    ``/merge/api/orders/<oid>/batches``。
    """
    oid = merge_store.create_order()
    order = merge_store.get(oid)
    tmpdir, entries = _save_request_files()
    try:
        if not entries:
            return jsonify({"ok": False, "order_id": oid,
                            "error": "本批没有文件：请选择至少一个分片或 ZIP"}), 400
        try:
            result = order.process_files(entries)
        except MergeConflict as e:
            return jsonify({
                "ok": False, "order_id": oid, "error": str(e), "item": e.item,
                "conflicts": e.conflicts, "state": order.status(),
            }), 409
        except MergeError as e:
            return jsonify({
                "ok": False, "order_id": oid, "error": str(e), "item": e.item,
                "state": order.status(),
            }), 400
        return jsonify({
            "ok": True, "order_id": oid, "state": result["state"],
            "added_labels": result["added_labels"],
            "write_occurrences": result["write_occurrences"],
        }), 201
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@app.get("/merge/api/orders/<oid>")
def merge_api_status(oid):
    order = merge_store.get(oid)
    if order is None:
        return jsonify({"ok": False, "error": "合包单不存在或已过期清理"}), 404
    return jsonify({"ok": True, "state": order.status()})


@app.post("/merge/api/orders/<oid>/batches")
def merge_api_batch(oid):
    order = merge_store.get(oid)
    if order is None:
        return jsonify({"ok": False, "error": "合包单不存在或已过期清理"}), 404
    tmpdir, entries = _save_request_files()
    try:
        if not entries:
            return jsonify({"ok": False, "error": "本批没有文件：请选择至少一个分片或 ZIP"}), 400
        try:
            result = order.process_files(entries)
        except MergeConflict as e:
            return jsonify({
                "ok": False, "error": str(e), "item": e.item, "conflicts": e.conflicts,
                "state": order.status(),
            }), 409
        except MergeError as e:
            return jsonify({
                "ok": False, "error": str(e), "item": e.item,
                "state": order.status(),
            }), 400
        return jsonify({
            "ok": True, "state": result["state"],
            "added_labels": result["added_labels"],
            "write_occurrences": result["write_occurrences"],
        }), 200
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@app.post("/merge/api/orders/<oid>/shards/<sid>/withdraw")
def merge_api_withdraw(oid, sid):
    order = merge_store.get(oid)
    if order is None:
        return jsonify({"ok": False, "error": "合包单不存在或已过期清理"}), 404
    try:
        state = order.withdraw(sid)
    except MergeError as e:
        return jsonify({"ok": False, "error": str(e)}), 404
    return jsonify({"ok": True, "state": state})


@app.post("/merge/api/orders/<oid>/clear")
def merge_api_clear(oid):
    order = merge_store.get(oid)
    if order is None:
        return jsonify({"ok": False, "error": "合包单不存在或已过期清理"}), 404
    return jsonify({"ok": True, "state": order.clear()})


@app.get("/merge/api/orders/<oid>/master")
def merge_api_master(oid):
    order = merge_store.get(oid)
    if order is None:
        abort(404)
    state = order.status()
    if not state["total_blks"] or state["written_blocks"] == 0:
        return jsonify({"ok": False, "error": "合包单尚无已写块，无法下载母包"}), 400
    filename = f"merge-master-{oid[:8]}-{state['total_blks']}blk.sparse"
    return Response(
        coalesce_chunks(order.master_pieces()),
        mimetype="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.errorhandler(413)
def too_large(_):
    if request.path.startswith("/merge/"):
        if request.path.startswith("/merge/api/"):
            return jsonify(
                {"ok": False, "error": f"上传内容超过上限（{MAX_UPLOAD_MB} MiB）"}
            ), 413
        oid_match = _JOB_RE.search(request.path)
        oid = oid_match.group(0) if oid_match else None
        try:
            return _render_workbench(
                oid or "",
                error=f"上传内容超过上限（{MAX_UPLOAD_MB} MiB），请分批上传或减小批次",
                status_code=413,
            )
        except Exception:
            return render_template(
                "merge.html", state=None,
                error=f"上传内容超过上限（{MAX_UPLOAD_MB} MiB），请分批上传",
                max_upload_mb=MAX_UPLOAD_MB,
            ), 413
    return (
        render_template(
            "index.html",
            error=f"文件超过上传上限（{MAX_UPLOAD_MB} MiB）",
            max_upload_mb=MAX_UPLOAD_MB,
        ),
        413,
    )


os.makedirs(JOBS_DIR, exist_ok=True)
os.makedirs(MERGE_DIR, exist_ok=True)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
