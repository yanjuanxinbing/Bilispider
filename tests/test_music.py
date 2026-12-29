import asyncio
import json

import pytest

from cli import cli
from cli.errors import CliError, EXIT_AUTH, EXIT_NETWORK, EXIT_NOT_FOUND, EXIT_USAGE
from cli.music import base
from cli.music import commands as music_commands
from cli.music.netease import NetEaseProvider, parse_song_input, _normalize_song


class FakeRes:
    def __init__(self, payload=None, status=200, raw=None, cookies=None, headers=None):
        self.status = status
        self._payload = payload
        self._raw = raw
        self.cookies = cookies or {}
        self.headers = headers or {}

    async def read(self):
        if self._raw is not None:
            return self._raw
        return json.dumps(self._payload, ensure_ascii=False).encode("utf-8")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeSession:
    def __init__(self, responses, cookies=None):
        self.responses = list(responses)
        self.calls = []
        self.cookie_jar = FakeJar(cookies or {}) if cookies is not None else None

    def request(self, method, url, params=None, data=None):
        self.calls.append({"method": method, "url": url, "params": params, "data": data})
        return self.responses.pop(0)

    def post(self, url, data=None, headers=None):
        self.calls.append({"method": "POST", "url": url, "data": data, "headers": headers})
        return self.responses.pop(0)


class FakeMorsel:
    def __init__(self, value):
        self.value = value


class FakeJar:
    def __init__(self, cookies):
        self.cookies = cookies

    def filter_cookies(self, url):
        return {k: FakeMorsel(v) for k, v in self.cookies.items()}


class DummySession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


# ---------- input parsing ----------

def test_parse_song_input_variants():
    assert parse_song_input("3442771759") == 3442771759
    assert parse_song_input("netease:123") == 123
    assert parse_song_input("https://music.163.com/song?id=28815250&userid=1") == 28815250
    assert parse_song_input("https://music.163.com/#/song?id=28815250") == 28815250
    assert parse_song_input("https://y.music.163.com/m/song?id=28815250") == 28815250
    assert parse_song_input("https://music.163.com/song/28815250") == 28815250


def test_parse_song_input_rejects_foreign_host_and_garbage():
    with pytest.raises(CliError) as exc:
        parse_song_input("https://evil.example/song?id=1")
    assert exc.value.code == "INVALID_INPUT"
    assert exc.value.exit_code == EXIT_USAGE
    with pytest.raises(CliError) as exc:
        parse_song_input("not-a-song")
    assert exc.value.code == "INVALID_INPUT"


# ---------- quality ----------

def test_parse_quality_aliases():
    assert base.parse_quality("best")["key"] == "best"
    assert base.parse_quality("320")["level"] == "exhigh"
    assert base.parse_quality("flac")["level"] == "lossless"
    assert base.parse_quality("standard")["code"] == 128000
    with pytest.raises(CliError) as exc:
        base.parse_quality("999")
    assert exc.value.code == "INVALID_QUALITY"
    assert exc.value.exit_code == EXIT_USAGE


# ---------- normalization / search ----------

def test_normalize_song_v3_and_legacy():
    v3 = {
        "id": 1, "name": "歌", "dt": 64000, "fee": 1,
        "ar": [{"id": 10, "name": "甲"}, {"id": 11, "name": "乙"}],
        "al": {"id": 20, "name": "专辑", "picUrl": "https://img/cover.jpg"},
    }
    item = _normalize_song(v3)
    assert item["title"] == "歌"
    assert item["artists"] == ["甲", "乙"]
    assert item["artist_names"] == "甲 / 乙"
    assert item["album"] == "专辑"
    assert item["cover"] == "https://img/cover.jpg"
    assert item["duration"] == 64
    assert item["duration_text"] == "1:04"
    assert item["fee"] == 1 and item["vip"] is True
    assert item["url"] == "https://music.163.com/song?id=1"

    legacy = {
        "id": 2, "name": "老歌", "duration": 225000, "fee": 0,
        "artists": [{"name": "丙"}], "album": {"name": "旧专辑", "picUrl": "http://img/x.jpg"},
    }
    item = _normalize_song(legacy)
    assert item["artists"] == ["丙"]
    assert item["duration_text"] == "3:45"
    assert item["vip"] is False


def test_search_normalizes_results_and_params():
    payload = {"code": 200, "result": {"songCount": 7, "songs": [
        {"id": 1, "name": "a", "dt": 1000, "fee": 0, "ar": [{"name": "x"}], "al": {"name": "al"}},
        {"id": 2, "name": "b", "dt": 2000, "fee": 8},
        "bad",
        {"name": "no id"},
    ]}}
    session = FakeSession([FakeRes(payload=payload)])
    provider = NetEaseProvider()
    data = asyncio.run(provider.search(session, "关键词", page=2, limit=3))
    assert data["total"] == 7
    assert data["pages"] == 3
    assert data["page"] == 2 and data["page_size"] == 3
    assert [r["id"] for r in data["results"]] == [1, 2]
    call = session.calls[0]
    assert call["method"] == "POST"
    assert call["data"]["s"] == "关键词"
    assert call["data"]["offset"] == 3
    assert call["data"]["limit"] == 3
    assert call["data"]["type"] == 1


# ---------- error mapping ----------

def test_read_json_maps_http_and_html_to_risk_control():
    session = FakeSession([FakeRes(status=403, raw=b"forbidden")])
    provider = NetEaseProvider()
    with pytest.raises(CliError) as exc:
        asyncio.run(provider.search(session, "x"))
    assert exc.value.code == "RISK_CONTROL"
    assert exc.value.exit_code == EXIT_NETWORK

    session = FakeSession([FakeRes(status=200, raw=b"<html>risk</html>")])
    with pytest.raises(CliError) as exc:
        asyncio.run(provider.search(session, "x"))
    assert exc.value.code == "RISK_CONTROL"


def test_api_code_mapping():
    for code, expected in ((-460, "RISK_CONTROL"), (-447, "RISK_CONTROL"), (301, "AUTH_REQUIRED")):
        session = FakeSession([FakeRes(payload={"code": code, "message": "msg"})])
        with pytest.raises(CliError) as exc:
            asyncio.run(NetEaseProvider().search(session, "x"))
        assert exc.value.code == expected


# ---------- info ----------

def test_song_info_qualities_from_privilege():
    detail = {"code": 200, "songs": [{
        "id": 1, "name": "t", "dt": 301000, "fee": 1,
        "ar": [{"name": "a"}], "al": {"name": "al"},
        "h": {"br": 320000}, "m": {"br": 192000}, "l": {"br": 128000},
    }]}
    priv = {"data": [{"id": 1, "fee": 1, "maxbr": 999000}]}
    session = FakeSession([FakeRes(payload=detail), FakeRes(payload=priv)])
    info = asyncio.run(NetEaseProvider().song_info(session, 1))
    assert info["title"] == "t"
    assert [q["level"] for q in info["qualities"]] == ["standard", "higher", "exhigh", "lossless"]
    assert info["max_quality"]["level"] == "lossless"
    assert info["vip"] is True
    assert session.calls[0]["data"]["c"] == '[{"id":1}]'


def test_song_info_not_found():
    session = FakeSession([FakeRes(payload={"code": 200, "songs": []})])
    with pytest.raises(CliError) as exc:
        asyncio.run(NetEaseProvider().song_info(session, 999))
    assert exc.value.code == "MUSIC_NOT_FOUND"
    assert exc.value.exit_code == EXIT_NOT_FOUND


# ---------- download resolution ----------

def _play_payload(url="http://cdn/x.mp3", level="exhigh", br=320000, typ="mp3", trial=None, code=200, size=100):
    return {"code": 200, "data": [{
        "id": 1, "url": url, "level": level, "br": br, "type": typ,
        "size": size, "code": code, "freeTrialInfo": trial,
    }]}


def test_resolve_download_best_accepts_downgrade():
    session = FakeSession([FakeRes(payload=_play_payload())])
    result = asyncio.run(NetEaseProvider().resolve_download(
        session, 1, base.parse_quality("best"), logged_in=False,
    ))
    assert result["url"] == "http://cdn/x.mp3"
    assert result["quality"]["level"] == "exhigh"
    assert result["quality"]["bitrate"] == 320
    assert result["ext"] == "mp3"
    assert session.calls[0]["params"]["level"] == "lossless"
    assert session.calls[0]["params"]["encodeType"] == "flac"


def test_resolve_download_explicit_quality_mismatch():
    session = FakeSession([FakeRes(payload=_play_payload())])
    with pytest.raises(CliError) as exc:
        asyncio.run(NetEaseProvider().resolve_download(
            session, 1, base.parse_quality("flac"), logged_in=True,
        ))
    assert exc.value.code == "QUALITY_UNAVAILABLE"
    assert exc.value.exit_code == EXIT_NOT_FOUND
    assert exc.value.details["available"]["level"] == "exhigh"
    assert "320" in exc.value.hint


def test_resolve_download_explicit_quality_ok():
    session = FakeSession([FakeRes(payload=_play_payload(level="standard", br=128000))])
    result = asyncio.run(NetEaseProvider().resolve_download(
        session, 1, base.parse_quality("128"), logged_in=False,
    ))
    assert result["quality"]["level"] == "standard"
    assert result["quality"]["name"] == "标准 128k"


def test_resolve_download_trial_is_vip_required():
    session = FakeSession([FakeRes(payload=_play_payload(trial={"start": 0, "end": 30}))])
    with pytest.raises(CliError) as exc:
        asyncio.run(NetEaseProvider().resolve_download(
            session, 1, base.parse_quality("best"), logged_in=True,
        ))
    assert exc.value.code == "VIP_REQUIRED"
    assert exc.value.exit_code == EXIT_AUTH


def test_resolve_download_no_url_anonymous_is_vip_required():
    session = FakeSession([
        FakeRes(payload=_play_payload(url=None, level=None, br=0, code=404)),
        FakeRes(payload={"data": [{"id": 1, "fee": 0}]}),
    ])
    with pytest.raises(CliError) as exc:
        asyncio.run(NetEaseProvider().resolve_download(
            session, 1, base.parse_quality("best"), logged_in=False,
        ))
    assert exc.value.code == "VIP_REQUIRED"
    assert exc.value.exit_code == EXIT_AUTH


def test_resolve_download_no_url_logged_in_free_is_no_stream():
    session = FakeSession([
        FakeRes(payload=_play_payload(url=None, level=None, br=0, code=404)),
        FakeRes(payload={"data": [{"id": 1, "fee": 0}]}),
    ])
    with pytest.raises(CliError) as exc:
        asyncio.run(NetEaseProvider().resolve_download(
            session, 1, base.parse_quality("best"), logged_in=True,
        ))
    assert exc.value.code == "NO_STREAM_URL"
    assert exc.value.exit_code == EXIT_NOT_FOUND


# ---------- QR login ----------

def test_qr_generate():
    session = FakeSession([FakeRes(payload={"code": 200, "unikey": "abc"},
                                   cookies={"NMTID": "nmt"})])
    provider = NetEaseProvider()
    qr = asyncio.run(provider.qr_generate(session))
    assert qr == {"url": "https://music.163.com/login?codekey=abc", "key": "abc"}
    call = session.calls[0]
    assert call["url"].endswith("/eapi/login/qrcode/unikey")
    assert call["data"]["params"]
    assert "NeteaseMusic" in call["headers"]["User-Agent"]
    assert provider._qr_state["nmtid"] == "nmt"


def test_qr_poll_states_and_cookies():
    provider = NetEaseProvider()
    session = FakeSession([FakeRes(payload={"code": 801})])
    assert asyncio.run(provider.qr_poll(session, "k"))[0] == "waiting"
    session = FakeSession([FakeRes(payload={"code": 802})])
    assert asyncio.run(provider.qr_poll(session, "k"))[0] == "scanned"
    session = FakeSession([FakeRes(payload={"code": 800})])
    assert asyncio.run(provider.qr_poll(session, "k"))[0] == "expired"

    session = FakeSession([FakeRes(payload={"code": 803}, cookies={"MUSIC_U": "token", "__csrf": "c"})])
    state, cookies, _ = asyncio.run(provider.qr_poll(session, "k"))
    assert state == "ok"
    assert cookies["MUSIC_U"] == "token" and cookies["__csrf"] == "c"


def test_qr_poll_missing_music_u():
    session = FakeSession([FakeRes(payload={"code": 803})])
    with pytest.raises(CliError) as exc:
        asyncio.run(NetEaseProvider().qr_poll(session, "k"))
    assert exc.value.code == "AUTH_ERROR"


def test_qr_poll_8821_maps_to_risk_control():
    session = FakeSession([FakeRes(payload={"code": 8821, "message": "请切换其他登录方式"})])
    with pytest.raises(CliError) as exc:
        asyncio.run(NetEaseProvider().qr_poll(session, "k"))
    assert exc.value.code == "RISK_CONTROL"
    assert exc.value.exit_code == EXIT_NETWORK
    assert "NETEASE_COOKIE" in exc.value.hint


def test_eapi_encrypt_produces_hex():
    from cli.music.netease import _eapi_encrypt
    out = _eapi_encrypt("/api/login/qrcode/unikey", {"type": 3})
    assert out and all(ch in "0123456789ABCDEF" for ch in out)
    assert len(out) % 32 == 0


# ---------- cookie store isolation ----------

def test_cookie_store_separate_from_bilibili(monkeypatch, tmp_path):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path))
    monkeypatch.delenv("NETEASE_COOKIE", raising=False)
    monkeypatch.delenv("NETEASE_COOKIE_FILE", raising=False)
    path = base.save_source_cookies("netease", {"MUSIC_U": "x"}, {"nickname": "n"})
    assert "music" in path
    assert base.load_source_cookies("netease") == {"MUSIC_U": "x"}
    from cli.config import cookies_path
    assert path != str(cookies_path())
    removed_path, removed = base.clear_source_cookies("netease")
    assert removed is True and removed_path == path
    assert base.load_source_cookies("netease") == {}


def test_cookie_env_override(monkeypatch):
    monkeypatch.setenv("NETEASE_COOKIE", "MUSIC_U=abc; __csrf=def")
    assert base.load_source_cookies("netease") == {"MUSIC_U": "abc", "__csrf": "def"}


# ---------- CLI ----------

class FakeProvider:
    name = "netease"
    display_name = "网易云音乐"

    def __init__(self, **result):
        self.result = result
        self.calls = []

    def make_session(self, cookies=None):
        self.calls.append(("session", cookies))
        return DummySession()

    def make_download_session(self):
        return DummySession()

    def parse_input(self, raw):
        return 3442771759

    async def search(self, session, keyword, page=1, limit=20):
        return {
            "total": 10, "pages": 1, "page": page, "page_size": limit,
            "results": [{"id": 1, "title": keyword, "artist_names": "a"}],
        }

    async def song_info(self, session, song_id):
        return {
            "source": "netease", "id": song_id, "title": "歌", "artists": ["甲"],
            "artist_names": "甲", "album": "专辑", "duration": 64, "duration_text": "1:04",
            "fee": 0, "vip": False, "url": f"https://music.163.com/song?id={song_id}",
        }

    async def resolve_download(self, session, song_id, quality, logged_in=False):
        return {
            "url": "http://cdn/x.mp3", "ext": "mp3", "size": 5,
            "quality": {"code": 320000, "bitrate": 320, "level": "exhigh", "name": "极高 320k", "ext": "mp3"},
        }

    async def qr_generate(self, session):
        return {"url": "https://music.163.com/login?codekey=k", "key": "k"}

    async def qr_poll(self, session, key):
        return self.result.get("poll", ("ok", {"MUSIC_U": "token"}, {}))

    async def fetch_account(self, session):
        return self.result.get("user", {"user_id": 1, "nickname": "tester", "vip_type": 11})


def _patch_provider(monkeypatch, provider):
    monkeypatch.setattr(music_commands, "get_provider", lambda name: provider)


def test_music_search_cli(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path / "home"))
    provider = FakeProvider()
    _patch_provider(monkeypatch, provider)
    code = cli.main(["music", "search", "晴天", "--limit", "2"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["source"] == "netease"
    assert payload["results_count"] == 1
    assert payload["results"][0]["title"] == "晴天"


def test_music_search_cli_validation(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path / "home"))
    _patch_provider(monkeypatch, FakeProvider())
    assert cli.main(["music", "search", "  "]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "INVALID_INPUT"
    assert cli.main(["music", "search", "x", "--limit", "0"]) == 2
    capsys.readouterr()


def test_music_info_and_unknown_source(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path / "home"))
    _patch_provider(monkeypatch, FakeProvider())
    code = cli.main(["music", "info", "3442771759"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["id"] == 3442771759


def test_music_unknown_source(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path / "home"))
    assert cli.main(["music", "info", "1", "--source", "nope"]) == 2
    err = json.loads(capsys.readouterr().out)
    assert err["error"]["code"] == "INVALID_INPUT"


def test_music_download_dry_run_and_actual(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path / "home"))
    provider = FakeProvider()
    _patch_provider(monkeypatch, provider)

    code = cli.main(["music", "download", "3442771759", "--dry-run", "-o", str(tmp_path)])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["file"].endswith("甲 - 歌.mp3")
    assert payload["quality"]["bitrate"] == 320

    async def fake_download(session, url, path, callback=None):
        with open(path, "wb") as f:
            f.write(b"12345")
        if callback:
            callback(100)
        return path

    monkeypatch.setattr(music_commands, "download_file", fake_download)
    code = cli.main(["music", "download", "3442771759", "-o", str(tmp_path), "--quiet"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["size"] == 5
    from pathlib import Path
    assert Path(payload["file"]).read_bytes() == b"12345"

    # 已存在且未 --force
    code = cli.main(["music", "download", "3442771759", "-o", str(tmp_path), "--quiet"])
    assert code == 1
    err = json.loads(capsys.readouterr().out)
    assert err["error"]["code"] == "FILE_EXISTS"
    code = cli.main(["music", "download", "3442771759", "-o", str(tmp_path), "--force", "--quiet"])
    assert code == 0
    capsys.readouterr()


def test_resolve_target_corrects_extension(tmp_path):
    from types import SimpleNamespace
    cfg = {"download_dir": str(tmp_path)}

    target = music_commands._resolve_target(
        SimpleNamespace(out=str(tmp_path / "foo.mp3")), cfg, "a - b.flac", ".flac",
    )
    assert target.name == "foo.flac"

    target = music_commands._resolve_target(
        SimpleNamespace(out=str(tmp_path / "foo.flac")), cfg, "a - b.mp3", ".mp3",
    )
    assert target.name == "foo.mp3"

    target = music_commands._resolve_target(
        SimpleNamespace(out=str(tmp_path / "foo")), cfg, "a - b.mp3", ".mp3",
    )
    assert target.name == "foo.mp3"

    target = music_commands._resolve_target(
        SimpleNamespace(out=str(tmp_path) + "/"), cfg, "a - b.flac", ".flac",
    )
    assert target == (tmp_path / "a - b.flac").resolve()


def test_music_auth_login_json_flow(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path / "home"))
    provider = FakeProvider()
    _patch_provider(monkeypatch, provider)
    code = cli.main(["music", "auth", "login", "--json", "--quiet"])
    assert code == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    qr_event = lines[0]
    assert qr_event["event"] == "qr"
    assert qr_event["source"] == "netease"
    assert qr_event["url"].startswith("https://music.163.com/login?codekey=")
    from pathlib import Path
    assert Path(qr_event["qr_png"]).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    success = [line for line in lines if line.get("event") == "success"][0]
    assert success["user"]["nickname"] == "tester"
    assert Path(success["cookies_file"]).exists()

    status_code = cli.main(["music", "auth", "status"])
    assert status_code == 0
    status = json.loads(capsys.readouterr().out)
    assert status["ok"] is True and status["logged_in"] is True

    logout_code = cli.main(["music", "auth", "logout"])
    assert logout_code == 0
    logout = json.loads(capsys.readouterr().out)
    assert logout["removed"] is True
    assert cli.main(["music", "auth", "status"]) == 3
    capsys.readouterr()


def test_config_music_keys(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path / "home"))
    code = cli.main(["config", "get"])
    assert code == 0
    cfg = json.loads(capsys.readouterr().out)["config"]
    assert cfg["music_source"] == "netease"
    assert cfg["music_quality"] == "best"

    assert cli.main(["config", "set", "music_quality", "flac"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["value"] == "flac"

    assert cli.main(["config", "set", "music_quality", "banana"]) == 2
    err = json.loads(capsys.readouterr().out)
    assert err["error"]["code"] == "INVALID_QUALITY"

    assert cli.main(["config", "set", "music_source", "kugou"]) == 2
    capsys.readouterr()
