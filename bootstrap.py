#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WEIBO_GR 自举器（github-bootstrap-v2）。

从 GitHub 拉取 manifest 与全部受管文件，逐一 sha256 校验，全部通过后才原子落地；
脚本 zip 自动解压到 ./weibo_scripts/。失败即停、绝不回退本地旧副本。

反缓存设计（v2）：raw.githubusercontent.com 对 main 分支路径有 CDN 缓存，push 后
不会立即生效，会让自举器卡在旧版。故：
  - 入口（见触发词）用 GitHub API 取本文件，API 无缓存；
  - 本文件内部先从 API 取当前 commit sha，再用 raw/<sha>/<path> 不可变路径拉所有
    受管文件——sha 路径内容永不变化，CDN 缓存的也永远是正确内容。

用法：python bootstrap.py
可选：环境变量 WEIBO_GR_DIR 指定落地根目录（默认当前工作目录）。
"""
import os
import sys
import json
import time
import hashlib
import shutil
import urllib.request
import urllib.parse
import zipfile
import tempfile

API_COMMIT = "https://api.github.com/repos/uicecube/WEIBO_GR/commits/main"
RAW_BASE = "https://raw.githubusercontent.com/uicecube/WEIBO_GR"
FEATURE = "github-bootstrap-v2"
TIMEOUT = 30
RETRY = 3
MAX_BYTES = 25 * 1024 * 1024
MANIFEST = "manifest.json"


def emit(tag, msg):
    try:
        print("%s: %s" % (tag, msg), flush=True)
    except Exception:
        pass


def fetch(url):
    """匿名拉取任意 URL；带重试与大小上限；返回 bytes。url 必须已编码完全。"""
    last = ""
    for attempt in range(1, RETRY + 1):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "weibo-gr-bootstrap/2.0",
                "Accept": "application/vnd.github+json",
            })
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                data = resp.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ValueError("文件超过 %d 字节上限" % MAX_BYTES)
            if not data:
                raise ValueError("拉取到空内容")
            return data
        except Exception as exc:  # noqa: BLE001
            last = "%s %s" % (type(exc).__name__, exc)
            if attempt < RETRY:
                time.sleep(1.5 * attempt)
    raise RuntimeError("拉取失败（重试 %d 次）：%s" % (RETRY, last))


def raw_url(sha, path):
    """不可变 raw 路径：逐段 URL 编码（文件名含中文），sha 固定内容。"""
    encoded = "/".join(urllib.parse.quote(seg, safe="") for seg in path.strip("/").split("/"))
    return "%s/%s/%s" % (RAW_BASE, sha, encoded)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def safe_rel(rel):
    """防目录穿越：只接受 manifest 里的相对路径，拒绝绝对路径与 .. """
    rel = rel.replace("\\", "/").lstrip("/")
    parts = [p for p in rel.split("/") if p not in ("", ".", "..")]
    if not parts:
        raise ValueError("非法路径")
    return "/".join(parts)


def land(rel, data, tmp_root):
    """把单个受管文件落地到临时目录；返回若干 (目标相对路径, 临时文件绝对路径)。"""
    rel = safe_rel(rel)
    out = []
    filename = os.path.basename(rel)

    if rel.startswith("scripts/") and filename.endswith(".zip"):
        zip_tmp = os.path.join(tmp_root, "weibo_cloud_scripts.zip")
        with open(zip_tmp, "wb") as fh:
            fh.write(data)
        unzip_dir = os.path.join(tmp_root, "weibo_scripts")
        with zipfile.ZipFile(zip_tmp) as zf:
            for name in zf.namelist():
                target = safe_rel(name)
                dest = os.path.join(unzip_dir, target)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with zf.open(name) as src, open(dest, "wb") as dst:
                    shutil.copyfileobj(src, dst)
        out.append(("weibo_cloud_scripts.zip", zip_tmp))
        out.append(("weibo_scripts", unzip_dir))
    elif rel.startswith(("prompts/", "triggers/", "config/")):
        d = os.path.join(tmp_root, rel.split("/")[0])
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, filename)
        with open(p, "wb") as fh:
            fh.write(data)
        out.append((rel, p))
    else:
        p = os.path.join(tmp_root, filename)
        with open(p, "wb") as fh:
            fh.write(data)
        out.append((filename, p))
    return out


def commit_files(items, root):
    """原子提交：逐项把临时文件移动到落地根目录（目录先清空再替换）。"""
    for rel, src in items:
        dst = os.path.join(root, rel)
        parent = os.path.dirname(dst)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        if os.path.isdir(dst):
            shutil.rmtree(dst)
        elif os.path.exists(dst):
            os.remove(dst)
        shutil.move(src, dst)


def main():
    emit("BOOTSTRAP_START", FEATURE + " " + RAW_BASE)
    root = os.environ.get("WEIBO_GR_DIR") or os.getcwd()
    root = os.path.abspath(root)
    os.makedirs(root, exist_ok=True)

    # 1. 从 API 取当前 commit sha（API 无 CDN 缓存，总是最新）
    try:
        info = json.loads(fetch(API_COMMIT).decode("utf-8"))
        sha = info.get("sha")
        if not sha:
            raise ValueError("API 返回中无 sha")
    except Exception as exc:  # noqa: BLE001
        emit("BOOTSTRAP_FAIL", "获取 commit sha 失败：%s" % exc)
        return 2
    emit("BOOTSTRAP_SHA", sha)

    # 2. 用 sha 不可变路径拉 manifest
    try:
        mf = json.loads(fetch(raw_url(sha, MANIFEST)).decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        emit("BOOTSTRAP_FAIL", "manifest 拉取/解析失败：%s" % exc)
        return 2

    version = mf.get("version")
    files = mf.get("files")
    if not version or not isinstance(files, dict) or not files:
        emit("BOOTSTRAP_FAIL", "manifest 缺少 version/files，或格式非法")
        return 2

    # 3. 用同一 sha 拉全部文件并校验到临时目录（未通过前不碰任何本地文件）
    tmp_root = tempfile.mkdtemp(prefix="weibo_gr_")
    try:
        staged = []
        for rel, want in files.items():
            try:
                data = fetch(raw_url(sha, rel))
            except Exception as exc:  # noqa: BLE001
                emit("BOOTSTRAP_FAIL", "拉取 %s 失败：%s" % (rel, exc))
                return 3
            got = sha256(data)
            if str(want).lower() != got:
                emit("BOOTSTRAP_FAIL", "%s sha256 不符（期望 %s，实际 %s）" % (rel, want, got))
                return 4
            staged.extend(land(rel, data, tmp_root))
        emit("BOOTSTRAP_VERIFY_OK", "%d 个文件校验通过 version=%s sha=%s" % (len(files), version, sha[:12]))

        # 4. 全部通过后才落地
        commit_files(staged, root)

        stamp = os.path.join(root, "WEIBO_GR_VERSION.txt")
        with open(stamp, "w", encoding="utf-8") as fh:
            fh.write("version=%s\nfeature=%s\ncommit=%s\nfiles=%d\n" % (version, FEATURE, sha, len(files)))
        emit("BOOTSTRAP_OK", "version=%s files=%d commit=%s root=%s" % (version, len(files), sha[:12], root))
        return 0
    except Exception as exc:  # noqa: BLE001
        emit("BOOTSTRAP_FAIL", "落地阶段异常：%s" % exc)
        return 5
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        emit("BOOTSTRAP_FAIL", "未预期异常：%s" % exc)
        sys.exit(6)
