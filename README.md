# Bilispider

Bilibili 视频/音频下载工具，包含两种用法：

- **桌面版**：Electron 内嵌 B 站页面并注入下载按钮，适合日常手动使用。
- **CLI 版**：命令行工具，输出 JSON，面向 AI Agent 自动化调用；支持 B 站视频/音频/字幕/评论、网易云音乐搜索下载，以及 Pixiv 插画/动图搜索下载。

两者共用同一份下载核心 [downloader.py](downloader.py)。

## 目录结构

```
app.cjs / preload.cjs    Electron 主进程与页面注入脚本
main.py                  FastAPI 后端（端口 5001，供桌面版调用）
downloader.py            下载核心：取视频信息、WBI 签名、分片下载、ffmpeg 合并
cli/                     命令行工具（详见 cli/README.md）
ffmpeg.exe               内置 ffmpeg（可选，也可用系统 PATH 中的 ffmpeg）
package.json             Electron 依赖
```

## 环境要求

- Node.js（仅桌面版需要）
- Python 3.10+，依赖：`aiohttp`、`fastapi`、`uvicorn`、`pydantic`、`qrcode`（CLI 只需 `aiohttp`、`qrcode`、`pycryptodome`）
- ffmpeg：优先 `FFMPEG_PATH`，其次 `PATH`，最后项目根目录的 `ffmpeg.exe`

## 桌面版

```bash
npm install          # 安装 Electron
pip install aiohttp fastapi uvicorn pydantic
npm start            # 启动 Electron 并自动拉起 main.py 后端
```

使用方式：在打开的 B 站页面登录账号（Cookie 自动同步给后端），进入视频页后点击右侧箭头，选择「下载音频」或「下载视频」并选择清晰度。下载目录可在设置面板中修改，配置保存在 Electron userData 目录的 `config.json`。

后端独立运行时：`python main.py`（监听 `0.0.0.0:5001`）。

## CLI 版

```bash
pip install -e .          # 安装后提供 `bili` 命令（依赖 aiohttp、qrcode）
bili --help
# 或不安装：python -m cli --help
```

常用命令：

```bash
bili auth login                          # 扫码登录，生成 login_qr.png 并等待确认
bili search "python 教程" --limit 5      # 搜索视频，返回 bvid 列表
bili comment BV1rpWjevEip --limit 10     # 获取视频评论（热门/最新，可选拉取回复）
bili info BV1GJ411x7h7                   # 查看视频信息与可用清晰度
bili subtitle BV1GJ411x7h7 --format srt  # 获取字幕（txt/srt/json，默认中文）
bili download BV1GJ411x7h7 -o ~/Downloads
bili download BV1GJ411x7h7 --quality 1080p --audio-only
bili config set download_dir D:\Videos
bili music search "平凡之路 朴树"        # 搜索网易云音乐
bili music info 28815250                 # 查看歌曲信息与可用音质
bili music download 28815250 --quality 320
bili music auth login                    # 网易云扫码登录（VIP/高音质）
bili pixiv auth login                    # Pixiv OAuth 登录（生成链接/二维码，再 --code 完成）
bili pixiv search "初音ミク" --limit 5   # 搜索 Pixiv 作品
bili pixiv download 153932712 --quality original
bili doctor                              # 环境自检（未通过时退出码非 0）
```

所有命令默认输出 JSON（错误同样为 JSON），进度信息走 stderr，支持非交互调用；网络请求遵循系统/环境变量代理设置（`HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY`）。命令、错误码、退出码、配置项及可直接粘贴给 LLM 的工具描述见 [cli/README.md](cli/README.md)。

测试：`python -m pytest tests -q`。
