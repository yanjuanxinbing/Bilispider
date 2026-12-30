# bili CLI（面向 AI Agent）

安装（在仓库根目录执行，会生成 `bili` 命令）：

```bash
pip install -e .        # 依赖 aiohttp + qrcode + pycryptodome（见 cli/requirements.txt）
bili --help
```

也可以不安装，直接在仓库根目录运行 `python -m cli ...`。

所有命令默认向 stdout 输出 JSON，进度/提示走 stderr；无交互提示，适合 agent 直接调用。
网络请求遵循 `HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY` 环境变量（`trust_env=True`），可在代理沙箱中使用。

## 命令

```bash
bili search <关键词> [--page N] [--limit 20] [--order totalrank|click|pubdate|dm|stow]
                       [--duration 0|1|2|3|4]
bili comment <url|bv|av> [--page 1] [--limit 20] [--sort hot|time]
                         [--replies N] [--no-replies] [--with-location]
bili info <url|bv|av> [--page N]
bili subtitle <url|bv|av> [--page N] [--lang zh-CN|ai-zh|en-US] [--format txt|srt|json]
                           [-o FILE] [--list] [--force] [--max-chars N]
bili download <url|bv|av> [--page N] [--quality best|80|1080p|4k]
                [--audio-only] [-o DIR|FILE] [--force] [--dry-run] [--quiet]
bili music search <关键词> [--page N] [--limit 20] [--source netease]
bili music info <id|url> [--source netease]
bili music download <id|url> [--quality best|128|192|320|flac]
                         [-o DIR|FILE] [--force] [--dry-run] [--quiet]
bili music auth login [--json] [--timeout 180] [--qr-png PATH]
bili music auth status
bili music auth logout
bili pixiv search <关键词> [--page 1] [--limit 20] [--type illust|manga|ugoira|all]
                           [--sort date_desc|date_asc|popular_desc]
                           [--r18 hide|show|only] [--min-width N] [--min-height N]
bili pixiv info <id|url>
bili pixiv download <id|url> [--pages all|1,3-5] [--quality original|regular|small|thumb]
                             [--ugoira-format gif|webp|mp4|zip]
                             [-o DIR|FILE] [--force] [--dry-run] [--quiet]
bili pixiv auth login [--code <URL|code>] [--qr-png PATH] [--quiet]
bili pixiv auth status
bili pixiv auth logout
bili auth login [--json] [--timeout 180] [--qr-png PATH]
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
bili auth login
```

- 终端会打印 ASCII 二维码，同时保存 `%APPDATA%/bili-cli/login_qr.txt` 和可直接发送/展示的
  图片 `%APPDATA%/bili-cli/login_qr.png`（可用 `--qr-png PATH` 指定路径）。
- 手机 B 站扫码确认后自动保存 Cookie。
- Agent 场景：`bili auth login --json` 以 NDJSON 输出事件，第一行包含
  `{"event":"qr","url":...,"qr_file":...,"qr_png":...}`，随后 `scanned`、`success` 或错误 JSON；
  可把 `qr_png` 路径直接交给用户扫码。
- Cookie 存放于 `%APPDATA%/bili-cli/cookies.json`（类 Unix 系统为 `~/.config/bili-cli/`），可用 `BILI_CLI_HOME` 覆盖目录，`BILI_COOKIE_FILE` 覆盖文件，`BILI_COOKIE="SESSDATA=...; bili_jct=..."` 直接传入。

## 搜索

```bash
bili search "python 教程"                          # 综合排序，默认每页 20 条
bili search "罗翔" --order click --duration 2      # 按播放排序，10-30 分钟
bili search "纪录片" --page 2 --limit 10           # 翻页
```

参数：`--page`（从 1 开始）、`--limit`（1-50）、`--order`（`totalrank` 综合 / `click` 播放 / `pubdate` 最新 / `dm` 弹幕 / `stow` 收藏）、`--duration`（`0` 全部 / `1` <10分钟 / `2` 10-30分钟 / `3` 30-60分钟 / `4` >60分钟）。

返回 `total`、`pages`、`has_more`、`total_capped`、`results_count` 与 `results`，每条包含：
`bvid`、`aid`、`title`（已去除高亮标签）、`author`、`mid`、`duration`（秒）、`duration_text`、`play`、`danmaku`、`favorites`、`like`、`pubdate`（Unix 时间戳）、`published_at`（UTC ISO）、`description`（≤200 字）、`url`。
可用 `results[].bvid` 直接传给 `info` / `comment` / `subtitle` / `download`。

- `total_capped: true` 表示 `total` 达到 B 站搜索上限 1000，实际结果可能更多，不能据此认为只有 1000 条。
- 当返回结果的标题/简介/作者与关键词完全无重合时，会附带 `relevance: "low"` 和 `hint`，说明疑似无相关结果（B 站会返回推荐/无关视频），应换关键词重试。
- 未登录时搜索可能受风控限制。

## 评论

```bash
bili comment BV1rpWjevEip                    # 热门评论，默认每页 20 条，带楼中楼预览
bili comment BV1rpWjevEip --sort time --page 2 --limit 10
bili comment BV1rpWjevEip --replies 5        # 每条评论额外拉取前 5 条回复
bili comment BV1rpWjevEip --no-replies       # 不输出楼中楼回复
```

参数：`--page`（评论页码，从 1 开始）、`--limit`（1-20，默认 20）、`--sort`（`hot` 热门 / `time` 最新）、`--replies N`（1-50，额外拉取楼中楼回复）、`--no-replies`、`--with-location`（默认不输出 IP 属地）。输入支持 BV 号、av 号、视频 URL、b23.tv 短链；评论按视频维度获取（忽略分 P）。

返回 `bvid`、`aid`、`title`、`sort`、`page`、`page_size`、`total`、`pages`、`has_more`、`results_count`、`comments`，有置顶评论时额外返回 `pinned`。每条评论包含：
`rpid`、`root`、`parent`、`author`（`mid`/`name`/`level`）、`message`、`like`、`reply_count`、`ctime`、`published_at`（UTC ISO）、`replies`（楼中楼预览或 `--replies N` 拉取的回复）；加 `--with-location` 时额外包含 `location`（IP 属地），有配图时包含 `pictures`。
评论区关闭时返回 `COMMENTS_DISABLED`（退出码 4）；风控与登录错误映射同其他 B 站命令。

## 字幕

```bash
bili subtitle BV1GJ411x7h7 --list                    # 查看可用字幕轨道
bili subtitle BV1GJ411x7h7                           # 默认中文、txt，文本内联在 JSON 的 text 字段
bili subtitle BV1GJ411x7h7 --lang ai-zh --format srt # 指定语言与格式（txt|srt|json）
bili subtitle BV1GJ411x7h7 --max-chars 2000          # 内联输出最多返回 2000 字（按完整段落截断）
bili subtitle BV1GJ411x7h7 -o subs/                  # 写入文件，结果返回 file 路径
```

默认语言优先级 `zh-CN → zh-Hans → zh-Hant → ai-zh → 其他中文 → en-US → 任意`；AI 字幕通常需要登录后才可见。
未指定 `-o` 时按格式内联返回：txt → `text`，srt → `content`，json → `segments`。
内联输出默认截断到 8000 字（`--max-chars 0` 不限制）；发生截断时返回 `truncated: true`、`returned_chars`、`returned_segments_count` 和提示。`-o` 写文件始终保存完整内容，stdout 只返回元数据（含 `truncated: false`）。
无可用字幕时，已登录用户会得到「该视频确实没有字幕」的提示，未登录时才提示先登录。

## 音乐（网易云）

```bash
bili music search "平凡之路 朴树" --limit 5     # 搜索歌曲，返回 id 列表
bili music info 28815250                        # 歌曲信息与可用音质
bili music download 28815250 --quality 320      # 下载最高可用/指定音质
bili music download "https://music.163.com/song?id=28815250" -o ~/Music
bili music auth login                           # 网易云 App 扫码登录（VIP/高音质）
bili music auth status
bili music auth logout
```

- 输入：歌曲 id、`netease:<id>`，或 `music.163.com` / `y.music.163.com` 歌曲链接；只在本地解析 id，不请求任意 URL。
- 音质：`best`（默认，最高可用）、`128`（标准）、`192`（较高）、`320`（极高）、`flac`（无损）；别名 `standard/higher/exhigh/lossless`。
- 下载文件名 `{歌手} - {歌名}.{ext}`，默认保存到 `download_dir`；`--dry-run` 只解析不下载；已存在需 `--force`。
- 未登录时仅部分免费歌曲可播放；需要登录或 VIP 时返回 `VIP_REQUIRED`（退出码 3），提示运行 `bili music auth login`。
- 扫码登录使用 eapi 协议，终端打印 ASCII 二维码并保存 `%APPDATA%/bili-cli/music/netease_login_qr.png`（可用 `--qr-png` 指定）；
  `--json` 以 NDJSON 输出 `qr` / `scanned` / `success` 事件。Cookie 单独保存在 `%APPDATA%/bili-cli/music/netease_cookies.json`，
  与 B 站 Cookie 隔离；可用 `NETEASE_COOKIE_FILE` 指定路径，`NETEASE_COOKIE="MUSIC_U=...; __csrf=..."` 直接传入。
  若扫码仍返回 `8821`（行为验证），可换网络重试，或在浏览器登录 music.163.com 后通过 `NETEASE_COOKIE` 导入 Cookie。
- 返回：搜索/详情/下载均为 JSON；搜索 `results[]` 含 `id`、`title`、`artists`、`artist_names`、`album`、`cover`、`duration`、`duration_text`、`fee`、`vip`、`url`；下载结果含 `file`、`size`、`quality`（`code`/`bitrate`/`level`/`name`/`ext`）、`elapsed`。
- 风控/限流（HTTP 403/412/429、非 JSON 响应、API `-447/-460/-462`，以及扫码登录 `8821` 行为验证）映射为 `RISK_CONTROL`（退出码 5）。

## Pixiv

```bash
bili pixiv auth login                          # 生成 OAuth PKCE 登录链接/二维码
bili pixiv auth login --code 'pixiv://account/login?code=...'   # 回填跳转 URL 或 code
bili pixiv auth status
bili pixiv auth logout
bili pixiv search "初音ミク" --limit 5          # 默认最近发布；过滤均是可选项
bili pixiv search "猫" --type manga --sort popular_desc --r18 show --min-width 2000
bili pixiv info 153932712
bili pixiv download 153932712 --quality original --pages 1,3-5
bili pixiv download 153933006 --ugoira-format gif
```

- 搜索过滤：`--type illust（默认）|manga|ugoira|all`、`--sort date_desc（默认）|date_asc|popular_desc`、`--r18 hide（默认）|show|only`、`--min-width`/`--min-height`；`--page` 从 1 开始，`--limit` 1-30。过滤在接口返回的当页结果上执行。App API 不提供精确总数，返回 `has_more` 和 `next_offset`，不伪造 `total`。
- 输入：作品 ID、`pixiv:<id>`、`https://www.pixiv.net/artworks/<id>`（含 `/en/`、旧版 `member_illust.php?illust_id=`）；只解析 pixiv.net 域名。
- 下载默认存到 `<download_dir>/pixiv/`，文件名为 `{画师} - {标题} [{id}]_p{n}.{ext}`（n 从 1 开始）；`--quality original（默认）|regular|small|thumb`。
- 动图（ugoira）：`--ugoira-format gif（默认）|webp|mp4|zip`；gif/webp/mp4 需要 ffmpeg（解帧后按帧延迟转换），`zip` 保存原始压缩包。动图忽略 `--quality`。
- 多页作品 `-o` 必须是目录；单页/动图 `-o` 可为文件路径（扩展名按实际格式修正）；已存在文件需 `--force`；`--dry-run` 返回计划文件列表。
- 权限与登录：App API 的搜索/详情/下载都需要登录。`auth login` 第一步生成登录 URL 与 `%APPDATA%/bili-cli/pixiv/pixiv_login_qr.png`，并保存 10 分钟有效的 pending 状态；浏览器登录后把跳转的 `pixiv://account/login?code=...` 或 code 传给 `--code`（code 约 30 秒内有效，建议在终端直接执行 `--code` 命令）。token 存于 `%APPDATA%/bili-cli/pixiv/tokens.json`（0600），可用 `PIXIV_TOKEN_FILE` 覆盖；过期自动用 refresh_token 刷新。token 只发给 API 域名，图片 CDN 使用独立无认证会话并带 `Referer: https://www.pixiv.net/`。
- 所有请求遵循 `HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY`。图片可通过 `--dry-run` 预览路径；下载文件权限统一设为 0644。
- 错误码：`AUTH_REQUIRED`（3）、`PIXIV_NOT_FOUND`（4）、`ACCESS_DENIED`（4）、`PAGE_OUT_OF_RANGE`（4）、`QUALITY_UNAVAILABLE`（4）、`PREMIUM_REQUIRED`（4，如 popular_desc 排序需要会员）、`RATE_LIMITED`（5）、`RISK_CONTROL`（5）、`UGOIRA_CONVERT_FAILED`（6）、`FFMPEG_NOT_FOUND`（1）。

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
| 4 | 视频/歌曲/作品不存在、清晰度或音质不可用 |
| 5 | 网络或 API 错误（含 `RISK_CONTROL` 风控/限流） |
| 6 | 下载/合并/动图转换失败 |

B 站或网易云风控（HTTP 412/403/429、非 JSON 的 HTML 拦截页、API 风控码）会映射为
`error.code = "RISK_CONTROL"`，`error.hint` 提示先登录或更换网络/出口 IP，退出码 5。

音乐相关错误码：`MUSIC_NOT_FOUND`（4）、`NO_STREAM_URL`（4）、`QUALITY_UNAVAILABLE`（4）、
`VIP_REQUIRED`（3）、`MUSIC_API_ERROR`（5）。

## 配置

`config set` 支持：`download_dir`（默认 `~/Downloads`）、`quality`（默认 `best`）、`ffmpeg`（默认按 `FFMPEG_PATH` → `PATH` → 仓库内 `ffmpeg.exe` 查找）、
`music_source`（默认 `netease`）、`music_quality`（默认 `best`）、`pixiv_quality`（默认 `original`，可选 `regular`/`small`/`thumb`）、`pixiv_ugoira_format`（默认 `gif`，可选 `webp`/`mp4`/`zip`）。

## 给 LLM 的工具描述（可直接粘贴）

```
bili：Bilibili 视频搜索、信息、字幕与下载 CLI，输出 JSON（也支持 python -m cli）。
- 搜索视频：bili search "<关键词>" [--page N] [--limit 20] [--order totalrank|click|pubdate|dm|stow]
  [--duration 0|1|2|3|4]；结果在 results[]，用其中的 bvid 调用 info/subtitle/download。
- 查看视频信息与可用清晰度：bili info "<url|BV>" [--page N]
- 获取视频评论：bili comment "<url|BV|av>" [--page N] [--limit 20] [--sort hot|time]
  [--replies N] [--no-replies] [--with-location]；评论在 comments[]，含 author/message/like/reply_count/replies，置顶在 pinned。
- 搜索返回 total_capped=true 表示总数达到 B 站上限 1000；relevance=low 表示结果与关键词无重合，疑似无结果。
- 获取字幕文本：bili subtitle "<url|BV>" [--lang zh-CN|ai-zh|en-US] [--format txt|srt|json] [-o FILE]
  [--max-chars N]；内联输出默认截断到 8000 字（truncated/returned_chars 标识），-o 保存完整；先 --list 查看可用语言。
  返回 JSON 的 text/content/segments 或 file 路径；无字幕时按登录态给出提示。
- 下载视频（默认最高可用清晰度）：bili download "<url|BV>" --quality best -o "<dir>"
- 仅下载音频：bili download "<url|BV>" --audio-only -o "<dir>"
- 网易云音乐搜索：bili music search "<关键词>" [--limit 20]，用 results[].id 调用 info/download
- 网易云歌曲信息：bili music info "<id|url>"
- 下载网易云歌曲：bili music download "<id|url>" [--quality best|128|192|320|flac] -o "<dir>"
  需要网易云登录时：bili music auth login --json，读取 event=qr 的 url/qr_png 让用户用网易云 App 扫码，
  等待 event=success 后重试；VIP 歌曲返回 error.code=VIP_REQUIRED（退出码 3）。
- 需要登录时先运行：bili auth login --json，读取 event=qr 的 url/qr_png/qr_file 让用户扫码，
  等待 event=success 后重试。
- Pixiv 搜索：bili pixiv search "<关键词>" [--limit 20] [--type illust|manga|ugoira|all]
  [--sort date_desc|date_asc|popular_desc] [--r18 hide|show|only] [--min-width N] [--min-height N]；
  结果在 results[]，用 id 调用 info/download。
- Pixiv 详情/下载：bili pixiv info "<id|url>"；bili pixiv download "<id|url>"
  [--pages all|1,3-5] [--quality original|regular|small|thumb] [--ugoira-format gif|webp|mp4|zip] -o DIR
- Pixiv 需要登录：bili pixiv auth login 生成 url/qr_png（用户浏览器打开或扫码），
  登录后把跳转的 pixiv://account/login?code=... 传给 bili pixiv auth login --code '<...>'（code 约 30 秒有效）。
读取 stdout JSON 的 ok/file/error；退出码见 cli/README.md。失败时根据 error.hint 处理；
error.code=RISK_CONTROL 表示被 B 站风控，建议先登录或更换网络/出口 IP。
```

## 测试

```bash
python -m pytest tests -q
```

## 与原有 Electron 链路的关系

Electron（`app.cjs` / `preload.cjs`）和 `main.py` 的 FastAPI 服务保持不变，继续复用重构后的 `downloader.py`（`Downloader(callback)` 接口兼容，并新增 WBI 签名、重试与原子写入）。CLI 直接复用同一份下载核心，不依赖 Electron 或 FastAPI。
