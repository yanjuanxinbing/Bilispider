import asyncio
import json

import pytest

import downloader
from cli import api, cli
from cli.errors import CliError, EXIT_NETWORK, EXIT_NOT_FOUND, EXIT_USAGE


class FakeResponse:
    def __init__(self, status=200, headers=None, json_data=None, raw=b"", json_error=False):
        self.status = status
        self.headers = headers or {}
        self._json = json_data
        self._raw = raw
        self._json_error = json_error

    async def json(self, content_type=None):
        if self._json_error or self._json is None:
            raise ValueError("not json")
        return self._json

    async def read(self):
        return self._raw

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeSession:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


class FakeAnonSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


# ---------- input parsing ----------

def test_parse_video_input_bv_and_page():
    assert api.parse_video_input("BV1GJ411x7h7") == {
        "bvid": "BV1GJ411x7h7", "aid": None, "page": None, "url": None,
    }
    parsed = api.parse_video_input("https://www.bilibili.com/video/BV1GJ411x7h7?p=3")
    assert parsed["bvid"] == "BV1GJ411x7h7"
    assert parsed["page"] == 3


def test_parse_video_input_av():
    parsed = api.parse_video_input("https://www.bilibili.com/video/av80433022")
    assert parsed["aid"] == 80433022


def test_parse_video_input_invalid():
    with pytest.raises(CliError) as exc:
        api.parse_video_input("not-a-video")
    assert exc.value.code == "INVALID_INPUT"
    assert exc.value.exit_code == EXIT_USAGE


# ---------- quality ----------

def test_resolve_quality_best_and_alias():
    available = [80, 64, 32]
    assert api.resolve_quality("best", available) == 80
    assert api.resolve_quality("720p", available) == 64
    assert api.resolve_quality("32", available) == 32
    assert api.resolve_quality("1080P", [64, 80]) == 80


def test_resolve_quality_unavailable_lists_options():
    with pytest.raises(CliError) as exc:
        api.resolve_quality("1080p", [32, 16])
    assert exc.value.code == "QUALITY_UNAVAILABLE"
    assert exc.value.exit_code == EXIT_NOT_FOUND
    assert [o["code"] for o in exc.value.details["available"]] == [32, 16]


def test_resolve_quality_invalid_alias():
    with pytest.raises(CliError) as exc:
        api.resolve_quality("banana", [80])
    assert exc.value.code == "INVALID_QUALITY"


# ---------- filename ----------

def test_sanitize_filename_windows_rules():
    assert downloader.sanitize_filename('a/b:c*?"<>|') == "a_b_c______"
    assert downloader.sanitize_filename("CON") == "_CON"
    assert downloader.sanitize_filename("name. . ") == "name"
    assert downloader.sanitize_filename("") == "video"


# ---------- wbi ----------

def test_sign_wbi_deterministic(monkeypatch):
    monkeypatch.setattr(downloader.time, "time", lambda: 1700000000)
    signed = downloader.sign_wbi({"bvid": "BV1GJ411x7h7", "cid": 123}, "imgkey", "subkey")
    assert signed["wts"] == "1700000000"
    assert len(signed["w_rid"]) == 32
    again = downloader.sign_wbi({"bvid": "BV1GJ411x7h7", "cid": 123}, "imgkey", "subkey")
    assert signed["w_rid"] == again["w_rid"]


# ---------- risk control / non-json ----------

def test_read_json_412_maps_to_risk_control():
    res = FakeResponse(status=412, headers={"Content-Type": "text/html"}, raw=b"<html>blocked</html>")
    with pytest.raises(downloader.BiliApiError) as exc:
        asyncio.run(downloader.read_json(res, "视频信息"))
    assert exc.value.code == 412
    assert exc.value.hint and "登录" in exc.value.hint
    mapped = api.map_bili_error(exc.value)
    assert mapped.code == "RISK_CONTROL"
    assert mapped.exit_code == EXIT_NETWORK
    assert "风控" in mapped.message


def test_read_json_html_response_is_explicit_error():
    res = FakeResponse(status=200, headers={"Content-Type": "text/html"},
                       raw=b"<!DOCTYPE html><html>risk</html>", json_error=True)
    with pytest.raises(downloader.BiliApiError) as exc:
        asyncio.run(downloader.read_json(res, "视频信息"))
    assert "非 JSON" in exc.value.message
    assert exc.value.hint


def test_get_json_code_minus_352_is_risk_control():
    session = FakeSession(FakeResponse(json_data={"code": -352, "message": "风控校验失败"}))
    with pytest.raises(downloader.BiliApiError) as exc:
        asyncio.run(downloader.get_json(session, "https://api.bilibili.com/x/test"))
    assert exc.value.code == -352
    assert api.map_bili_error(exc.value).code == "RISK_CONTROL"


# ---------- proxy support ----------

def test_create_session_trusts_env_proxy():
    async def check():
        session = downloader.create_session()
        try:
            assert session.trust_env is True
        finally:
            await session.close()
    asyncio.run(check())


# ---------- short link resolution & cookie isolation ----------

def test_resolve_input_rejects_non_b23_host(monkeypatch):
    called = []

    def fake_create_session(*args, **kwargs):
        called.append(args)
        return FakeAnonSession([])

    monkeypatch.setattr(api, "create_session", fake_create_session)
    # 含 BV 的链接直接提取 ID，不会发起网络请求
    parsed = asyncio.run(api.resolve_input(object(), "https://evil.example.com/BV1GJ411x7h7"))
    assert parsed["bvid"] == "BV1GJ411x7h7"
    assert called == []

    # 非 b23 短链拒绝解析
    with pytest.raises(CliError) as exc:
        asyncio.run(api.resolve_input(object(), "https://evil.example.com/short"))
    assert exc.value.code == "INVALID_INPUT"
    assert called == []


def test_resolve_short_link_uses_cookieless_session(monkeypatch):
    created = []

    def fake_create_session(cookies=None, limit=16):
        created.append(cookies)
        hop1 = FakeResponse(status=302, headers={
            "Location": "https://www.bilibili.com/video/BV1GJ411x7h7?p=2",
        })
        return FakeAnonSession([hop1])

    monkeypatch.setattr(api, "create_session", fake_create_session)
    result = asyncio.run(api.resolve_input("https://b23.tv/abc", "https://b23.tv/abc"))
    assert created == [None]
    assert result["bvid"] == "BV1GJ411x7h7"
    assert result["page"] == 2


def test_resolve_short_link_rejects_foreign_redirect(monkeypatch):
    def fake_create_session(cookies=None, limit=16):
        hop = FakeResponse(status=302, headers={"Location": "https://evil.example/steal"})
        return FakeAnonSession([hop])

    monkeypatch.setattr(api, "create_session", fake_create_session)
    with pytest.raises(CliError) as exc:
        asyncio.run(api.resolve_input(object(), "https://b23.tv/abc"))
    assert exc.value.code == "INVALID_INPUT"
    assert "非 B 站域名" in exc.value.message


# ---------- CLI side effects / exit codes ----------

def test_config_get_does_not_create_home(monkeypatch, tmp_path, capsys):
    target = tmp_path / "not_created"
    monkeypatch.setenv("BILI_CLI_HOME", str(target))
    assert cli.main(["config", "get"]) == 0
    assert not target.exists()
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True


def test_doctor_failed_check_returns_nonzero(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path / "home"))

    async def fake_fetch_nav(session):
        raise downloader.BiliApiError(412, "请求被风控拦截", "nav", hint="请登录或换网络")

    monkeypatch.setattr(cli, "fetch_nav", fake_fetch_nav)
    code = cli.main(["doctor"])
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert code != 0
    assert payload["ok"] is False
    network = next(c for c in payload["checks"] if c["name"] == "network")
    assert network["ok"] is False
    assert "风控" in network["detail"] or "412" in network["detail"]


def test_unknown_subcommand_returns_usage_json(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["nope"])
    assert exc.value.code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "USAGE_ERROR"


# ---------- subtitles ----------

from cli.auth import render_qr_file


def _sample_tracks():
    return [
        {"lan": "ai-zh", "lan_doc": "中文（AI生成）", "url": "https://i0.hdslb.com/ai.json", "is_ai": True},
        {"lan": "zh-CN", "lan_doc": "中文（中国）", "url": "https://i0.hdslb.com/zh.json", "is_ai": False},
        {"lan": "en-US", "lan_doc": "英语（美国）", "url": "https://i0.hdslb.com/en.json", "is_ai": False},
    ]


def test_select_subtitle_prefers_chinese_official():
    chosen = api.select_subtitle(_sample_tracks())
    assert chosen["lan"] == "zh-CN"
    chosen = api.select_subtitle(_sample_tracks(), "en")
    assert chosen["lan"] == "en-US"
    chosen = api.select_subtitle(_sample_tracks(), "ai-zh")
    assert chosen["lan"] == "ai-zh"


def test_select_subtitle_lang_not_found_lists_options():
    with pytest.raises(CliError) as exc:
        api.select_subtitle(_sample_tracks(), "ja")
    assert exc.value.code == "SUBTITLE_LANG_NOT_FOUND"
    assert [o["lan"] for o in exc.value.details["available"]] == ["ai-zh", "zh-CN", "en-US"]


def test_select_subtitle_empty():
    with pytest.raises(CliError) as exc:
        api.select_subtitle([])
    assert exc.value.code == "NO_SUBTITLES"
    assert exc.value.exit_code == EXIT_NOT_FOUND


def test_format_subtitles_txt_and_srt():
    segments = [
        {"from": 1.5, "to": 3.25, "content": "你好"},
        {"from": 3661.002, "to": 3662.0, "content": "第二行"},
    ]
    assert api.format_subtitles(segments, "txt") == "你好\n第二行"
    srt = api.format_subtitles(segments, "srt")
    assert "1\n00:00:01,500 --> 00:00:03,250\n你好" in srt
    assert "2\n01:01:01,002 --> 01:01:02,000\n第二行" in srt


def test_fetch_subtitle_body_normalizes():
    payload = {"body": [
        {"from": 0.5, "to": 1.5, "content": "hello"},
        {"from": 1.5, "to": 2.0},
        "bad",
    ]}

    class JsonSession:
        def get(self, url):
            return FakeResponse(json_data=payload)

    segments = asyncio.run(downloader.fetch_subtitle_body(JsonSession(), "https://x/sub.json"))
    assert segments == [{"from": 0.5, "to": 1.5, "content": "hello"}]


def test_subtitle_command_outputs_srt(monkeypatch, capsys):
    info = {
        "bvid": "BV1GJ411x7h7", "aid": 80433022, "cid": 137649199,
        "title": "测试视频", "part_title": "P1", "page": 1, "pages_count": 1,
    }

    class DummySession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(cli, "create_session", lambda cookies=None, limit=16: DummySession())

    async def fake_resolve(session, raw):
        return {"bvid": "BV1GJ411x7h7", "aid": 80433022, "page": None, "url": None}

    async def fake_info(session, target, page=None):
        return info

    async def fake_keys(session):
        return ("img", "sub")

    async def fake_tracks(session, bvid=None, aid=None, cid=None, wbi=None):
        return _sample_tracks()

    async def fake_body(session, url):
        return [{"from": 1.0, "to": 2.0, "content": "第一句"}]

    monkeypatch.setattr(cli, "resolve_input", fake_resolve)
    monkeypatch.setattr(cli, "load_video_info", fake_info)
    monkeypatch.setattr(cli, "get_wbi_keys", fake_keys)
    monkeypatch.setattr(cli, "fetch_subtitles", fake_tracks)
    monkeypatch.setattr(cli, "fetch_subtitle_body", fake_body)

    code = cli.main(["subtitle", "BV1GJ411x7h7", "--format", "srt"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["lang"] == "zh-CN"
    assert payload["format"] == "srt"
    assert "00:00:01,000 --> 00:00:02,000" in payload["content"]

    code = cli.main(["subtitle", "BV1GJ411x7h7", "--list"])
    assert code == 0
    listing = json.loads(capsys.readouterr().out)
    assert [s["lan"] for s in listing["subtitles"]] == ["ai-zh", "zh-CN", "en-US"]


def test_subtitle_command_writes_file(monkeypatch, tmp_path, capsys):
    info = {
        "bvid": "BV1GJ411x7h7", "aid": 80433022, "cid": 137649199,
        "title": "测试视频", "part_title": "P1", "page": 1, "pages_count": 1,
    }

    class DummySession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(cli, "create_session", lambda cookies=None, limit=16: DummySession())

    async def fake_resolve(session, raw):
        return {"bvid": "BV1GJ411x7h7", "aid": 80433022, "page": None, "url": None}

    async def fake_info(session, target, page=None):
        return info

    async def fake_keys(session):
        return ("img", "sub")

    async def fake_tracks(session, bvid=None, aid=None, cid=None, wbi=None):
        return _sample_tracks()

    async def fake_body(session, url):
        return [{"from": 0.0, "to": 1.0, "content": "line"}]

    monkeypatch.setattr(cli, "resolve_input", fake_resolve)
    monkeypatch.setattr(cli, "load_video_info", fake_info)
    monkeypatch.setattr(cli, "get_wbi_keys", fake_keys)
    monkeypatch.setattr(cli, "fetch_subtitles", fake_tracks)
    monkeypatch.setattr(cli, "fetch_subtitle_body", fake_body)

    out = tmp_path / "subs"
    code = cli.main(["subtitle", "BV1GJ411x7h7", "--format", "txt", "-o", str(out)])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    from pathlib import Path
    file_path = Path(payload["file"])
    assert file_path.exists()
    assert file_path.read_text(encoding="utf-8") == "line"


# ---------- QR PNG ----------

def test_render_qr_file_creates_png(tmp_path):
    ascii_path, ascii_art, png_path = render_qr_file(
        "https://example.com/qr", qr_file=tmp_path / "qr.txt", png_file=tmp_path / "qr.png",
    )
    assert ascii_path.exists()
    assert "##" in ascii_path.read_text(encoding="utf-8")
    assert ascii_art
    from pathlib import Path
    assert png_path is not None
    assert Path(png_path).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_auth_login_json_includes_qr_png(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path / "home"))

    class DummySession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(cli, "create_session", lambda cookies=None, limit=16: DummySession())

    async def fake_generate(session):
        return ("https://account.bilibili.com/qr", "key123")

    async def fake_wait(session, key, timeout=180, on_event=None, interval=2):
        if on_event:
            on_event("scanned", {})
        return {"SESSDATA": "x", "bili_jct": "y"}

    async def fake_nav(session):
        return {"isLogin": True, "mid": 1, "uname": "tester", "vipStatus": 0}

    monkeypatch.setattr(cli, "qr_generate", fake_generate)
    monkeypatch.setattr(cli, "wait_login", fake_wait)
    monkeypatch.setattr(cli, "fetch_nav", fake_nav)

    code = cli.main(["auth", "login", "--json", "--quiet"])
    assert code == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    qr_event = lines[0]
    assert qr_event["event"] == "qr"
    assert qr_event["qr_png"]
    from pathlib import Path
    assert Path(qr_event["qr_png"]).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert any(line.get("event") == "success" for line in lines)
