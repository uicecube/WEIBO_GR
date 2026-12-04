# WEIBO_GR · 微博任务技能包（GitHub 权威源版）

本仓库是微博任务脚本与提示词的**唯一权威源**。定时任务和日常会话都从这里拉取最新版本，不再依赖资料库里的提示词副本，彻底避免"读到旧版提示词导致执行错误"。

## 工作原理

每次执行任务前，先运行一次自举器：

```bash
python -c "import urllib.request,base64,json;u='https://api.github.com/repos/uicecube/WEIBO_GR/contents/bootstrap.py';d=json.load(urllib.request.urlopen(u,timeout=30));open('bootstrap.py','wb').write(base64.b64decode(d['content']))" && python bootstrap.py
```

自举器会：
1. 从本仓库匿名拉取 `manifest.json`（版本 + 全部文件的 sha256）；
2. 逐个拉取 `scripts/` `prompts/` `triggers/` `config/` 下的文件并校验 sha256；
3. **全部通过后才落地**：脚本包解压到 `weibo_scripts/`，提示词到 `prompts/`，触发词到 `triggers/`，配置模板到 `config/`；
4. 打印 `BOOTSTRAP_OK:`（含版本号）。看到这一行才算成功，才能继续执行任务。

任何一步失败（网络不通、sha256 不符、目录不可写）都会打印 `BOOTSTRAP_FAIL:` 并以非零码退出，**不落地、不用旧文件**。

## 为什么定时任务也能用

GitHub API 与 raw 都是公网匿名可读的，不需要会话票据、不需要资料库连接器。入口走 API（无 CDN 缓存，总是最新），受管文件走 commit-sha 不可变 raw 路径（内容固定，缓存不会出错）。定时任务运行时没有用户会话，同样能执行上面那条 curl 命令拿到最新文件。会话触发时走完全相同的命令，两者行为一致。

数据面（登录态 json、结果图上传、文案、超话链接表）仍在各自使用者的资料库里，由脚本通过 auth-proxy 网关读写，不受影响。

## 目录结构

```
WEIBO_GR/
├── bootstrap.py         # 自举器（入口，固定地址）
├── manifest.json        # 版本 + 文件 sha256 清单（改动后必须重新生成）
├── gen_manifest.py      # 维护脚本：重新生成 manifest.json
├── README.md
├── scripts/
│   └── weibo_cloud_scripts.zip   # 全部任务脚本（脱敏）
├── prompts/             # 五份任务详细提示词（通用版，{{占位}}）
├── triggers/            # 五份触发词（已内置 bootstrap 引导句）
├── docs/
│   └── 从零部署教程.md   # 从零安装完整教程（含一键安装提示词、排障）
└── config/
    └── weibo-private-config.template.json   # 私有配置模板（不含真实值）
```

## 使用者：从零安装

1. 把本仓库地址给 WorkBuddy，说："按 WEIBO_GR 仓库的 README 安装微博任务技能，我要装：<任务列表>"。
2. WorkBuddy 会先列出五项技能让你确认，再执行 bootstrap 拉取脚本与提示词。
3. 后续按提示词完成资料库目录创建、私有配置、登录态扫码等一次性部署（详见仓库 `docs/从零部署教程.md`，里面有一键安装提示词与两阶段扫码的完整说明）。
4. 以后任务触发时会自动重新 bootstrap，永远拿到最新版——**你不需要手动更新任何文件**。

## 维护者：发布更新

1. 改动 `scripts/` `prompts/` `triggers/` `config/` 下任意文件后，在仓库根目录运行：
   ```bash
   python gen_manifest.py --version <新版本号>
   ```
   例如 `python gen_manifest.py --version 2026-12-04.1`。
2. 提交并 push。所有使用者下次执行任务时会自动拉取到新版本。
3. **脱敏铁律**：任何账号名、登录态 json、私有 nodeId、本机绝对路径都不得进入本仓库。push 前需确认脱敏扫描 0 命中。

## 安全边界

- 仓库内所有内容均为通用版：账号写作 `账号1/账号2`，nodeId 为 `{{占位}}`，无登录态、无真实账号。
- 私有数据（登录态、私有配置、结果截图）只在各自使用者的本机/资料库，绝不进入本仓库。
- bootstrap 的 sha256 校验防止传输中被篡改；校验不符即停止。
