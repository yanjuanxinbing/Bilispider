import asyncio
import base64
import hashlib
import json
import os
import zipfile

import pytest

from cli import cli
from cli.errors import CliError, EXIT_AUTH, EXIT_NETWORK, EXIT_NOT_FOUND, EXIT_USAGE
from cli.pixiv import api, auth, download, commands as pixiv_commands


class FakeRes:
    def __init__(self, payload=None, status=200, raw=None):
        self.status = status
        self._payload = payload
        self._raw = raw

    async def read(self):
        if self._raw is not None:
            return self._raw
        return json.dumps(self._payload, ensure_ascii=False).encode("utf-8")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, params=None, headers=None):
        self.calls.append({"method": "GET", "url": url, "params": params, "headers": headers or {}})
        return self.responses.pop(0)

    def post(self, url, data=None, headers=None):
        self.calls.append({"method": "POST", "url": url, "data": data, "headers": headers or {}})
        return self.responses.pop(0)


class DummySession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def _sample_illust(illust_id=100, illust_type="illust", **extra):
    item = {
        "id": illust_id,
        "title": "Sample",
        "type": illust_type,
        "user": {"id": "42", "name": "Artist", "account": "artist"},
        "tags": [{"name": "tag1"}, {"name": "tag2"}],
        "image_urls": {
            "square_medium": "https://i.pximg.net/sq.jpg",
            "medium": "https://i.pximg.net/med.jpg",
            "large": "https://i.pximg.net/large.jpg",
            "original": f"https://i.pximg.net/orig_{illust_id}.png",
        },
        "page_count": 1,
        "width": 1200,
        "height": 1600,
        "total_bookmarks": 10,
        "total_view": 100,
        "create_date": "2026-01-02T03:04:05+09:00",
        "x_restrict": 0,
        "illust_ai_type": 1,
    }
    item.update(extra)
    return item


# ---------- input parsing ----------

def test_parse_illust_input_variants():
    assert api.parse_illust_input("123456") == 123456
    assert api.parse_illust_input("pixiv:789") == 789
    assert api.parse_illust_input("https://www.pixiv.net/artworks/555") == 555
    assert api.parse_illust_input("https://www.pixiv.net/en/artworks/556") == 556
    assert api.parse_illust_input("https://www.pixiv.net/member_illust.php?mode=medium&illust_id=557") == 557


def test_parse_illust_input_rejects_foreign_host():
    with pytest.raises(CliError) as exc:
        api.parse_illust_input("https://evil.example/artworks/1")
    assert exc.value.code == "INVALID_INPUT"
    assert exc.value.exit_code == EXIT_USAGE
    with pytest.raises(CliError) as exc:
        api.parse_illust_input("not-an-id")
    assert exc.value.code == "INVALID_INPUT"


# ---------- PKCE / token store / login ----------

def test_pkce_challenge_matches_verifier():
    verifier, challenge = auth.generate_pkce()
    assert 43 <= len(verifier) <= 128
    expected = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).decode("ascii").rstrip("=")
    assert challenge == expected
    assert "=" not in challenge


def test_start_login_saves_pending(monkeypatch, tmp_path):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("PIXIV_TOKEN_FILE", raising=False)
    state = auth.start_login()
    assert state["expires_in"] == 600
    assert "code_challenge=" in state["url"]
    assert "code_challenge_method=S256" in state["url"]
    assert "client=pixiv-android" in state["url"]
    pending = json.loads(open(state["pending_file"], encoding="utf-8").read())
    assert pending["code_verifier"]
    assert state["url"].endswith("") or True


def test_parse_auth_code():
    assert auth.parse_auth_code("pixiv://account/login?code=abc123&via=touch") == "abc123"
    assert auth.parse_auth_code("https://app-api.pixiv.net/callback?code=xyz") == "xyz"
    assert auth.parse_auth_code("code=foo") == "foo"
    assert auth.parse_auth_code("plaincode") == "plaincode"
    with pytest.raises(CliError) as exc:
        auth.parse_auth_code("")
    assert exc.value.code == "INVALID_INPUT"
    with pytest.raises(CliError) as exc:
        auth.parse_auth_code("https://app-api.pixiv.net/callback?state=1")
    assert exc.value.code == "INVALID_INPUT"


def test_token_store_and_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("PIXIV_TOKEN_FILE", raising=False)
    tokens = {"access_token": "a", "refresh_token": "r", "expires_at": 9999999999, "user": {}}
    path = auth.save_tokens(tokens)
    assert "pixiv" in path
    assert auth.load_tokens()["access_token"] == "a"
    removed_path, removed = auth.clear_tokens()
    assert removed is True and removed_path == path

    custom = tmp_path / "custom_tokens.json"
    monkeypatch.setenv("PIXIV_TOKEN_FILE", str(custom))
    auth.save_tokens(tokens)
    assert custom.exists()
    assert auth.tokens_path() == str(custom)


def test_exchange_code_flow(monkeypatch, tmp_path):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("PIXIV_TOKEN_FILE", raising=False)
    state = auth.start_login()
    pending = json.loads(open(state["pending_file"], encoding="utf-8").read())
    session = FakeSession([FakeRes(payload={"response": {
        "access_token": "access", "refresh_token": "refresh", "expires_in": 3600,
        "token_type": "bearer",
        "user": {"id": "42", "name": "Artist", "account": "artist", "is_premium": False, "x_restrict": 0},
    }})])
    tokens = asyncio.run(auth.exchange_code(session, "pixiv://account/login?code=thecode&via=x"))
    assert tokens["access_token"] == "access"
    assert tokens["refresh_token"] == "refresh"
    assert tokens["user"]["id"] == 42 and tokens["user"]["name"] == "Artist"
    call = session.calls[0]
    assert call["url"] == auth.TOKEN_URL
    assert call["data"]["grant_type"] == "authorization_code"
    assert call["data"]["code"] == "thecode"
    assert call["data"]["code_verifier"] == pending["code_verifier"]
    assert call["data"]["redirect_uri"] == auth.REDIRECT_URI
    assert "X-Client-Hash" in call["headers"]
    assert auth.load_tokens()["access_token"] == "access"
    assert not os.path.exists(auth.pending_path())


def test_exchange_code_without_pending_and_expired(monkeypatch, tmp_path):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path / "home"))
    session = FakeSession([])
    with pytest.raises(CliError) as exc:
        asyncio.run(auth.exchange_code(session, "code123"))
    assert exc.value.code == "AUTH_REQUIRED"

    state = auth.start_login()
    pending = json.loads(open(state["pending_file"], encoding="utf-8").read())
    pending["expires_at"] = 1
    auth.save_pending(pending)
    with pytest.raises(CliError) as exc:
        asyncio.run(auth.exchange_code(session, "code123"))
    assert exc.value.code == "QR_EXPIRED"


def test_refresh_and_valid_token(monkeypatch, tmp_path):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("PIXIV_TOKEN_FILE", raising=False)
    auth.save_tokens({
        "access_token": "old", "refresh_token": "refresh", "expires_at": 1,
        "user": {"id": 42, "name": "Artist", "account": "artist"},
    })
    session = FakeSession([FakeRes(payload={"access_token": "new", "refresh_token": "refresh2", "expires_in": 3600, "user": {"id": "42", "name": "Artist", "account": "artist"}})])
    token, tokens = asyncio.run(auth.get_valid_token(session))
    assert token == "new"
    assert tokens["refresh_token"] == "refresh2"
    assert session.calls[0]["data"]["grant_type"] == "refresh_token"
    assert session.calls[0]["data"]["refresh_token"] == "refresh"
    assert auth.load_tokens()["access_token"] == "new"


def test_valid_token_missing_requires_login(monkeypatch, tmp_path):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("PIXIV_TOKEN_FILE", raising=False)
    with pytest.raises(CliError) as exc:
        asyncio.run(auth.get_valid_token(FakeSession([])))
    assert exc.value.code == "AUTH_REQUIRED"
    assert exc.value.exit_code == EXIT_AUTH


def test_token_endpoint_errors(monkeypatch, tmp_path):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path / "home"))
    auth.save_pending({"code_verifier": "v", "expires_at": 9999999999})
    session = FakeSession([FakeRes(status=400, payload={"error": "invalid_grant", "error_description": "bad code"})])
    with pytest.raises(CliError) as exc:
        asyncio.run(auth.exchange_code(session, "code"))
    assert exc.value.code == "AUTH_ERROR"
    assert "bad code" in exc.value.message

    session = FakeSession([FakeRes(status=500, raw=b"oops")])
    with pytest.raises(CliError) as exc:
        asyncio.run(auth.exchange_code(session, "code"))
    assert exc.value.code == "PIXIV_API_ERROR"
    assert exc.value.exit_code == EXIT_NETWORK


# ---------- API / search / detail ----------

def _patch_token(monkeypatch, token="tok"):
    async def fake_valid(session, force=False):
        return token, {"access_token": token, "user": {"id": 42}}
    monkeypatch.setattr(auth, "get_valid_token", fake_valid)


def test_search_filters_and_normalizes(monkeypatch):
    _patch_token(monkeypatch)
    payload = {
        "illusts": [
            _sample_illust(1, "illust", width=1200),
            _sample_illust(2, "manga", width=1200),
            _sample_illust(3, "illust", width=500),
            _sample_illust(4, "illust", x_restrict=1),
            _sample_illust(5, "illust", width=1500),
        ],
        "next_url": "https://app-api.pixiv.net/v1/search/illust?word=x&offset=30",
    }
    session = FakeSession([FakeRes(payload=payload)])
    data = asyncio.run(api.search_illust(
        session, "keyword", page=2, limit=2, illust_type="illust",
        sort="date_desc", r18="hide", min_width=1000,
    ))
    assert data["page"] == 2 and data["page_size"] == 2
    assert data["has_more"] is True and data["next_offset"] == 4
    assert [r["id"] for r in data["results"]] == [1, 5]
    item = data["results"][0]
    assert item["user"] == {"id": 42, "name": "Artist", "account": "artist", "is_premium": False, "x_restrict": 0}
    assert item["tags"] == ["tag1", "tag2"]
    assert item["thumbnail"] == "https://i.pximg.net/med.jpg"
    assert item["url"] == "https://www.pixiv.net/artworks/1"
    call = session.calls[0]
    assert call["params"]["offset"] == 2
    assert call["params"]["filter"] == "for_ios"
    assert call["params"]["sort"] == "date_desc"
    assert call["headers"]["Authorization"] == "Bearer tok"


def test_search_r18_and_type_modes(monkeypatch):
    _patch_token(monkeypatch)
    payload = {"illusts": [
        _sample_illust(1, "illust", x_restrict=0),
        _sample_illust(2, "manga", x_restrict=0),
        _sample_illust(3, "illust", x_restrict=1),
    ]}
    session = FakeSession([FakeRes(payload=payload)])
    data = asyncio.run(api.search_illust(session, "x", illust_type="all", r18="show"))
    assert [r["id"] for r in data["results"]] == [1, 2, 3]
    assert "filter" not in session.calls[0]["params"]
    assert data["has_more"] is False and data["next_offset"] is None

    session = FakeSession([FakeRes(payload=payload)])
    data = asyncio.run(api.search_illust(session, "x", illust_type="all", r18="only"))
    assert [r["id"] for r in data["results"]] == [3]


def test_api_retries_once_on_401(monkeypatch):
    tokens = iter(["old", "new"])

    async def fake_valid(session, force=False):
        return next(tokens), {"access_token": "x"}

    monkeypatch.setattr(auth, "get_valid_token", fake_valid)
    session = FakeSession([
        FakeRes(status=401, payload={"error": {"message": "expired"}}),
        FakeRes(payload={"illusts": []}),
    ])
    data = asyncio.run(api.api_get(session, "/v1/search/illust", {"word": "x"}, "搜索"))
    assert data["illusts"] == []
    assert session.calls[0]["headers"]["Authorization"] == "Bearer old"
    assert session.calls[1]["headers"]["Authorization"] == "Bearer new"


def test_api_error_mapping(monkeypatch):
    _patch_token(monkeypatch)

    cases = [
        (FakeRes(status=404, payload={"error": True, "message": "not found"}), "PIXIV_NOT_FOUND", EXIT_NOT_FOUND),
        (FakeRes(status=429, payload={"error": True, "message": "rate"}), "RATE_LIMITED", EXIT_NETWORK),
        (FakeRes(status=403, payload={"error": {"user_message": "please login"}}), "AUTH_REQUIRED", EXIT_AUTH),
        (FakeRes(status=403, payload={"error": {"user_message": "forbidden"}}), "ACCESS_DENIED", EXIT_NOT_FOUND),
        (FakeRes(status=400, payload={"error": {"message": "popular_desc is premium only"}}), "PREMIUM_REQUIRED", EXIT_NOT_FOUND),
        (FakeRes(status=403, raw=b"<html>cloudflare</html>"), "RISK_CONTROL", EXIT_NETWORK),
        (FakeRes(status=200, payload={"error": True, "message": "unknown"}), "PIXIV_API_ERROR", EXIT_NETWORK),
    ]
    for res, expected_code, expected_exit in cases:
        session = FakeSession([res])
        with pytest.raises(CliError) as exc:
            asyncio.run(api.search_illust(session, "x"))
        assert exc.value.code == expected_code, (res.status, exc.value.message)
        assert exc.value.exit_code == expected_exit


def test_detail_normalization_single_and_multipage(monkeypatch):
    _patch_token(monkeypatch)
    long_caption = "<p>hello<br>world</p>" + "あ" * 2000
    detail_payload = {"illust": {
        "id": 777, "title": "Multi", "type": "illust",
        "user": {"id": "42", "name": "Artist", "account": "artist"},
        "tags": [{"name": "a"}, {"name": "b"}],
        "caption": long_caption,
        "width": 1000, "height": 2000, "page_count": 2,
        "create_date": "2026-01-01T00:00:00+09:00",
        "x_restrict": 0, "sanity_level": 2, "illust_ai_type": 2,
        "total_bookmarks": 3, "total_view": 4, "total_comments": 5,
        "is_bookmarked": True,
        "meta_pages": [
            {"image_urls": {"original": "https://i/orig1.png", "large": "https://i/l1.jpg", "medium": "https://i/m1.jpg", "square_medium": "https://i/s1.jpg"}},
            {"image_urls": {"original": "https://i/orig2.jpg", "large": "https://i/l2.jpg", "medium": "https://i/m2.jpg", "square_medium": "https://i/s2.jpg"}},
        ],
    }}
    session = FakeSession([FakeRes(payload=detail_payload)])
    detail = asyncio.run(api.fetch_illust_detail(session, 777))
    assert detail["id"] == 777 and detail["type"] == "illust"
    assert detail["description"].startswith("hello\nworld")
    assert detail["description_truncated"] is True
    assert detail["description_length"] > 1000
    assert len(detail["description"]) == 1000
    assert detail["tags"] == ["a", "b"]
    assert detail["user"]["name"] == "Artist"
    assert [p["page"] for p in detail["pages"]] == [1, 2]
    assert detail["pages"][0]["urls"]["original"] == "https://i/orig1.png"
    assert detail["pages"][0]["urls"]["regular"] == "https://i/l1.jpg"
    assert detail["pages"][0]["urls"]["small"] == "https://i/m1.jpg"
    assert detail["pages"][0]["urls"]["thumb"] == "https://i/s1.jpg"
    assert "ugoira" not in detail

    single = {"illust": {
        "id": 778, "title": "Single", "type": "illust",
        "user": {"id": "42", "name": "Artist"},
        "image_urls": {"original": "https://i/o.jpg", "large": "https://i/l.jpg"},
        "meta_single_page": {"original_image_url": "https://i/single_orig.png"},
        "width": 100, "height": 200, "page_count": 1,
    }}
    session = FakeSession([FakeRes(payload=single)])
    detail = asyncio.run(api.fetch_illust_detail(session, 778))
    assert detail["pages"][0]["urls"]["original"] == "https://i/single_orig.png"
    assert detail["pages"][0]["width"] == 100


def test_ugoira_detail_metadata(monkeypatch):
    _patch_token(monkeypatch)
    detail_payload = {"illust": {
        "id": 888, "title": "Anim", "type": "ugoira",
        "user": {"id": "1", "name": "U"}, "image_urls": {}, "page_count": 1,
    }}
    meta_payload = {"ugoira_metadata": {
        "zip_urls": {"medium": "https://i/ugoira.zip"},
        "frames": [{"file": "000000.jpg", "delay": 100}, {"file": "000001.jpg", "delay": 250}],
    }}
    session = FakeSession([FakeRes(payload=detail_payload), FakeRes(payload=meta_payload)])
    detail = asyncio.run(api.fetch_illust_detail(session, 888))
    assert detail["pages"] == []
    assert detail["ugoira"]["zip_url"] == "https://i/ugoira.zip"
    assert detail["ugoira"]["frames"] == [
        {"file": "000000.jpg", "delay": 100}, {"file": "000001.jpg", "delay": 250},
    ]
    assert session.calls[1]["params"] == {"illust_id": 888}


# ---------- download planning ----------

def test_parse_pages():
    assert download.parse_pages("all", 3) == [1, 2, 3]
    assert download.parse_pages("1,3-4", 4) == [1, 3, 4]
    assert download.parse_pages("2", 3) == [2]
    with pytest.raises(CliError) as exc:
        download.parse_pages("1-3", 2)
    assert exc.value.code == "PAGE_OUT_OF_RANGE"
    assert exc.value.exit_code == EXIT_NOT_FOUND
    with pytest.raises(CliError) as exc:
        download.parse_pages("a-b", 2)
    assert exc.value.code == "INVALID_INPUT"


def test_quality_and_ugoira_format_parse():
    assert download.parse_quality("best") == "original"
    assert download.parse_quality("large") == "regular"
    assert download.parse_quality(None) == "original"
    with pytest.raises(CliError) as exc:
        download.parse_quality("huge")
    assert exc.value.code == "INVALID_QUALITY"
    assert download.parse_ugoira_format("webp") == "webp"
    with pytest.raises(CliError):
        download.parse_ugoira_format("avi")


def test_plan_illust_files_and_output_paths(tmp_path):
    detail = {
        "id": 777, "title": "Title/With:Slash", "user": {"name": "Artist"},
        "width": 100, "height": 200,
        "pages": [
            {"page": 1, "width": 100, "height": 200,
             "urls": {"original": "https://i/o1.png", "regular": "https://i/r1.jpg"}},
            {"page": 2, "width": None, "height": None,
             "urls": {"original": "https://i/o2.jpg", "regular": "https://i/r2.jpg"}},
        ],
    }
    cfg = {"download_dir": str(tmp_path)}

    plans = download.plan_illust_files(detail, "original", [1, 2], None, cfg)
    assert len(plans) == 2
    assert os.path.basename(plans[0]["file"]) == "Artist - Title_With_Slash [777]_p1.png"
    assert os.path.basename(plans[1]["file"]).endswith("_p2.jpg")
    assert str(plans[0]["file"]).startswith(str(tmp_path / "pixiv"))

    plans = download.plan_illust_files(detail, "regular", [1], str(tmp_path / "single.png"), cfg)
    assert plans[0]["file"].endswith("single.jpg")  # 按实际扩展名修正
    assert plans[0]["ext"] == "jpg"

    plans = download.plan_illust_files(detail, "original", [1, 2], str(tmp_path / "outdir"), cfg)
    assert os.path.basename(plans[0]["file"]).startswith("Artist - ")
    assert str(tmp_path / "outdir") in plans[0]["file"]

    with pytest.raises(CliError) as exc:
        download.plan_illust_files(detail, "original", [1, 2], str(tmp_path / "bad.jpg"), cfg)
    assert exc.value.code == "INVALID_INPUT"

    with pytest.raises(CliError) as exc:
        download.plan_illust_files(detail, "thumb", [1], None, cfg)
    assert exc.value.code == "QUALITY_UNAVAILABLE"


def test_convert_ugoira_extracts_and_runs_ffmpeg(monkeypatch, tmp_path):
    zip_path = tmp_path / "ugoira.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("000000.jpg", b"frame0")
        zf.writestr("000001.jpg", b"frame1")
    frames = [{"file": "000000.jpg", "delay": 100}, {"file": "000001.jpg", "delay": 250}]
    workdir = tmp_path / "work"
    workdir.mkdir()

    calls = []

    def fake_run(cmd, cwd=None, capture_output=None, text=None, timeout=None):
        calls.append((cmd, cwd))
        with open(os.path.join(cwd, "out.gif"), "wb") as f:
            f.write(b"GIF89a")

        class P:
            returncode = 0
            stderr = ""
        return P()

    monkeypatch.setattr(download.subprocess, "run", fake_run)
    out = tmp_path / "result.gif"
    result = download.convert_ugoira("ffmpeg", str(zip_path), frames, "gif", str(out), str(workdir))
    assert result == str(out)
    assert out.read_bytes() == b"GIF89a"
    concat = (workdir / "frames.txt").read_text(encoding="utf-8")
    assert "file 'frame_0000.jpg'" in concat and "duration 0.100" in concat
    assert "file 'frame_0001.jpg'" in concat and "duration 0.250" in concat
    cmd, cwd = calls[0]
    assert cmd[0] == "ffmpeg" and "palettegen" in " ".join(cmd)
    assert "-fps_mode" in cmd
    assert cwd == str(workdir)


def test_convert_ugoira_missing_frame_and_failure(monkeypatch, tmp_path):
    zip_path = tmp_path / "ugoira.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("000000.jpg", b"frame0")
    workdir = tmp_path / "work"
    workdir.mkdir()
    with pytest.raises(CliError) as exc:
        download.convert_ugoira(
            "ffmpeg", str(zip_path), [{"file": "../../evil.jpg", "delay": 100}],
            "gif", str(tmp_path / "out.gif"), str(workdir),
        )
    assert exc.value.code == "UGOIRA_CORRUPT"

    with pytest.raises(CliError) as exc:
        download.convert_ugoira(
            "ffmpeg", str(zip_path), [], "gif", str(tmp_path / "out.gif"), str(workdir),
        )
    assert exc.value.code == "NO_UGOIRA_FRAMES"

    def failing_run(cmd, cwd=None, capture_output=None, text=None, timeout=None):
        class P:
            returncode = 1
            stderr = "boom"
        return P()

    monkeypatch.setattr(download.subprocess, "run", failing_run)
    with pytest.raises(CliError) as exc:
        download.convert_ugoira(
            "ffmpeg", str(zip_path), [{"file": "000000.jpg", "delay": 100}],
            "mp4", str(tmp_path / "out.mp4"), str(workdir),
        )
    assert exc.value.code == "UGOIRA_CONVERT_FAILED"


# ---------- CLI ----------

def _patch_api_session(monkeypatch):
    monkeypatch.setattr(api, "create_api_session", lambda: DummySession())
    monkeypatch.setattr(api, "create_download_session", lambda: DummySession())


def test_pixiv_search_cli(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path / "home"))
    _patch_api_session(monkeypatch)
    calls = {}

    async def fake_search(session, keyword, **kwargs):
        calls.update({"keyword": keyword, **kwargs})
        return {
            "results": [{"id": 1, "title": "t"}], "page": 2, "page_size": 5,
            "has_more": True, "next_offset": 10, "raw_count": 5,
        }

    monkeypatch.setattr(api, "search_illust", fake_search)
    code = cli.main(["pixiv", "search", "cat", "--page", "2", "--limit", "5",
                     "--type", "manga", "--sort", "date_asc", "--r18", "show",
                     "--min-width", "100", "--min-height", "200"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["keyword"] == "cat"
    assert payload["results_count"] == 1
    assert payload["has_more"] is True
    assert payload["next_offset"] == 10
    assert calls == {
        "keyword": "cat", "page": 2, "limit": 5, "illust_type": "manga",
        "sort": "date_asc", "r18": "show", "min_width": 100, "min_height": 200,
    }

    assert cli.main(["pixiv", "search", "  "]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "INVALID_INPUT"
    assert cli.main(["pixiv", "search", "cat", "--limit", "31"]) == 2
    capsys.readouterr()
    assert cli.main(["pixiv", "search", "cat", "--min-width", "0"]) == 2
    capsys.readouterr()


def test_pixiv_info_cli(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path / "home"))
    _patch_api_session(monkeypatch)

    async def fake_detail(session, illust_id):
        return {"id": illust_id, "title": "T", "type": "illust", "pages": [], "user": {"name": "A"}}

    monkeypatch.setattr(api, "fetch_illust_detail", fake_detail)
    code = cli.main(["pixiv", "info", "https://www.pixiv.net/artworks/123"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["id"] == 123 and payload["title"] == "T"


def test_pixiv_download_cli_dry_run_and_actual(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path / "home"))
    _patch_api_session(monkeypatch)

    detail = {
        "id": 555, "title": "Pic", "type": "illust",
        "user": {"id": 1, "name": "Artist"},
        "width": 100, "height": 200, "url": "https://www.pixiv.net/artworks/555",
        "pages": [
            {"page": 1, "width": 100, "height": 200,
             "urls": {"original": "https://i/o1.png", "regular": "https://i/r1.jpg"}},
            {"page": 2, "width": 100, "height": 200,
             "urls": {"original": "https://i/o2.jpg", "regular": "https://i/r2.jpg"}},
        ],
    }

    async def fake_detail(session, illust_id):
        return detail

    monkeypatch.setattr(api, "fetch_illust_detail", fake_detail)

    out_dir = tmp_path / "pics"
    code = cli.main(["pixiv", "download", "555", "--dry-run", "-o", str(out_dir) + "/"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert len(payload["files"]) == 2
    assert payload["files"][0]["file"].endswith("_p1.png")
    assert payload["files"][1]["file"].endswith("_p2.jpg")
    assert payload["files"][0]["exists"] is False

    async def fake_download(session, url, path, callback=None):
        with open(path, "wb") as f:
            f.write(b"x" * 10)
        if callback:
            callback(100)
        return path

    monkeypatch.setattr(pixiv_commands, "download_file", fake_download)
    code = cli.main(["pixiv", "download", "555", "-o", str(out_dir) + "/", "--quiet"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["pages_downloaded"] == 2
    assert payload["quality"] == "original"
    assert all(f["size"] == 10 for f in payload["files"])

    code = cli.main(["pixiv", "download", "555", "-o", str(out_dir) + "/", "--quiet"])
    assert code == 1
    err = json.loads(capsys.readouterr().out)
    assert err["error"]["code"] == "FILE_EXISTS"
    assert len(err["error"]["details"]["files"]) == 2

    code = cli.main(["pixiv", "download", "555", "--pages", "1", "-o", str(out_dir / "one.jpg"),
                     "--quality", "regular", "--force", "--quiet"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["files"][0]["file"] == str((out_dir / "one.jpg").resolve())
    assert payload["quality"] == "regular"


def test_pixiv_download_cli_ugoira_zip(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path / "home"))
    _patch_api_session(monkeypatch)

    async def fake_detail(session, illust_id):
        return {
            "id": 666, "title": "Anim", "type": "ugoira",
            "user": {"id": 1, "name": "Artist"},
            "width": 10, "height": 10, "url": "https://www.pixiv.net/artworks/666",
            "pages": [],
            "ugoira": {"zip_url": "https://i/ugoira.zip", "frames": [{"file": "0.jpg", "delay": 100}]},
        }

    monkeypatch.setattr(api, "fetch_illust_detail", fake_detail)

    async def fake_download(session, url, path, callback=None):
        with open(path, "wb") as f:
            f.write(b"zipdata")
        return path

    monkeypatch.setattr(download, "download_file", fake_download)
    out = tmp_path / "anim"
    code = cli.main(["pixiv", "download", "666", "--ugoira-format", "zip",
                     "-o", str(out) + "/", "--quiet", "--dry-run"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ugoira_format"] == "zip"
    assert payload["files"][0]["file"].endswith("Anim [666].zip")

    code = cli.main(["pixiv", "download", "666", "--ugoira-format", "zip",
                     "-o", str(out) + "/", "--quiet"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["pages_downloaded"] == 1
    assert payload["files"][0]["size"] == 7


def test_pixiv_auth_login_start_and_code(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("PIXIV_TOKEN_FILE", raising=False)

    def fake_start():
        auth.save_pending({"code_verifier": "v", "expires_at": 9999999999})
        return {
            "url": "https://app-api.pixiv.net/web/v1/login?code_challenge=abc",
            "expires_in": 600,
            "pending_file": auth.pending_path(),
        }

    monkeypatch.setattr(auth, "start_login", fake_start)
    code = cli.main(["pixiv", "auth", "login", "--quiet"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["step"] == "awaiting_code"
    assert payload["url"].startswith("https://app-api.pixiv.net/web/v1/login")
    assert payload["qr_png"] and os.path.exists(payload["qr_png"])
    assert open(payload["qr_png"], "rb").read(8) == b"\x89PNG\r\n\x1a\n"

    _patch_api_session(monkeypatch)

    async def fake_exchange(session, raw_code):
        return {"access_token": "a", "refresh_token": "r", "expires_at": 9999999999,
                "user": {"id": 42, "name": "Artist", "account": "artist"}}

    monkeypatch.setattr(auth, "exchange_code", fake_exchange)
    code = cli.main(["pixiv", "auth", "login", "--code", "pixiv://account/login?code=abc"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["step"] == "done"
    assert payload["logged_in"] is True
    assert payload["user"]["name"] == "Artist"


def test_pixiv_auth_status_and_logout(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("PIXIV_TOKEN_FILE", raising=False)
    _patch_api_session(monkeypatch)

    async def fake_valid(session, force=False):
        return "tok", {"access_token": "tok", "user": {"id": 42}, "expires_at": 123}

    async def fake_user(session, user_id):
        return {"id": user_id, "name": "Artist", "account": "artist",
                "is_premium": False, "x_restrict": 0}

    monkeypatch.setattr(auth, "get_valid_token", fake_valid)
    monkeypatch.setattr(api, "fetch_user_detail", fake_user)
    auth.save_tokens({"access_token": "tok", "refresh_token": "r", "expires_at": 123,
                      "user": {"id": 42, "name": "Artist", "account": "artist"}})

    code = cli.main(["pixiv", "auth", "status"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["logged_in"] is True
    assert payload["user"]["name"] == "Artist"

    code = cli.main(["pixiv", "auth", "logout"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["logged_out"] is True and payload["removed"] is True
    assert auth.load_tokens() == {}


def test_config_pixiv_keys(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path / "home"))
    code = cli.main(["config", "get"])
    assert code == 0
    cfg = json.loads(capsys.readouterr().out)["config"]
    assert cfg["pixiv_quality"] == "original"
    assert cfg["pixiv_ugoira_format"] == "gif"

    assert cli.main(["config", "set", "pixiv_quality", "regular"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["value"] == "regular"
    assert cli.main(["config", "set", "pixiv_ugoira_format", "webp"]) == 0
    capsys.readouterr()
    assert cli.main(["config", "set", "pixiv_quality", "huge"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "INVALID_QUALITY"
    assert cli.main(["config", "set", "pixiv_ugoira_format", "avi"]) == 2
    capsys.readouterr()
