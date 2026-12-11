"""Android sparse 镜像分片工具的 Web 入口。"""

import os
import re
import shutil
import time
import uuid
import zipfile

from flask import Flask, abort, render_template, request, send_from_directory
from werkzeug.utils import secure_filename

from sparse import SparseError, split_image

JOBS_DIR = os.environ.get("JOBS_DIR", "/tmp/sparse-splitter-jobs")
JOB_TTL_SEC = int(os.environ.get("JOB_TTL_SEC", "3600"))
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "4096"))

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024

_JOB_RE = re.compile(r"[0-9a-f]{32}")
_NAME_RE = re.compile(r"[\w.\-]+")
_LIMIT_RE = re.compile(r"(\d+)([kKmMgG]?)[iI]?[bB]?")
_LIMIT_MULT = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}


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


@app.errorhandler(413)
def too_large(_):
    return (
        render_template(
            "index.html",
            error=f"文件超过上传上限（{MAX_UPLOAD_MB} MiB）",
            max_upload_mb=MAX_UPLOAD_MB,
        ),
        413,
    )


os.makedirs(JOBS_DIR, exist_ok=True)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
