#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WEIBO_GR 自举器（github-bootstrap-v1）。

从固定 GitHub raw 地址拉取 manifest 与全部受管文件，逐一 sha256 校验，
全部通过后再原子落地；脚本 zip 自动解压到 ./weibo_scripts/。
失败即停、绝不回退本地旧副本。定时任务（无会话）与会话触发走同一条路径。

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
import urllib.error
import urllib.parse
import zipfile
import tempfile

RAW = "https://raw.githubusercontent.com/uicecube/WEIBO_GR/main"
FEATURE = "github-bootstrap-v1"
TIMEOUT = 30
RETRY = 3
MAX_BYTES = 25 * 1024 * 1024
MANIFEST = "manifest.json"


def emit(tag, msg):
    try:
        print("%s: %s" % (tag, msg), flush=True)
    except Exception:
        pass


def fetch(path):
    """匿名拉取单个文件；路径做 URL 编码（文件名含中文）；带重试与大小上限。"""
    # 逐段编码：保留 / 分隔符，中文文件名转成 %XX，否则 urllib 用 ascii 编码会抛 UnicodeEncodeError
    encoded = "/".join(urllib.parse.quote(seg, safe="") for seg in path.lstrip("/").split("/"))
    url = RAW + "/" + encoded
    last = ""
    for attempt in range(1, RETRY + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "weibo-gr-bootstrap/1.0"})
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
    raise RuntimeError("拉取失败 %s（重试 %d 次）：%s" % (url, RETRY, last))


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def safe_rel(rel):
    """防目录穿越：只接受 manifest 里的相对路径，拒绝绝对路径与 .. """
    rel = rel.replace("\\", "/").lstrip("/")
    parts = [p for p in rel.split("/") if p not in ("", ".", "..")]
    if not parts:
        raise ValueError("非法路径")
    return "/".join(parts)


def land(rel, data, root, tmp_root):
    """把单个受管文件落地到临时目录；返回若干 (目标相对路径, 临时文件绝对路径) 供提交。"""
    rel = safe_rel(rel)
    out = []
    filename = os.path.basename(rel)

    if rel.startswith("scripts/") and filename.endswith(".zip"):
        # 脚本包：临时目录里保存 zip，并解压到 weibo_scripts/
        zip_tmp = os.path.join(tmp_root, "weibo_cloud_scripts.zip")
        with open(zip_tmp, "wb") as fh:
            fh.write(data)
        unzip_dir = os.path.join(tmp_root, "weibo_scripts")
        with zipfile.ZipFile(zip_tmp) as zf:
            for name in zf.namelist():
                # 拒绝 zip 内的目录穿越
                target = safe_rel(name)
                dest = os.path.join(unzip_dir, target)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with zf.open(name) as src, open(dest, "wb") as dst:
                    shutil.copyfileobj(src, dst)
        out.append(("weibo_cloud_scripts.zip", zip_tmp))
        out.append(("weibo_scripts", unzip_dir))
    elif rel.startswith("prompts/"):
        d = os.path.join(tmp_root, "prompts")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, filename)
        with open(p, "wb") as fh:
            fh.write(data)
        out.append(("prompts/" + filename, p))
    elif rel.startswith("triggers/"):
        d = os.path.join(tmp_root, "triggers")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, filename)
        with open(p, "wb") as fh:
            fh.write(data)
        out.append(("triggers/" + filename, p))
    elif rel.startswith("config/"):
        d = os.path.join(tmp_root, "config")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, filename)
        with open(p, "wb") as fh:
            fh.write(data)
        out.append(("config/" + filename, p))
    else:
        # 其余文件按原名落地到根目录
        p = os.path.join(tmp_root, filename)
        with open(p, "wb") as fh:
            fh.write(data)
        out.append((filename, p))
    return out


def commit(items, root):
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
    emit("BOOTSTRAP_START", FEATURE + " " + RAW)
    root = os.environ.get("WEIBO_GR_DIR") or os.getcwd()
    root = os.path.abspath(root)
    os.makedirs(root, exist_ok=True)

    # 1. 拉 manifest
    try:
        mf_bytes = fetch(MANIFEST)
        mf = json.loads(mf_bytes.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        emit("BOOTSTRAP_FAIL", "manifest 拉取/解析失败：%s" % exc)
        return 2

    version = mf.get("version")
    files = mf.get("files")
    if not version or not isinstance(files, dict) or not files:
        emit("BOOTSTRAP_FAIL", "manifest 缺少 version/files，或格式非法")
        return 2

    # 2. 全部拉取并校验到临时目录（未通过前不碰任何本地文件）
    tmp_root = tempfile.mkdtemp(prefix="weibo_gr_")
    try:
        staged = []
        for rel, want in files.items():
            try:
                data = fetch(rel)
            except Exception as exc:  # noqa: BLE001
                emit("BOOTSTRAP_FAIL", "拉取 %s 失败：%s" % (rel, exc))
                return 3
            got = sha256(data)
            if str(want).lower() != got:
                emit("BOOTSTRAP_FAIL", "%s sha256 不符（期望 %s，实际 %s）" % (rel, want, got))
                return 4
            staged.extend(land(rel, data, root, tmp_root))
        emit("BOOTSTRAP_VERIFY_OK", "%d 个文件校验通过 version=%s" % (len(files), version))

        # 3. 全部通过后才落地
        commit(staged, root)

        # 4. 写版本自证文件
        stamp = os.path.join(root, "WEIBO_GR_VERSION.txt")
        with open(stamp, "w", encoding="utf-8") as fh:
            fh.write("version=%s\nfeature=%s\nraw=%s\nfiles=%d\n" % (version, FEATURE, RAW, len(files)))
        emit("BOOTSTRAP_OK", "version=%s files=%d root=%s" % (version, len(files), root))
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
