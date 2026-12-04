#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""维护脚本：扫描本仓库受管文件，生成 manifest.json（sha256 清单）。

用法（仓库根目录）：
    python gen_manifest.py --version 2026-12-04.1

每次改动 scripts/prompts/triggers/config 下任何文件后，必须重跑本脚本并 push，
否则 bootstrap 的 sha256 校验会失败（这正是我们想要的防篡改行为）。
"""
import os
import sys
import json
import hashlib
import argparse

# 受管目录：只纳入这些，README/bootstrap.py/gen_manifest.py 自身不纳入（自举器自带）
MANAGED_DIRS = ("scripts", "prompts", "triggers", "config")
MANAGED_FILES = ()  # 根目录额外文件（放相对路径），默认无
SKIP_NAMES = ("manifest.json",)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", required=True, help="版本串，如 2026-12-04.1")
    ap.add_argument("--root", default=os.path.dirname(os.path.abspath(__file__)))
    args = ap.parse_args()

    root = os.path.abspath(args.root)
    files = {}
    for d in MANAGED_DIRS:
        base = os.path.join(root, d)
        if not os.path.isdir(base):
            continue
        for name in sorted(os.listdir(base)):
            p = os.path.join(base, name)
            if not os.path.isfile(p) or name in SKIP_NAMES:
                continue
            rel = d + "/" + name
            files[rel] = sha256(p)
    for rel in MANAGED_FILES:
        p = os.path.join(root, rel)
        if os.path.isfile(p):
            files[rel.replace("\\", "/")] = sha256(p)

    mf = {
        "version": args.version,
        "feature": "github-bootstrap-v1",
        "raw": "https://raw.githubusercontent.com/uicecube/WEIBO_GR/main",
        "files": files,
    }
    out = os.path.join(root, "manifest.json")
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(mf, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    print("manifest.json 已生成：%d 个文件，version=%s" % (len(files), args.version))
    for rel in files:
        print("  %s  %s" % (files[rel][:12], rel))


if __name__ == "__main__":
    main()
