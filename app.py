#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
图片按编号提取（Docker / Web 版）

图片命名规则：<编号>_<序号>.jpg，例如 MA2KHYW120HB48AA_153722.jpg
编号清单：txt 文件，每行一个编号
提取方式：复制到输出目录（平铺，不建子文件夹）
"""

import bisect
import os
import shutil
import threading
import time
import unicodedata
import uuid
from collections import deque

from flask import Flask, Response, abort, jsonify, render_template, request

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024 * 1024

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_IMAGES_DIR = os.environ.get("DEFAULT_IMAGES_DIR", os.path.join(BASE_DIR, "图片文件夹"))
DEFAULT_OUTPUT_DIR = os.environ.get("DEFAULT_OUTPUT_DIR", os.path.join(BASE_DIR, "输出目录"))
PORT = int(os.environ.get("PORT", "8765"))
JOB_TTL_SECONDS = 3600
LOG_KEEP = 2000

IMAGE_EXTS = {
    ".jpg", ".jpeg", ".png", ".heic", ".heif",
    ".tif", ".tiff", ".bmp", ".webp", ".gif",
}

jobs = {}
jobs_lock = threading.Lock()


@app.errorhandler(413)
def too_large(e):
    return jsonify({"error": "编号清单太大，请控制在 64MB 以内"}), 413


def decode_codes(raw):
    """按 BOM / UTF-8 / GBK 依次尝试解码编号清单"""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ValueError("无法识别清单文件编码（已尝试 UTF-8 / UTF-16 / GBK）")


def parse_codes(text):
    """去空行、去重，保留原顺序"""
    codes, seen = [], set()
    for line in text.splitlines():
        code = line.strip()
        if code and code not in seen:
            seen.add(code)
            codes.append(code)
    return codes


def index_images(src_dir, ignore_case):
    """
    递归扫描源目录中的图片，按文件名主干排序，便于按编号前缀二分查找。
    跳过隐藏目录及 NAS 缩略图目录（@eaDir、#recycle 等）。
    返回 (排序后的键列表, [(键, 路径, 文件名, 相对目录), ...])。
    """
    skip_dirs = {"@eaDir", "#recycle", "$RECYCLE.BIN"}
    files = []
    for root, dirs, names in os.walk(src_dir, onerror=lambda e: None):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in skip_dirs]
        for name in names:
            stem, ext = os.path.splitext(name)
            if ext.lower() not in IMAGE_EXTS:
                continue
            key = unicodedata.normalize("NFC", stem)
            if ignore_case:
                key = key.lower()
            rel = os.path.relpath(root, src_dir)
            files.append((key, os.path.join(root, name), name, rel))
    files.sort(key=lambda x: (x[0], x[3]))
    return [f[0] for f in files], files


def match_files(keys, files, code, ignore_case):
    """
    匹配 fileName == code 或 fileName 以 code + "_" 开头。
    编号本身含 "_" 时同样适用。
    """
    key = unicodedata.normalize("NFC", code)
    if ignore_case:
        key = key.lower()
    result = []
    i = bisect.bisect_left(keys, key)
    n = len(files)
    while i < n:
        stem_key, path, name, rel = files[i]
        if stem_key == key or stem_key.startswith(key + "_"):
            result.append((path, name, rel))
        elif not stem_key.startswith(key):
            break
        i += 1
    return result


class Job:
    def __init__(self):
        self.id = uuid.uuid4().hex
        self.lock = threading.Lock()
        self.status = "running"  # running / done / error / cancelled
        self.phase = "准备中"
        self.done = 0
        self.total = 0
        self.copied = 0
        self.skipped = 0
        self.failed = 0
        self.logs = deque(maxlen=LOG_KEEP)
        self.log_total = 0
        self.matched_codes = []
        self.unmatched = []
        self.summary = ""
        self.error = ""
        self.created = time.time()
        self.finished_at = None
        self.cancel_event = threading.Event()

    def log(self, text):
        with self.lock:
            self.logs.append(text)
            self.log_total += 1

    def set_phase(self, text):
        with self.lock:
            self.phase = text

    def snapshot(self, since):
        with self.lock:
            dropped = self.log_total - len(self.logs)
            start = max(0, since - dropped)
            return {
                "id": self.id,
                "status": self.status,
                "phase": self.phase,
                "done": self.done,
                "total": self.total,
                "copied": self.copied,
                "skipped": self.skipped,
                "failed": self.failed,
                "logs": list(self.logs)[start:],
                "log_index": self.log_total,
                "matched_count": len(self.matched_codes),
                "unmatched": list(self.unmatched) if self.status != "running" else [],
                "summary": self.summary,
                "error": self.error,
            }


def cleanup_jobs():
    cutoff = time.time() - JOB_TTL_SECONDS
    with jobs_lock:
        for jid in [j for j, job in jobs.items() if job.finished_at and job.finished_at < cutoff]:
            jobs.pop(jid, None)


def run_job(job, images_dir, out_dir, codes, ignore_case, overwrite):
    try:
        job.set_phase("扫描图片文件夹")
        job.log("清单中共 %d 个编号" % len(codes))

        keys, files = index_images(images_dir, ignore_case)
        job.log("文件夹中共找到 %d 个图片文件（含子目录）" % len(files))

        job.set_phase("匹配编号")
        plan, unmatched, matched_codes = [], [], []
        seen_paths = set()
        for code in codes:
            matched = match_files(keys, files, code, ignore_case)
            if not matched:
                unmatched.append(code)
                continue
            matched_codes.append(code)
            fresh = [(p, n, r) for p, n, r in matched if p not in seen_paths]
            if fresh:
                seen_paths.update(p for p, _, _ in fresh)
                plan.append((code, fresh))
            else:
                job.log("%s：图片已包含在其他编号中，不重复复制" % code)

        with job.lock:
            job.total = sum(len(f) for _, f in plan)
            job.matched_codes = matched_codes
            job.unmatched = unmatched
        job.log("匹配到 %d 个编号、共 %d 张图片；%d 个编号没有图片"
                % (len(matched_codes), job.total, len(unmatched)))

        job.set_phase("复制图片")
        written = set()
        for code, matched in plan:
            if job.cancel_event.is_set():
                break
            for src_path, name, rel in matched:
                if job.cancel_event.is_set():
                    break
                dst = os.path.join(out_dir, name)
                if dst in written:
                    with job.lock:
                        job.skipped += 1
                    job.log("[跳过] %s：与 %s 下的同名文件重复" % (name, rel))
                elif os.path.exists(dst) and not overwrite:
                    with job.lock:
                        job.skipped += 1
                else:
                    try:
                        shutil.copy2(src_path, dst)
                        written.add(dst)
                        with job.lock:
                            job.copied += 1
                    except OSError as e:
                        job.log("[失败] %s：%s" % (name, e))
                        with job.lock:
                            job.failed += 1
                with job.lock:
                    job.done += 1
            job.log("%s：%d 张" % (code, len(matched)))

        for code in unmatched:
            job.log("%s：没有匹配到图片" % code)

        with job.lock:
            job.summary = ("共 %d 个编号，%d 个有图片、%d 个无图片；复制 %d 张，跳过 %d 张（已存在），失败 %d 张"
                           % (len(codes), len(matched_codes), len(unmatched), job.copied, job.skipped, job.failed))
            job.status = "cancelled" if job.cancel_event.is_set() else "done"
            job.phase = "已停止" if job.cancel_event.is_set() else "完成"
            job.finished_at = time.time()
    except Exception as e:
        with job.lock:
            job.status = "error"
            job.phase = "出错"
            job.error = str(e)
            job.finished_at = time.time()


@app.get("/")
def index():
    return render_template(
        "index.html",
        images_dir=DEFAULT_IMAGES_DIR,
        output_dir=DEFAULT_OUTPUT_DIR,
    )


@app.post("/api/jobs")
def create_job():
    cleanup_jobs()

    images_dir = request.form.get("images_dir")
    images_dir = (DEFAULT_IMAGES_DIR if images_dir is None else images_dir).strip()
    out_dir = request.form.get("out_dir")
    out_dir = (DEFAULT_OUTPUT_DIR if out_dir is None else out_dir).strip()
    codes_path = (request.form.get("codes_path") or "").strip()
    ignore_case = request.form.get("ignore_case") == "1"
    overwrite = request.form.get("overwrite") == "1"

    if not os.path.isdir(images_dir):
        return jsonify({"error": "图片文件夹不存在：%s" % images_dir}), 400
    if not out_dir:
        return jsonify({"error": "请填写输出目录"}), 400
    if os.path.realpath(out_dir) == os.path.realpath(images_dir):
        return jsonify({"error": "输出目录不能与图片文件夹相同"}), 400
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as e:
        return jsonify({"error": "无法创建输出目录：%s" % e}), 400

    upload = request.files.get("codes_file")
    try:
        if upload and upload.filename:
            text = decode_codes(upload.read())
        elif codes_path:
            if not os.path.isfile(codes_path):
                return jsonify({"error": "编号清单不存在：%s" % codes_path}), 400
            with open(codes_path, "rb") as f:
                text = decode_codes(f.read())
        else:
            return jsonify({"error": "请上传编号清单或填写清单路径"}), 400
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    codes = parse_codes(text)
    if not codes:
        return jsonify({"error": "编号清单为空"}), 400

    job = Job()
    with jobs_lock:
        jobs[job.id] = job
    threading.Thread(
        target=run_job,
        args=(job, images_dir, out_dir, codes, ignore_case, overwrite),
        daemon=True,
    ).start()
    return jsonify({"job_id": job.id})


@app.get("/api/jobs/<job_id>")
def get_job(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "任务不存在或已过期"}), 404
    since = request.args.get("since", type=int) or 0
    return jsonify(job.snapshot(since))


@app.post("/api/jobs/<job_id>/cancel")
def cancel_job(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "任务不存在或已过期"}), 404
    job.cancel_event.set()
    return jsonify({"ok": True})


@app.get("/api/jobs/<job_id>/codes.txt")
def download_codes(job_id):
    """下载编号清单：type=matched 为已提取到图片的编号，type=unmatched 为无图片的编号"""
    kind = request.args.get("type", "matched")
    if kind not in ("matched", "unmatched"):
        abort(400)
    with jobs_lock:
        job = jobs.get(job_id)
    if not job:
        abort(404)
    with job.lock:
        lines = job.matched_codes if kind == "matched" else job.unmatched
    body = "\n".join(lines) + ("\n" if lines else "")
    return Response(body, mimetype="text/plain", headers={
        "Content-Disposition": 'attachment; filename="%s_codes.txt"' % kind,
    })


if __name__ == "__main__":
    os.makedirs(DEFAULT_IMAGES_DIR, exist_ok=True)
    os.makedirs(DEFAULT_OUTPUT_DIR, exist_ok=True)
    app.run(host="0.0.0.0", port=PORT, threaded=True)
