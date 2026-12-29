# bili CLI（面向 AI Agent）

安装（在仓库根目录执行，会生成 `bili` 命令）：

```bash
pip install -e .        # 依赖 aiohttp + qrcode（见 cli/requirements.txt）
bili --help
```

也可以不安装，直接在仓库根目录运行 `python -m cli ...`。

所有命令默认向 stdout 输出 JSON，进度/提示走 stderr；无交互提示，适合 agent 直接调用。
网络请求遵循 `HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY` 环境变量（`trust_env=True`），可在代理沙箱中使用。

## 命令

```bash
bili info <url|bv|av> [--page N]
bili download <url|bv|av> [--page N] [--quality best|80|1080p|4k]
                [--audio-only] [-o DIR|FILE] [--force] [--dry-run] [--quiet]
bili auth login [--json] [--timeout 180]
bili auth status
bili auth logout
bili config get [key]
bili config set <download_dir|quality|ffmpeg> <value>
bili doctor
```

`input` 支持 BV 号、av 号、完整视频 URL（自动读取 `?p=`）、`b23.tv` / `bili2233.cn` 短链。
短链使用独立的无 Cookie 会话解析，并校验每一跳跳转都位于 B 站域名内，不会把 Cookie 发给第三方。
通用参数：`--cookie-file PATH`、`--json`（兼容保留，输出始终是 JSON）。

## 登录（扫码）

```bash
python -m cli auth login
```

- 终端会打印二维码（同时保存到 `%APPDATA%/bili-cli/login_qr.txt`），手机 B 站扫码确认后自动保存 Cookie。
- Agent 场景：`python -m cli auth login --json` 以 NDJSON 输出事件，第一行 `{"event":"qr","url":...,"qr_file":...}`，随后 `scanned`、`success` 或错误 JSON。
- Cookie 存放于 `%APPDATA%/bili-cli/cookies.json`（类 Unix 系统为 `~/.config/bili-cli/`），可用 `BILI_CLI_HOME` 覆盖目录，`BILI_COOKIE_FILE` 覆盖文件，`BILI_COOKIE="SESSDATA=...; bili_jct=..."` 直接传入。

## 输出

成功：

```json
{"ok": true, "file": "C:\\...\\标题.mp4", "bvid": "BV...", "page": 1,
 "title": "...", "part": "...", "audio_only": false,
 "quality": {"code": 80, "name": "1080P"}, "size": 123, "duration": 213, "elapsed": 11.2}
```

失败：

```json
{"ok": false, "error": {"code": "AUTH_REQUIRED", "message": "尚未登录", "hint": "运行 `python -m cli auth login` 扫码登录"}}
```

### 退出码

| 码 | 含义 |
|---|---|
| 0 | 成功 |
| 1 | 一般错误 / 文件已存在 / `doctor` 自检未通过 |
| 2 | 参数错误 |
| 3 | 需要登录 / 登录失效 / 二维码超时或过期 |
| 4 | 视频不存在、清晰度不可用 |
| 5 | 网络或 B 站 API 错误（含 `RISK_CONTROL` 风控） |
| 6 | 下载/合并失败 |

B 站风控（HTTP 412、非 JSON 的 HTML 拦截页、API `code=-352/-412`）会映射为
`error.code = "RISK_CONTROL"`，`error.hint` 提示先登录或更换网络/出口 IP，退出码 5。

## 配置

`config set` 支持：`download_dir`（默认 `~/Downloads`）、`quality`（默认 `best`）、`ffmpeg`（默认按 `FFMPEG_PATH` → `PATH` → 仓库内 `ffmpeg.exe` 查找）。

## 给 LLM 的工具描述（可直接粘贴）

```
bili：Bilibili 视频信息与下载 CLI，输出 JSON（也支持 python -m cli）。
- 查看视频信息与可用清晰度：bili info "<url|BV>" [--page N]
- 下载视频（默认最高可用清晰度）：bili download "<url|BV>" --quality best -o "<dir>"
- 仅下载音频：bili download "<url|BV>" --audio-only -o "<dir>"
- 需要登录时先运行：bili auth login --json，读取 event=qr 的 url/qr_file 让用户扫码，
  等待 event=success 后重试。
读取 stdout JSON 的 ok/file/error；退出码见 cli/README.md。失败时根据 error.hint 处理；
error.code=RISK_CONTROL 表示被 B 站风控，建议先登录或更换网络/出口 IP。
```

## 测试

```bash
python -m pytest tests -q
```

## 与原有 Electron 链路的关系

Electron（`app.cjs` / `preload.cjs`）和 `main.py` 的 FastAPI 服务保持不变，继续复用重构后的 `downloader.py`（`Downloader(callback)` 接口兼容，并新增 WBI 签名、重试与原子写入）。CLI 直接复用同一份下载核心，不依赖 Electron 或 FastAPI。
