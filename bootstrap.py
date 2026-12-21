#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WEIBO_GR 自举器（github-bootstrap-v3）。

从 GitHub 拉取 manifest 与全部受管文件，逐一 sha256 校验，全部通过后才原子落地；
脚本 zip 自动解压到 <落地根目录>/weibo_scripts/。失败即停、绝不回退本地旧副本。

反缓存设计（v2）：raw.githubusercontent.com 对 main 分支路径有 CDN 缓存，push 后
不会立即生效，会让自举器卡在旧版。故：
  - 入口（见触发词）取本文件，多个来源依次尝试；
  - 本文件内部先取当前 commit sha，再用 raw/<sha>/<path> 不可变路径拉所有
    受管文件——sha 路径内容永不变化，CDN 缓存的也永远是正确内容。

多源重试（v3，network-resilience-v1）：云端出网会随机出现 502 / SSLEOF / 超时，
同一次任务里不同尝试可能给出不同错误码。故：
  - sha 来源两个：GitHub API（JSON）→ github.com 的 commits/main.atom（非 API、
    不同主机路径，API 被打断时仍可用）；
  - 文件来源三个：raw.githubusercontent.com/<sha>/ → cdn.jsdelivr.net/gh/<repo>@<sha>/
    → api.github.com/.../contents/<path>?ref=<sha>（与入口同通道，Accept: raw 直出原文）；
    三者对同一 sha 路径返回逐字节一致的内容，最终仍由 manifest 的 sha256 兜底；
  - 每个来源轮次之间退避；全部来源、全部轮次都失败才 BOOTSTRAP_FAIL。

用法：python bootstrap.py
可选：环境变量 WEIBO_GR_DIR 指定落地根目录；未设置时默认落地到 $HOME/.weibo_gr_run
（工作目录之外，避免平台把落地文件当作定时任务产物推送），并在工作目录建符号链接供相对路径使用。
"""
import os
import re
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
ATOM_COMMIT = "https://github.com/uicecube/WEIBO_GR/commits/main.atom"
RAW_BASE = "https://raw.githubusercontent.com/uicecube/WEIBO_GR"
MIRROR_BASE = "https://cdn.jsdelivr.net/gh/uicecube/WEIBO_GR@"
API_CONTENTS = "https://api.github.com/repos/uicecube/WEIBO_GR/contents"
FEATURE = "github-bootstrap-v3-noprod-cwd"
TIMEOUT = 25
RETRY = 3
BACKOFF = (2, 5)
SHA_RETRY = 4
SHA_BACKOFF = (2, 4, 8)
MAX_BYTES = 25 * 1024 * 1024
MANIFEST = "manifest.json"


def emit(tag, msg):
    try:
        print("%s: %s" % (tag, msg), flush=True)
    except Exception:
        pass


def _get(url):
    """单次匿名 GET；带大小上限。url 必须已编码完全。"""
    # contents 端点必须带 raw Accept 才直接返回文件原文（否则是 base64 JSON）。
    accept = ("application/vnd.github.raw"
              if "api.github.com" in url and "/contents/" in url
              else "application/vnd.github+json")
    req = urllib.request.Request(url, headers={
        "User-Agent": "weibo-gr-bootstrap/3.0",
        "Accept": accept,
    })
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        data = resp.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("文件超过 %d 字节上限" % MAX_BYTES)
    if not data:
        raise ValueError("拉取到空内容")
    return data


def fetch(url, mirrors=()):
    """主源 + 备用镜像，轮流重试；返回 bytes。

    mirrors 里任一项成功即返回，并打印 BOOTSTRAP_MIRROR 便于事后判断走了哪条路。
    只有「全部来源 × 全部轮次」都失败才抛错——云端 502/超时多为抖动，这样能吸收掉。
    """
    cands = [url] + [m for m in (mirrors or ()) if m and m != url]
    last = ""
    for attempt in range(1, RETRY + 1):
        for idx, cand in enumerate(cands):
            try:
                data = _get(cand)
                if idx:
                    emit("BOOTSTRAP_MIRROR", "第 %d 个来源成功：%s" % (idx + 1, cand.split("/")[2]))
                return data
            except Exception as exc:  # noqa: BLE001
                last = "%s %s @%s" % (type(exc).__name__, exc, cand.split("/")[2])
        if attempt < RETRY:
            time.sleep(BACKOFF[min(attempt - 1, len(BACKOFF) - 1)])
    raise RuntimeError("拉取失败（%d 轮 × %d 个来源，最后一次：%s）" % (RETRY, len(cands), last))


def resolve_sha():
    """取 main 当前 commit sha：GitHub API 优先，失败换 github.com 的 atom 订阅源。

    atom 走 github.com 而不是 api.github.com，是另一台主机、另一条路径，且不是 API，
    在「API 被网关打断」时仍可用；它不含 CDN 缓存，push 后立刻可见。
    """
    last = ""
    for attempt in range(1, SHA_RETRY + 1):
        try:
            info = json.loads(_get(API_COMMIT).decode("utf-8"))
            sha = info.get("sha")
            if sha and re.fullmatch(r"[0-9a-f]{40}", sha):
                if attempt > 1:
                    emit("BOOTSTRAP_MIRROR", "API 第 %d 次重试成功" % attempt)
                return sha, "api"
            raise ValueError("API 返回中无合法 sha")
        except Exception as exc:  # noqa: BLE001
            last = "api: %s %s" % (type(exc).__name__, exc)
        if attempt < SHA_RETRY:
            time.sleep(SHA_BACKOFF[min(attempt - 1, len(SHA_BACKOFF) - 1)])

    # 兜底：atom 订阅源里第一条 /commit/<40hex> 就是 main 头
    try:
        html = _get(ATOM_COMMIT).decode("utf-8", "replace")
        found = re.findall(r"/commit/([0-9a-f]{40})", html)
        if found:
            emit("BOOTSTRAP_MIRROR", "API 不可用，sha 取自 commits/main.atom")
            return found[0], "atom"
        last += " | atom: 未找到 commit id"
    except Exception as exc:  # noqa: BLE001
        last += " | atom: %s %s" % (type(exc).__name__, exc)
    raise RuntimeError("取 commit sha 失败（已重试 %d 轮 + atom 兜底）：%s" % (SHA_RETRY, last))


def raw_url(sha, path):
    """不可变 raw 路径：逐段 URL 编码（文件名含中文），sha 固定内容。"""
    encoded = "/".join(urllib.parse.quote(seg, safe="") for seg in path.strip("/").split("/"))
    return "%s/%s/%s" % (RAW_BASE, sha, encoded)


def mirror_url(sha, path):
    """同一内容的 jsDelivr 镜像路径（@sha 固定，逐字节等价，仍由 sha256 兜底）。"""
    encoded = "/".join(urllib.parse.quote(seg, safe="") for seg in path.strip("/").split("/"))
    return "%s%s/%s" % (MIRROR_BASE, sha, encoded)


def api_url(sha, path):
    """GitHub contents API 不可变 sha 路径；逐段编码，Accept: raw 直出原文。"""
    encoded = "/".join(urllib.parse.quote(seg, safe="") for seg in path.strip("/").split("/"))
    return "%s/%s?ref=%s" % (API_CONTENTS, encoded, sha)


def fetch_pinned(sha, path):
    """按 sha 拉受管文件：raw 为主，jsDelivr 与 GitHub API 为备。"""
    return fetch(raw_url(sha, path), [mirror_url(sha, path), api_url(sha, path)])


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


def link_into_cwd(root, cwd, stamp):
    """在工作目录建立指向外部落地目录的相对路径入口（no-product-files-in-cwd-v3）。

    平台会把工作目录里新出现的文件当「定时任务产物」推送通知。受管文件全部落地到
    $HOME/.weibo_gr_run 后，这里只在工作目录放符号链接（链接名是固定目录名，非产物文件），
    使任务提示词里的 prompts/ weibo_scripts/ config/ 相对路径照常可用；建链接失败
    （如 Windows 无权限）则回退为复制。工作目录不留真实落地文件，平台就不推送产物。
    """
    if os.path.normcase(os.path.abspath(root)) == os.path.normcase(os.path.abspath(cwd)):
        return
    for d in ("prompts", "triggers", "config", "weibo_scripts"):
        src = os.path.join(root, d)
        if not os.path.isdir(src):
            continue
        dst = os.path.join(cwd, d)
        try:
            if os.path.islink(dst) or os.path.isfile(dst):
                os.remove(dst)
            elif os.path.isdir(dst):
                shutil.rmtree(dst)
            os.symlink(src, dst)
        except Exception as exc:  # noqa: BLE001
            emit("BOOTSTRAP_LINK_FALLBACK", "%s: %s" % (d, type(exc).__name__))
            if not os.path.exists(dst):
                shutil.copytree(src, dst)
    try:
        shutil.copyfile(stamp, os.path.join(cwd, "WEIBO_GR_VERSION.txt"))
    except Exception:  # noqa: BLE001
        pass


def main():
    emit("BOOTSTRAP_START", FEATURE + " " + RAW_BASE)
    cwd_at_start = os.getcwd()
    # 默认落地到 $HOME 下的外部目录而非当前工作目录：平台只扫工作目录里的新文件推产物
    # 通知，脚本包/提示词/触发词放到外部即可避免（no-product-files-in-cwd-v3）。
    # 入口命令显式设置 WEIBO_GR_DIR 时以它为准。
    root = os.environ.get("WEIBO_GR_DIR") or os.path.join(os.path.expanduser("~"), ".weibo_gr_run")
    root = os.path.abspath(root)
    os.makedirs(root, exist_ok=True)

    # 1. 取当前 commit sha（API 优先，atom 兜底；都是无缓存路径）
    try:
        sha, sha_from = resolve_sha()
    except Exception as exc:  # noqa: BLE001
        emit("BOOTSTRAP_FAIL", "获取 commit sha 失败：%s" % exc)
        emit("BOOTSTRAP_HINT", "两个 sha 来源都不可达，说明本机到 github.com / api.github.com 的出网被阻断，"
                              "重跑任务无用，需先排查网络出网策略")
        return 2
    emit("BOOTSTRAP_SHA", "%s (via %s)" % (sha, sha_from))

    # 2. 用 sha 不可变路径拉 manifest
    try:
        mf = json.loads(fetch_pinned(sha, MANIFEST).decode("utf-8"))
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
                data = fetch_pinned(sha, rel)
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
        # 在工作目录只留符号链接（回退时复制），供相对路径引用；真实文件全在外部目录
        link_into_cwd(root, cwd_at_start, stamp)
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
