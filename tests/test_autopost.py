import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
import requests

from autopost import oauth1
from autopost.config import ConfigError, Secrets, load_settings
from autopost.platforms import PUBLISHERS
from autopost.platforms.base import Context, PublishError, Result
from autopost.platforms.x import weighted_length
from autopost.posts import load_posts
from autopost.runner import run, validate_all
from autopost.state import State

CONFIG = """
timezone: Asia/Kolkata
media_base_url: https://cdn.example.com/media/
max_late_hours: 12
max_attempts: 2
accounts:
  yt: {platform: youtube, secret_prefix: YT}
  xa: {platform: x, secret_prefix: XA}
  xb: {platform: twitter, secret_prefix: XB}
  ig: {platform: instagram, secret_prefix: IG}
groups:
  all-x: [xa, xb]
"""


@pytest.fixture
def proj(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "accounts.yaml").write_text(CONFIG)
    (tmp_path / "posts").mkdir()
    (tmp_path / "media").mkdir()
    (tmp_path / "media" / "clip.mp4").write_bytes(b"\0" * 1000)
    (tmp_path / "media" / "a.jpg").write_bytes(b"\xff\xd8" + b"\0" * 100)
    (tmp_path / "media" / "b.jpg").write_bytes(b"\xff\xd8" + b"\0" * 100)
    return tmp_path


def write_post(proj, name, text):
    (proj / "posts" / name).write_text(text)


SECRETS = Secrets({"SECRETS_JSON": json.dumps({
    "YOUTUBE_CLIENT_ID": "cid", "YOUTUBE_CLIENT_SECRET": "cs", "YT_REFRESH_TOKEN": "rt",
    "X_API_KEY": "k", "X_API_SECRET": "s", "XA_ACCESS_TOKEN": "t", "XA_ACCESS_SECRET": "ts",
    "XB_ACCESS_TOKEN": "t2", "XB_ACCESS_SECRET": "ts2", "IG_ACCESS_TOKEN": "igt", "IG_USER_ID": "17841"})})


# --- OAuth 1.0a: the test vector from the OAuth Core 1.0 spec (Appendix A.5) ------
def test_oauth1_signature_matches_spec_example():
    sig = oauth1.signature(
        "GET", "http://photos.example.net/photos?file=vacation.jpg&size=original",
        {"oauth_consumer_key": "dpf43f3p2l4k3l03", "oauth_token": "nnch734d00sl2jdk",
         "oauth_signature_method": "HMAC-SHA1", "oauth_timestamp": "1191242096",
         "oauth_nonce": "kllo9940pd9333jh", "oauth_version": "1.0"},
        "kd94hf93k423kf44", "pfkkdhi9sl3r4s00")
    assert sig == "tR3+Ty81lMeYAr/Fid0kMTYa/WM="


def test_oauth1_header_shape():
    h = oauth1.auth_header("POST", "https://api.x.com/2/tweets", "ck", "cs", "tk", "ts",
                           nonce="n", timestamp="1")
    assert h.startswith("OAuth ") and 'oauth_token="tk"' in h and "oauth_signature=" in h


def test_x_weighted_length():
    assert weighted_length("hello") == 5
    assert weighted_length("see https://example.com/a/very/long/path/that/is/long") == 4 + 23
    assert weighted_length("😀") == 2  # emoji count double


# --- loading ---------------------------------------------------------------
def test_groups_timezone_and_staggered_targets(proj):
    write_post(proj, "p.yaml", """
id: p1
publish_at: 2026-12-01 18:30
targets:
  - account: all-x
    text: hi
  - account: yt
    publish_at: 2026-12-01T20:00:00Z
    video: media/clip.mp4
    title: T
""")
    s = load_settings(proj)
    (post,) = load_posts(s)
    assert [t.account for t in post.targets] == ["xa", "xb", "yt"]
    assert post.publish_at == datetime(2026, 12, 1, 13, 0, tzinfo=timezone.utc)
    assert post.targets[2].publish_at == datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)
    assert post.targets[1].platform == "x"


def test_unknown_account_and_duplicate_ids(proj):
    write_post(proj, "a.yaml", "id: same\npublish_at: 2026-12-01 10:00\ntargets: [{account: nope, text: x}]")
    with pytest.raises(ConfigError, match="unknown account"):
        load_posts(load_settings(proj))
    write_post(proj, "a.yaml", "id: same\npublish_at: 2026-12-01 10:00\ntargets: [{account: xa, text: x}]")
    write_post(proj, "b.yaml", "id: same\npublish_at: 2026-12-01 11:00\ntargets: [{account: xa, text: y}]")
    with pytest.raises(ConfigError, match="duplicate"):
        load_posts(load_settings(proj))


def test_validation_catches_platform_rules(proj):
    write_post(proj, "bad.yaml", f"""
id: bad
publish_at: 2026-12-01 10:00
targets:
  - account: xa
    text: "{'a' * 300}"
  - account: ig
    type: image
    media: [media/clip.mp4]
  - account: ig
    type: carousel
    media: [media/a.jpg]
  - account: yt
    video: media/missing.mp4
""")
    errors, _ = validate_all(load_settings(proj))
    text = "\n".join(errors)
    assert "300 characters" in text
    assert "needs an image" in text
    assert "2 to 10" in text
    assert "video file not found" in text
    assert "needs a 'title'" in text


def test_secret_check(proj):
    write_post(proj, "ok.yaml", "id: ok\npublish_at: 2026-12-01 10:00\ntargets: [{account: xa, text: hi}]")
    errors, _ = validate_all(load_settings(proj), Secrets({}))
    assert any("XA_ACCESS_TOKEN" in e for e in errors)
    errors, _ = validate_all(load_settings(proj), SECRETS)
    assert errors == []


# --- runner ----------------------------------------------------------------
class FakePub:
    platform = "x"

    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    def validate(self, t, s):
        return []

    def secrets_needed(self, account):
        return []

    def publish(self, t, ctx):
        self.calls.append(t.key)
        if self.fail:
            raise self.fail
        return Result("1", "https://x.com/i/status/1")


def test_run_posts_due_skips_future_and_late(proj, monkeypatch):
    write_post(proj, "p.yaml", """
id: due
publish_at: 2026-12-01 10:00
targets: [{account: xa, text: a}]
---
id: future
publish_at: 2026-12-02 10:00
targets: [{account: xa, text: b}]
---
id: stale
publish_at: 2026-11-28 10:00
targets: [{account: xa, text: c}]
""")
    fake = FakePub()
    monkeypatch.setitem(PUBLISHERS, "x", fake)
    s = load_settings(proj)
    st = State(proj / "state" / "posted.json")
    now = datetime(2026, 12, 1, 5, 0, tzinfo=timezone.utc)  # 10:30 IST
    assert run(s, SECRETS, st, now=now, log=lambda *a: None) == 0
    assert fake.calls == ["due::xa"]
    assert st.status("due::xa") == "posted"
    assert st.status("stale::xa") == "missed"
    assert st.status("future::xa") == "pending"
    # second run doesn't double-post
    run(s, SECRETS, st, now=now, log=lambda *a: None)
    assert fake.calls == ["due::xa"]


def test_retries_then_fails(proj, monkeypatch):
    write_post(proj, "p.yaml", "id: p\npublish_at: 2026-12-01 10:00\ntargets: [{account: xa, text: a}]")
    fake = FakePub(fail=PublishError("boom"))
    monkeypatch.setitem(PUBLISHERS, "x", fake)
    s, st = load_settings(proj), State(proj / "state" / "posted.json")
    now = datetime(2026, 12, 1, 5, 0, tzinfo=timezone.utc)
    assert run(s, SECRETS, st, now=now, log=lambda *a: None) == 1
    assert st.status("p::xa") == "retrying"
    run(s, SECRETS, st, now=now, log=lambda *a: None)
    assert st.status("p::xa") == "failed"
    run(s, SECRETS, st, now=now, log=lambda *a: None)
    assert len(fake.calls) == 2  # max_attempts: 2


def test_dry_run_posts_nothing(proj, monkeypatch):
    write_post(proj, "p.yaml", "id: p\npublish_at: 2026-12-01 10:00\ntargets: [{account: xa, text: a}]")
    fake = FakePub()
    monkeypatch.setitem(PUBLISHERS, "x", fake)
    s, st = load_settings(proj), State(proj / "state" / "posted.json")
    run(s, SECRETS, st, now=datetime(2026, 12, 2, tzinfo=timezone.utc), dry_run=True, log=lambda *a: None)
    assert fake.calls == [] and st.status("p::xa") == "pending"


# --- platform request flows against a fake HTTP server ----------------------
class Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code, self._body, self.headers = status, body or {}, headers or {}
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


def fake_http(monkeypatch, handler):
    calls = []

    def req(method, url, **kw):
        calls.append((method, url, kw))
        return handler(method, url, kw)
    monkeypatch.setattr(requests, "request", req)
    monkeypatch.setattr("time.sleep", lambda s: None)
    return calls


def target(proj, text):
    write_post(proj, "p.yaml", text)
    s = load_settings(proj)
    return s, load_posts(s)[0].targets[0]


def test_x_video_post_with_thread(proj, monkeypatch):
    s, t = target(proj, """
id: p
publish_at: 2026-12-01 10:00
targets: [{account: xa, text: hi, media: [media/clip.mp4], thread: [two]}]
""")
    state = {"n": 0}

    def h(m, u, kw):
        if u.endswith("/initialize"):
            return Resp(200, {"data": {"id": "M1"}})
        if u.endswith("/append"):
            return Resp(204)
        if u.endswith("/finalize"):
            return Resp(200, {"data": {"processing_info": {"state": "pending", "check_after_secs": 1}}})
        if "command=STATUS" in u:
            return Resp(200, {"data": {"processing_info": {"state": "succeeded"}}})
        if u.endswith("/2/tweets"):
            state["n"] += 1
            return Resp(201, {"data": {"id": f"T{state['n']}"}})
        raise AssertionError(u)
    calls = fake_http(monkeypatch, h)
    res = PUBLISHERS["x"].publish(t, Context(s, SECRETS, s.accounts["xa"], lambda *a: None))
    assert res.url == "https://x.com/i/status/T1"
    tweets = [json.loads(kw["data"]) for m, u, kw in calls if u.endswith("/2/tweets")]
    assert tweets[0] == {"text": "hi", "media": {"media_ids": ["M1"]}}
    assert tweets[1]["reply"] == {"in_reply_to_tweet_id": "T1"}
    assert all(kw["headers"]["Authorization"].startswith("OAuth ") for _, _, kw in calls)


def test_instagram_carousel(proj, monkeypatch):
    s, t = target(proj, """
id: p
publish_at: 2026-12-01 10:00
targets: [{account: ig, media: [media/a.jpg, media/b.jpg], caption: hello}]
""")
    made = []

    def h(m, u, kw):
        if m == "POST" and u.endswith("/17841/media"):
            made.append(kw["data"])
            return Resp(200, {"id": f"C{len(made)}"})
        if m == "GET" and kw["params"].get("fields") == "status_code,status":
            return Resp(200, {"status_code": "FINISHED"})
        if u.endswith("/media_publish"):
            return Resp(200, {"id": "IG9"})
        if m == "GET" and kw["params"].get("fields") == "permalink":
            return Resp(200, {"permalink": "https://www.instagram.com/p/abc/"})
        raise AssertionError((m, u))
    fake_http(monkeypatch, h)
    res = PUBLISHERS["instagram"].publish(t, Context(s, SECRETS, s.accounts["ig"], lambda *a: None))
    assert res.url == "https://www.instagram.com/p/abc/"
    assert made[0]["image_url"] == "https://cdn.example.com/media/a.jpg"
    assert made[0]["is_carousel_item"] == "true"
    assert made[2]["media_type"] == "CAROUSEL" and made[2]["children"] == "C1,C2"
    assert made[2]["caption"] == "hello"


def test_youtube_upload_and_private_warning(proj, monkeypatch):
    s, t = target(proj, """
id: p
publish_at: 2026-12-01 10:00
targets: [{account: yt, video: media/clip.mp4, title: Hi, tags: [a]}]
""")

    def h(m, u, kw):
        if "oauth2" in u:
            return Resp(200, {"access_token": "AT"})
        if m == "POST" and "uploadType=resumable" in u:
            body = json.loads(kw["data"])
            assert body["snippet"]["title"] == "Hi" and body["status"]["privacyStatus"] == "public"
            return Resp(200, {}, {"Location": "https://upload.session/1"})
        if m == "PUT":
            assert kw["headers"]["Content-Range"] == "bytes 0-999/1000"
            return Resp(200, {"id": "VID", "status": {"privacyStatus": "private"}})
        raise AssertionError(u)
    fake_http(monkeypatch, h)
    res = PUBLISHERS["youtube"].publish(t, Context(s, SECRETS, s.accounts["yt"], lambda *a: None))
    assert res.url == "https://youtu.be/VID"
    assert "audit" in res.note


def test_examples_are_valid_apart_from_missing_media():
    root = Path(__file__).resolve().parents[1]
    s = load_settings(root)
    posts = load_posts(s, root / "examples" / "posts")
    assert len(posts) == 4


# --- Google Drive daily: mirrors the real Myth Court / Gut Detective folders -------
MB = 1_000_000
DRIVE_TREE = {
    "MC": [  # Myth court (top level: full episodes + Shorts subfolders)
        {"id": "ep1full", "name": "Myth court ep1 .mp4", "mimeType": "video/mp4", "size": 1040 * MB},
        {"id": "ep2full", "name": "Myth court ep 2.mp4", "mimeType": "video/mp4", "size": 233 * MB},
        {"id": "S4", "name": "Shorts ep 4", "mimeType": "application/vnd.google-apps.folder"},
        {"id": "S2", "name": "Shorts ep 2", "mimeType": "application/vnd.google-apps.folder"},
        {"id": "S1", "name": "Shorts for ep 1", "mimeType": "application/vnd.google-apps.folder"},
    ],
    "S1": [
        {"id": "teaser", "name": "Teaser ep 1.mp4 ", "mimeType": "video/mp4", "size": 59 * MB},
        {"id": "s3", "name": "Shorts 3.mp4", "mimeType": "video/mp4", "size": 29 * MB},
        {"id": "s1", "name": "Shorts 1.mp4", "mimeType": "video/mp4", "size": 21 * MB},
    ],
    "S2": [
        {"id": "v807", "name": "VID_20261031_173525_807.mp4", "mimeType": "video/mp4", "size": 37 * MB,
         "videoMediaMetadata": {"width": 1080, "height": 1920, "durationMillis": "150000"}},
        {"id": "inshot", "name": "InShot_20261031_173003056.mp4", "mimeType": "video/mp4", "size": 72 * MB},
    ],
    "S4": [
        {"id": "hindi", "name": "क्या 16 घंटे fasting magic है या सिर्फ hype_.mp4", "mimeType": "video/mp4",
         "size": 33 * MB},
    ],
    "GD1": [
        {"id": "gd1", "name": "VID_20261031_061250_235_bsl.mp4", "mimeType": "video/mp4", "size": 15 * MB},
        {"id": "gd1txt", "name": "VID_20261031_061250_235_bsl.txt", "mimeType": "text/plain"},
    ],
}
NAMES = {"GD1": "Gut detective shorts ep1"}

DRIVE_CFG = """
drive_daily:
  time: "18:30"
  accounts: [yt, xa, ig]
  sources:
    - {series: Myth Court, hashtags: "#MythCourt", folder_id: MC, scan: subfolders, subfolder_filter: shorts}
    - {series: Gut Detective, hashtags: "#GutDetective", folder_id: PRIVATE, scan: subfolders,
       subfolder_filter: gut detective, also_folders: [GD1]}
"""


def drive_fake(monkeypatch):
    from autopost import drive

    def h(m, u, kw):
        if u == drive.API:
            fid = kw["params"]["q"].split("'")[1]
            if fid == "PRIVATE":
                return Resp(404, {"error": "File not found"})
            return Resp(200, {"files": DRIVE_TREE[fid]})
        fid = u.rsplit("/", 1)[1]
        if kw["params"].get("fields") == "name":
            return Resp(200, {"name": NAMES.get(fid, "")})
        if fid == "gd1txt":
            r = Resp(200)
            r.content = "Gut feeling ya gut science?\nPet ki sehat ka sach.".encode()
            return r
        raise AssertionError(u)
    fake_http(monkeypatch, h)

    class Stream:
        status_code = 200
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def iter_content(self, n): yield b"video-bytes"
    downloads = []
    monkeypatch.setattr(drive.requests, "get", lambda url, **kw: downloads.append(url) or Stream())
    return drive, downloads


def test_drive_order_titles_and_skips(proj, monkeypatch):
    (proj / "config" / "accounts.yaml").write_text(CONFIG + DRIVE_CFG)
    drive, downloads = drive_fake(monkeypatch)
    s, st = load_settings(proj), State(proj / "state" / "posted.json")
    sec, quiet = Secrets({"SECRETS_JSON": SECRETS._env["SECRETS_JSON"], "GOOGLE_API_KEY": "KEY"}), (lambda *a: None)

    order = [(v["id"], v["episode"], v["part"]) for v in drive.collect(
        {**drive.DEFAULTS, **s.drive_daily}, "KEY", quiet)]
    # episode order 1, 2, 4 then Gut Detective; numbers sorted naturally; full episodes never listed
    assert [o[0] for o in order] == ["s1", "s3", "teaser", "inshot", "v807", "hindi", "gd1"]

    titles = []
    for day in range(1, 8):
        drive.sync(s, sec, st, datetime(2026, 12, day, 3, 0, tzinfo=timezone.utc), quiet)
        post = [p for p in load_posts(s) if p.id == f"drive-2026-12-{day:02d}"][0]
        titles.append((post.targets[0].fields["title"], [t.account for t in post.targets]))
    assert titles[0] == ("Myth Court Ep 1 | Part 1 #Shorts", ["yt", "xa", "ig"])   # "Shorts 1" is generic
    assert titles[2][0] == "Teaser ep 1 #Shorts"                                   # real name kept
    assert titles[3] == ("Myth Court Ep 2 | Part 1 #Shorts", ["yt", "xa", "ig"])
    assert titles[4] == ("Myth Court Ep 2 | Part 2 #Shorts", ["yt", "ig"])        # 150s: X left out
    assert titles[5][0] == "क्या 16 घंटे fasting magic है या सिर्फ hype? #Shorts"     # trailing _ -> ?
    assert titles[6][0] == "Gut feeling ya gut science? #Shorts"                   # from the .txt
    ig = [p for p in load_posts(s) if p.id == "drive-2026-12-07"][0].targets[2].fields
    assert ig["caption"] == "Gut feeling ya gut science?\nPet ki sehat ka sach.\n\n#GutDetective #ScienceBased #reels"
    assert validate_all(s, state=st)[0] == []

    # due -> downloaded; then out of videos -> warns once
    drive.sync(s, sec, st, datetime(2026, 12, 7, 13, 5, tzinfo=timezone.utc), quiet)
    assert (proj / "media" / "drive" / "gd1.mp4").exists()
    assert drive.sync(s, sec, st, datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc), quiet) == 1
    assert drive.sync(s, sec, st, datetime(2026, 12, 8, 4, 0, tzinfo=timezone.utc), quiet) == 0


def test_drive_skips_full_episode_in_shorts_folder(proj, monkeypatch):
    (proj / "config" / "accounts.yaml").write_text(CONFIG + DRIVE_CFG)
    DRIVE_TREE["S1"].insert(0, {"id": "big", "name": "Shorts 0.mp4", "mimeType": "video/mp4", "size": 900 * MB})
    try:
        drive, _ = drive_fake(monkeypatch)
        s, st = load_settings(proj), State(proj / "state" / "posted.json")
        drive.sync(s, Secrets({"SECRETS_JSON": SECRETS._env["SECRETS_JSON"], "GOOGLE_API_KEY": "K"}), st, datetime(2026, 12, 1, 3, tzinfo=timezone.utc),
                   lambda *a: None)
        assert load_posts(s)[0].targets[0].fields["video"] == "drive:s1.mp4"
    finally:
        DRIVE_TREE["S1"].pop(0)


def test_public_url_for_drive_media(proj):
    from autopost.platforms.base import public_url
    s = load_settings(proj)
    assert public_url(s, "drive:v2.mp4") == "https://cdn.example.com/media/drive/v2.mp4"
    s.media_base_url = ""
    assert public_url(s, "drive:v2.mp4", Secrets({"GOOGLE_API_KEY": "KEY"})) == \
        "https://www.googleapis.com/drive/v3/files/v2?alt=media&key=KEY"


def test_quiet_until_connected(proj, monkeypatch):
    from autopost import drive
    (proj / "config" / "accounts.yaml").write_text(CONFIG + DRIVE_CFG)
    s, st = load_settings(proj), State(proj / "state" / "posted.json")
    now = datetime(2026, 12, 1, 3, tzinfo=timezone.utc)
    assert drive.sync(s, Secrets({}), st, now, lambda *a: None) == 0                       # no key
    assert drive.sync(s, Secrets({"GOOGLE_API_KEY": "K"}), st, now, lambda *a: None) == 0  # no accounts
    assert not (proj / "state" / "drive.json").exists()                                    # nothing used up
    write_post(proj, "p.yaml", "id: p\npublish_at: 2026-12-01 08:00\ntargets: [{account: xa, text: hi}]")
    assert run(s, Secrets({}), st, now=now, log=lambda *a: None) == 0                      # waits, no failure
    assert st.status("p::xa") == "pending"


def test_x_custom_secret_names(proj):
    cfg = CONFIG.replace("xb: {platform: twitter, secret_prefix: XB}",
                         "xb: {platform: twitter, secret_prefix: XB, secret_names: "
                         "{API_SECRET: CONSUMER_KEY_SECRET, ACCESS_TOKEN: ACCESS_TOKEN, ACCESS_SECRET: ACCESS_TOKEN_SECRET}}")
    (proj / "config" / "accounts.yaml").write_text(cfg)
    s = load_settings(proj)
    sec = Secrets({"X_API_KEY": "k", "CONSUMER_KEY_SECRET": "cs", "ACCESS_TOKEN": "t", "ACCESS_TOKEN_SECRET": "ts"})
    ctx = Context(s, sec, s.accounts["xb"], lambda *a: None)
    assert PUBLISHERS["x"]._creds(ctx) == ("k", "cs", "t", "ts")
    assert all(sec.has(*alts) for alts in PUBLISHERS["x"].secrets_needed(s.accounts["xb"]))


# --- YouTube channel repost (yt-dlp faked) ------------------------------------
YT_CFG = """
youtube_repost:
  channel: "@gutflixx"
  time: "18:30"
  accounts: [xa, ig]
  mode: backlog
"""
SHORTS = [  # channel Shorts tab, newest first
    {"id": "new1", "title": "Is ghee bad for your gut? #shorts", "description": "Myth vs science.\n#GutHealth",
     "duration": 45, "upload_date": "20261217"},
    {"id": "long", "title": "Long one", "description": "", "duration": 170, "upload_date": "20261215"},
    {"id": "old1", "title": "Old short", "description": "", "duration": 30, "upload_date": "20261020"},
]


def fake_ytdlp(monkeypatch, fail_download=False, fail_list=False):
    import sys, types
    calls = []

    class YDL:
        def __init__(self, opts):
            self.opts = opts
        def __enter__(self):
            return self
        def __exit__(self, *a):
            pass
        def extract_info(self, url, download=False):
            calls.append(("info", url))
            if url.endswith("/shorts"):
                if fail_list:
                    raise RuntimeError("Sign in to confirm you're not a bot")
                assert url == "https://www.youtube.com/@gutflixx/shorts"
                return {"entries": [{"id": s["id"], "title": s["title"]} for s in SHORTS]}
            vid = url.rsplit("/", 1)[1]
            return dict(next(s for s in SHORTS if s["id"] == vid), availability="public", live_status="not_live")
        def download(self, urls):
            calls.append(("download", urls[0]))
            if fail_download:
                raise RuntimeError("HTTP Error 403")
            out = Path(self.opts["outtmpl"].replace("%(ext)s", "mp4"))
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"mp4")
    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=YDL))
    return calls


def test_youtube_repost_daily(proj, monkeypatch):
    from autopost import youtube_source as ys
    (proj / "config" / "accounts.yaml").write_text(CONFIG + YT_CFG)
    calls = fake_ytdlp(monkeypatch)
    s, st = load_settings(proj), State(proj / "state" / "posted.json")
    quiet = lambda *a: None

    assert ys.sync(s, SECRETS, st, datetime(2026, 12, 18, 3, tzinfo=timezone.utc), quiet) == 0
    (post,) = load_posts(s)
    assert post.id == "yt-2026-12-18"
    x, ig = (t.fields for t in post.targets)
    assert x == {"media": ["yt:new1.mp4"], "text": "Is ghee bad for your gut? #shorts"}
    assert ig["caption"] == "Is ghee bad for your gut? #shorts\n\nMyth vs science.\n#GutHealth"
    assert not any(c[0] == "download" for c in calls)          # not due yet
    assert validate_all(s, state=st)[0] == []

    # evening: due -> downloaded, then the runner posts it (publisher faked)
    ys.sync(s, SECRETS, st, datetime(2026, 12, 18, 13, 5, tzinfo=timezone.utc), quiet)
    assert (proj / "media" / "youtube" / "new1.mp4").exists()
    fake, fake_ig = FakePub(), FakePub()
    monkeypatch.setitem(PUBLISHERS, "x", fake)
    monkeypatch.setitem(PUBLISHERS, "instagram", fake_ig)
    run(s, SECRETS, st, now=datetime(2026, 12, 18, 13, 5, tzinfo=timezone.utc), log=quiet)
    assert fake.calls == ["yt-2026-12-18::xa"] and fake_ig.calls == ["yt-2026-12-18::ig"]

    # next day: the 170s Short goes to Instagram only; the day after, the old one
    ys.sync(s, SECRETS, st, datetime(2026, 12, 19, 3, tzinfo=timezone.utc), quiet)
    nxt = [p for p in load_posts(s) if p.id == "yt-2026-12-19"][0]
    assert [t.account for t in nxt.targets] == ["ig"]


def test_youtube_published_after_and_blocked(proj, monkeypatch):
    from autopost import youtube_source as ys
    (proj / "config" / "accounts.yaml").write_text(CONFIG + YT_CFG + "  published_after: 2026-12-01\n")
    fake_ytdlp(monkeypatch)
    s, st = load_settings(proj), State(proj / "state" / "posted.json")
    q = lambda *a: None
    for day in (18, 19):
        ys.sync(s, SECRETS, st, datetime(2026, 12, day, 3, tzinfo=timezone.utc), q)
    assert ys.sync(s, SECRETS, st, datetime(2026, 12, 20, 3, tzinfo=timezone.utc), q) == 1   # old1 excluded
    assert {p.id for p in load_posts(s)} == {"yt-2026-12-18", "yt-2026-12-19"}

    # YouTube blocks listing: nothing recorded, so the next run tries again the same day
    (proj / "state" / "youtube.json").unlink()
    for p in (proj / "posts" / "youtube").glob("*"):
        p.unlink()
    fake_ytdlp(monkeypatch, fail_list=True)
    assert ys.sync(s, SECRETS, st, datetime(2026, 12, 21, 3, tzinfo=timezone.utc), q) == 1
    assert not (proj / "state" / "youtube.json").exists()


def test_youtube_download_blocked_retries(proj, monkeypatch):
    from autopost import youtube_source as ys
    (proj / "config" / "accounts.yaml").write_text(CONFIG + YT_CFG)
    fake_ytdlp(monkeypatch, fail_download=True)
    s, st = load_settings(proj), State(proj / "state" / "posted.json")
    q, evening = (lambda *a: None), datetime(2026, 12, 18, 13, 5, tzinfo=timezone.utc)
    ys.sync(s, SECRETS, st, datetime(2026, 12, 18, 3, tzinfo=timezone.utc), q)
    assert ys.sync(s, SECRETS, st, evening, q) == 1
    monkeypatch.setitem(PUBLISHERS, "instagram", FakePub())
    assert run(s, SECRETS, st, now=evening, log=q) == 1
    assert st.status("yt-2026-12-18::xa") == "retrying"          # tried again on the next run


def test_channel_url_forms():
    from autopost.youtube_source import channel_url
    assert channel_url("@gutflixx") == "https://www.youtube.com/@gutflixx/shorts"
    assert channel_url("gutflixx") == "https://www.youtube.com/@gutflixx/shorts"
    assert channel_url("https://www.youtube.com/@gutflixx/videos") == "https://www.youtube.com/@gutflixx/shorts"


def test_youtube_falls_back_to_another_player_client(proj, monkeypatch):
    import sys, types
    from autopost import youtube_source as ys
    ys._working["client"] = "unset"
    (proj / "config" / "accounts.yaml").write_text(CONFIG + YT_CFG)
    tried = []

    class YDL:
        def __init__(self, opts):
            self.client = (opts.get("extractor_args") or {}).get("youtube", {}).get("player_client", [None])[0]
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def extract_info(self, url, download=False):
            if url.endswith("/shorts"):
                return {"entries": [{"id": "new1", "title": "t"}]}
            tried.append(self.client)
            if self.client in (None, "tv_simply"):
                raise RuntimeError("Sign in to confirm you're not a bot")
            return dict(SHORTS[0], availability="public", live_status="not_live")
    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=YDL))
    s, st = load_settings(proj), State(proj / "state" / "posted.json")
    assert ys.sync(s, SECRETS, st, datetime(2026, 12, 18, 3, tzinfo=timezone.utc), lambda *a: None) == 0
    assert tried == [None, "tv_simply", "web_safari"]
    assert ys._working["client"] == "web_safari"


def test_one_slot_a_day_and_no_repeats(proj, monkeypatch):
    from autopost import youtube_source as ys
    from autopost.drive import clean_name
    assert clean_name("Soft stool that won't pass_ a hidden constipation cause.mp4") == \
        "Soft stool that won't pass: a hidden constipation cause"
    (proj / "config" / "accounts.yaml").write_text(CONFIG + YT_CFG + "  only_when_drive_empty: true\n")
    fake_ytdlp(monkeypatch)
    s, st = load_settings(proj), State(proj / "state" / "posted.json")
    q = lambda *a: None
    # Drive already posted the "ghee" video and has today's slot
    (proj / "state").mkdir(exist_ok=True)
    (proj / "state" / "drive.json").write_text(json.dumps({
        "used": {"f1": {"name": "Is ghee bad for your gut_.mp4"}}, "days": {"2026-12-18": "drive-2026-12-18"}}))
    assert ys.sync(s, SECRETS, st, datetime(2026, 12, 18, 3, tzinfo=timezone.utc), q) == 0
    assert not (proj / "posts" / "youtube").exists()            # Drive has today: no YouTube post
    # next day Drive has nothing: YouTube posts, skipping the ghee Short (already out from Drive)
    ys.sync(s, SECRETS, st, datetime(2026, 12, 19, 3, tzinfo=timezone.utc), q)
    (post,) = [p for p in load_posts(s) if p.id == "yt-2026-12-19"]
    assert post.targets[0].fields["media"] == ["yt:long.mp4"]


def test_horizontal_videos_are_never_posted():
    from autopost.drive import DEFAULTS, problem
    v = {"size": str(10 * MB), "videoMediaMetadata": {"width": 1920, "height": 1080, "durationMillis": "30000"}}
    assert problem(v, DEFAULTS) == "horizontal video, not a Short"


def test_drive_waits_until_youtube_is_done(proj, monkeypatch):
    from autopost import drive
    from autopost import youtube_source as ys
    (proj / "config" / "accounts.yaml").write_text(
        CONFIG + YT_CFG + DRIVE_CFG.replace('time: "18:30"', 'time: "18:30"\n  after_youtube: true'))
    drive_fake(monkeypatch)
    sec = Secrets({"SECRETS_JSON": SECRETS._env["SECRETS_JSON"], "GOOGLE_API_KEY": "K"})
    s, st, q = load_settings(proj), State(proj / "state" / "posted.json"), (lambda *a: None)
    day = lambda d: datetime(2026, 12, d, 3, tzinfo=timezone.utc)
    # the Drive step on its own does nothing: it runs inside the YouTube step
    assert drive.sync(s, sec, st, day(18), q) == 0 and not (proj / "state" / "drive.json").exists()
    # YouTube blocked today: Drive waits rather than taking the slot
    fake_ytdlp(monkeypatch, fail_list=True)
    ys.sync(s, sec, st, day(18), q); drive.sync(s, sec, st, day(18), q, called_from_youtube=True)
    assert not (proj / "posts" / "drive").exists()
    # YouTube posts its 3 Shorts (one is >140s, still fine) on 3 days; Drive stays quiet
    fake_ytdlp(monkeypatch)
    for d in (19, 20, 21):
        ys.sync(s, sec, st, day(d), q); drive.sync(s, sec, st, day(d), q, called_from_youtube=True)
    assert not (proj / "posts" / "drive").exists()
    # day 22: YouTube has nothing left -> Drive gets the slot
    ys.sync(s, sec, st, day(22), q); drive.sync(s, sec, st, day(22), q, called_from_youtube=True)
    assert [p.id for p in load_posts(s) if p.id.startswith("drive-")] == ["drive-2026-12-22"]


def test_youtube_new_only(proj, monkeypatch):
    """Only Shorts that appear after setup are reposted: at 8 PM that day, 1h+ after going up."""
    import sys, types
    from autopost import youtube_source as ys
    ys._working["client"] = "unset"
    cfg = YT_CFG.replace("mode: backlog", "mode: new_only").replace('time: "18:30"', 'time: "20:00"')
    (proj / "config" / "accounts.yaml").write_text(CONFIG + cfg)
    channel = [{"id": "old1", "title": "Old short"}, {"id": "old2", "title": "Older short"}]
    up = {}   # id -> unix time it went up

    class YDL:
        def __init__(self, opts): self.opts = opts
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def extract_info(self, url, download=False):
            if url.endswith("/shorts"):
                return {"entries": list(channel)}
            vid = url.rsplit("/", 1)[1]
            return {"id": vid, "title": next(c["title"] for c in channel if c["id"] == vid),
                    "description": "Desc #GutHealth", "duration": 40, "width": 1080, "height": 1920,
                    "timestamp": up.get(vid), "availability": "public", "live_status": "not_live"}
        def download(self, urls):
            out = Path(self.opts["outtmpl"].replace("%(ext)s", "mp4")); out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"mp4")
    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=YDL))
    s, st, q = load_settings(proj), State(proj / "state" / "posted.json"), (lambda *a: None)
    ist = s.timezone
    at = lambda d, h, m=0: datetime(2026, 12, d, h, m, tzinfo=ist)

    # first run: the 2 existing Shorts are noted as old, nothing scheduled
    assert ys.sync(s, SECRETS, st, at(18, 14), q) == 0
    assert not (proj / "posts" / "youtube").exists()
    # 7 PM: a new Short goes up; seen at 7:10 PM -> reposted at 8 PM
    channel.insert(0, {"id": "new1", "title": "Constipation myth"})
    up["new1"] = int(at(18, 19).timestamp())
    ys.sync(s, SECRETS, st, at(18, 19, 10), q)
    (p1,) = load_posts(s)
    assert p1.id == "yt-new1" and p1.publish_at == at(18, 20)
    assert [t.account for t in p1.targets] == ["xa", "ig"]
    # a late upload at 8:30 PM is reposted at 9:30 PM (1 hour buffer), not straight away
    channel.insert(0, {"id": "late", "title": "Late one"})
    up["late"] = int(at(18, 20, 30).timestamp())
    ys.sync(s, SECRETS, st, at(18, 20, 45), q)
    late = [p for p in load_posts(s) if p.id == "yt-late"][0]
    assert late.publish_at == at(18, 21, 30)
    # due ones are downloaded; old Shorts are never scheduled
    ys.sync(s, SECRETS, st, at(18, 20, 50), q)
    assert (proj / "media" / "youtube" / "new1.mp4").exists()
    assert not (proj / "media" / "youtube" / "late.mp4").exists()
    assert {p.id for p in load_posts(s)} == {"yt-new1", "yt-late"}


def test_instagram_facebook_login_uploads_directly(proj, monkeypatch):
    cfg = CONFIG.replace("ig: {platform: instagram, secret_prefix: IG}",
                         "ig: {platform: instagram, secret_prefix: IG, login: facebook}")
    cfg = cfg.replace("media_base_url: https://cdn.example.com/media/", 'media_base_url: ""')
    (proj / "config" / "accounts.yaml").write_text(cfg)
    (proj / "media" / "youtube").mkdir(parents=True)
    (proj / "media" / "youtube" / "abc.mp4").write_bytes(b"\0" * 2048)
    s, t = target(proj, """
id: p
publish_at: 2026-12-18 20:00
targets: [{account: ig, type: reel, media: ["yt:abc.mp4"], caption: "Hi #GutHealth"}]
""")
    assert validate_all(s)[0] == []        # no media_base_url needed with Facebook login
    sec = Secrets({"IG_ACCESS_TOKEN": "PAGE"})
    calls = []

    def h(m, u, kw):
        calls.append((m, u))
        if u.endswith("/me"):
            assert "graph.facebook.com" in u
            return Resp(200, {"instagram_business_account": {"id": "1784"}, "id": "page1"})
        if m == "POST" and u.endswith("/1784/media"):
            d = kw["data"]
            assert d["upload_type"] == "resumable" and d["media_type"] == "REELS"
            assert d["caption"] == "Hi #GutHealth" and "video_url" not in d
            return Resp(200, {"id": "C1", "uri": "https://rupload.facebook.com/ig-api-upload/v27.0/C1"})
        if u.startswith("https://rupload.facebook.com/"):
            assert kw["headers"]["Authorization"] == "OAuth PAGE"
            assert kw["headers"]["file_size"] == "2048" and kw["headers"]["offset"] == "0"
            assert len(kw["data"]) == 2048
            return Resp(200, {"success": True})
        if m == "GET" and kw["params"].get("fields") == "status_code,status":
            return Resp(200, {"status_code": "FINISHED"})
        if u.endswith("/media_publish"):
            return Resp(200, {"id": "M9"})
        if kw.get("params", {}).get("fields") == "permalink":
            return Resp(200, {"permalink": "https://www.instagram.com/reel/xyz/"})
        raise AssertionError((m, u))
    fake_http(monkeypatch, h)
    res = PUBLISHERS["instagram"].publish(t, Context(s, sec, s.accounts["ig"], lambda *a: None))
    assert res.url == "https://www.instagram.com/reel/xyz/"
    assert any(u.startswith("https://rupload.facebook.com/") for _, u in calls)


def test_instagram_via_upload_post(proj, monkeypatch):
    cfg = CONFIG.replace("ig: {platform: instagram, secret_prefix: IG}",
                         "ig: {platform: instagram, secret_prefix: IG, login: upload-post, upload_post_user: gutflix}")
    cfg = cfg.replace("media_base_url: https://cdn.example.com/media/", 'media_base_url: ""')
    (proj / "config" / "accounts.yaml").write_text(cfg)
    (proj / "media" / "youtube").mkdir(parents=True)
    (proj / "media" / "youtube" / "abc.mp4").write_bytes(b"\0" * 512)
    s, t = target(proj, """
id: p
publish_at: 2026-12-18 20:00
targets: [{account: ig, type: reel, media: ["yt:abc.mp4"], caption: "Hi #GutHealth"}]
""")
    assert validate_all(s)[0] == []
    assert validate_all(s, Secrets({}))[0] == ["account ig: missing secret IG_UPLOAD_POST_API_KEY or UPLOAD_POST_API_KEY"]
    sec = Secrets({"UPLOAD_POST_API_KEY": "KEY"})
    polls = []

    def h(m, u, kw):
        assert kw["headers"]["Authorization"] == "Apikey KEY"
        if m == "POST" and u == "https://api.upload-post.com/api/upload":
            d = kw["data"]
            assert d["user"] == "gutflix" and d["platform[]"] == "instagram" and d["media_type"] == "REELS"
            assert d["title"] == "Hi #GutHealth" and "video" in kw["files"]
            return Resp(200, {"success": True, "request_id": "R1", "message": "processing"})
        if m == "GET" and u.endswith("/uploadposts/status"):
            polls.append(1)
            if len(polls) < 2:
                return Resp(200, {"status": "in_progress"})
            return Resp(200, {"status": "completed",
                              "results": {"instagram": {"success": True, "url": "https://www.instagram.com/reel/abc/"}}})
        raise AssertionError((m, u))
    fake_http(monkeypatch, h)
    res = PUBLISHERS["instagram"].publish(t, Context(s, sec, s.accounts["ig"], lambda *a: None))
    assert res.url == "https://www.instagram.com/reel/abc/" and len(polls) == 2

    def h2(m, u, kw):
        return Resp(200, {"success": True, "results": {"instagram": {"success": False, "error": "Account not connected"}}})
    fake_http(monkeypatch, h2)
    with pytest.raises(PublishError, match="Account not connected"):
        PUBLISHERS["instagram"].publish(t, Context(s, sec, s.accounts["ig"], lambda *a: None))


def test_new_short_via_official_api_with_video_from_drive(proj, monkeypatch):
    """Official API spots the new Short; the video comes from the Drive file with the same title."""
    from autopost import youtube_source as ys, drive
    cfg = YT_CFG.replace("mode: backlog", "mode: new_only").replace('time: "18:30"', 'time: "20:00"')
    (proj / "config" / "accounts.yaml").write_text(CONFIG + cfg + """
drive_daily:
  enabled: false
  sources:
    - {series: Gut Detective, folder_id: EP3, scan: files}
""")
    ist = load_settings(proj).timezone
    at = lambda d, h, m=0: datetime(2026, 12, d, h, m, tzinfo=ist)
    channel = [{"id": "old1", "title": "Old one", "at": at(10, 19)}]

    def h(m, u, kw):
        prm = kw.get("params") or {}
        if u.endswith("/youtube/v3/channels"):
            assert prm["forHandle"] == "@gutflixx" and prm["key"] == "GK"
            return Resp(200, {"items": [{"id": "UCabc123"}]})
        if u.endswith("/youtube/v3/playlistItems"):
            assert prm["playlistId"] == "UUSHabc123"
            return Resp(200, {"items": [{"snippet": {"title": c["title"], "description": "Desc"},
                                         "contentDetails": {"videoId": c["id"],
                                                            "videoPublishedAt": c["at"].astimezone(timezone.utc).isoformat().replace("+00:00", "Z")}}
                                        for c in channel]})
        if u.endswith("/youtube/v3/videos"):
            return Resp(200, {"items": [{"id": c["id"], "contentDetails": {"duration": "PT45S"}} for c in channel]})
        if u == drive.API and "'EP3' in parents" in prm.get("q", ""):
            return Resp(200, {"files": [{"id": "d1", "name": "Why fiber and water can fail to relieve constipation.mp4",
                                         "mimeType": "video/mp4", "size": "11000000"}]})
        if u.endswith("/files/EP3"):
            return Resp(200, {"name": "Ep 3 shorts"})
        raise AssertionError((m, u, prm))
    fake_http(monkeypatch, h)

    class Stream:
        status_code = 200
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def iter_content(self, n): yield b"drive-video"
    got = []
    monkeypatch.setattr(drive.requests, "get", lambda url, **kw: got.append(url) or Stream())
    import sys
    monkeypatch.setitem(sys.modules, "yt_dlp", None)   # the unofficial downloader is never needed

    sec = Secrets({"SECRETS_JSON": SECRETS._env["SECRETS_JSON"], "GOOGLE_API_KEY": "GK"})
    s, st, q = load_settings(proj), State(proj / "state" / "posted.json"), (lambda *a: None)
    assert ys.sync(s, sec, st, at(22, 14), q) == 0            # baseline: old1 is old
    channel.insert(0, {"id": "new1", "title": "Why fiber and water can fail to relieve constipation #shorts",
                       "at": at(22, 19)})
    ys.sync(s, sec, st, at(22, 19, 20), q)
    (post,) = load_posts(s)
    assert post.id == "yt-new1" and post.publish_at == at(22, 20)
    assert all(t.fields["media"] == ["drive:d1.mp4"] for t in post.targets)
    assert post.targets[0].fields["text"] == "Why fiber and water can fail to relieve constipation #shorts"
    ys.sync(s, sec, st, at(22, 20, 5), q)                     # due: fetched from Drive
    assert (proj / "media" / "drive" / "d1.mp4").read_bytes() == b"drive-video"


def test_iso_duration():
    from autopost.youtube_source import _iso_seconds
    assert _iso_seconds("PT45S") == 45 and _iso_seconds("PT1M5S") == 65 and _iso_seconds("PT2H") == 7200


def test_hand_scheduled_shorts_are_not_reposted_twice(proj, monkeypatch):
    import sys, types
    from autopost import youtube_source as ys
    cfg = YT_CFG.replace("mode: backlog", "mode: new_only").replace('time: "18:30"', 'time: "20:00"')
    (proj / "config" / "accounts.yaml").write_text(CONFIG + cfg)
    write_post(proj, "ep4.yaml", 'id: ep4-s1\npublish_at: 2027-01-07 20:00\n'
               'youtube_title: "Why your gut is called a second brain"\n'
               'targets: [{account: xa, text: hi, media: [media/clip.mp4]}]\n')
    channel = [{"id": "old1", "title": "Old"}]

    class YDL:
        def __init__(self, o): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def extract_info(self, url, download=False):
            if url.endswith("/shorts"):
                return {"entries": list(channel)}
            return {"id": "x", "title": "x", "duration": 30, "availability": "public", "live_status": "not_live"}
    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=YDL))
    s, st, q = load_settings(proj), State(proj / "state" / "posted.json"), (lambda *a: None)
    ys.sync(s, SECRETS, st, datetime(2027, 1, 7, 14, tzinfo=s.timezone), q)
    channel.insert(0, {"id": "s1", "title": "Why your gut is called a SECOND BRAIN #shorts"})
    ys.sync(s, SECRETS, st, datetime(2027, 1, 7, 19, 10, tzinfo=s.timezone), q)
    assert [p.id for p in load_posts(s)] == ["ep4-s1"]          # no extra yt-s1 repost


def test_youtube_scheduled_go_live(proj, monkeypatch):
    s, t = target(proj, """
id: p
publish_at: 2027-01-04 14:00
targets: [{account: yt, video: media/clip.mp4, title: "Why your gut is called a second brain",
           go_live_at: "2027-01-07 19:00"}]
""")
    assert validate_all(s)[0] == []
    sent = {}

    def h(m, u, kw):
        if "oauth2" in u:
            return Resp(200, {"access_token": "AT"})
        if m == "POST" and "uploadType=resumable" in u:
            sent.update(json.loads(kw["data"]))
            return Resp(200, {}, {"Location": "https://upload.session/1"})
        if m == "PUT":
            return Resp(200, {"id": "VID", "status": {"privacyStatus": "private",
                                                      "publishAt": sent["status"]["publishAt"]}})
        raise AssertionError(u)
    fake_http(monkeypatch, h)
    res = PUBLISHERS["youtube"].publish(t, Context(s, SECRETS, s.accounts["yt"], lambda *a: None))
    assert sent["status"]["privacyStatus"] == "private"
    assert sent["status"]["publishAt"] == "2027-01-07T13:30:00.000Z"      # 7 PM IST
    assert "scheduled on YouTube" in res.note

    # a go-live time before the upload is refused
    s2, t2 = target(proj, """
id: p
publish_at: 2027-01-08 14:00
targets: [{account: yt, video: media/clip.mp4, title: T, go_live_at: "2027-01-07 19:00"}]
""")
    assert any("go_live_at must be after" in e for e in validate_all(s2)[0])


def test_drive_match_by_key_words_real_ep3(proj, monkeypatch):
    from autopost import youtube_source as ys, drive
    (proj / "config" / "accounts.yaml").write_text(CONFIG + """
drive_daily:
  enabled: false
  sources:
    - {series: Gut Detective, folder_id: EP3, scan: files}
""")
    files = [{"id": i, "name": n, "mimeType": "video/mp4"} for i, n in [
        ("f1", "Why daily bowel movements can still be constipation.mp4"),
        ("f2", "Why fiber and water can fail to relieve constipation.mp4"),
        ("f3", "Soft stool that won't pass_ a hidden constipation cause.mp4"),
        ("f4", "The truth about drinking more water for constipation.mp4")]]

    def h(m, u, kw):
        if u == drive.API:
            return Resp(200, {"files": files})
        return Resp(200, {"name": "Ep 3 shorts"})
    fake_http(monkeypatch, h)
    s, sec, q = load_settings(proj), Secrets({"GOOGLE_API_KEY": "K"}), (lambda *a: None)
    m = ys.drive_match(s, sec, "Soft stool can still lead to constipation if muscle coordination is off. "
                                "Let's dive deeper! #Consti", q)
    assert m[2] == "f3"
    assert ys.drive_match(s, sec, "Does fiber and water always relieve constipation? #shorts", q)[2] == "f2"
    assert ys.drive_match(s, sec, "Drinking more water for constipation: the truth", q)[2] == "f4"
    assert ys.drive_match(s, sec, "Completely different topic about sleep", q) is None
    # a file already posted is never picked again
    (proj / "state").mkdir(exist_ok=True)
    (proj / "state" / "youtube.json").write_text(json.dumps({"used": {"x": {"drive_file": "f3"}}}))
    assert ys.drive_match(s, sec, "Soft stool can still lead to constipation", q) is None


def test_noticed_between_7_and_8_posts_at_8(proj, monkeypatch):
    import sys, types
    from autopost import youtube_source as ys
    cfg = YT_CFG.replace("mode: backlog", "mode: new_only").replace('time: "18:30"', 'time: "20:00"')
    (proj / "config" / "accounts.yaml").write_text(CONFIG + cfg)
    channel = [{"id": "old", "title": "Old"}]

    class YDL:
        def __init__(self, o): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def extract_info(self, url, download=False):
            if url.endswith("/shorts"):
                return {"entries": list(channel)}
            raise RuntimeError("Sign in to confirm you're not a bot")   # no details, no timestamp
    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=YDL))
    s, st, q = load_settings(proj), State(proj / "state" / "posted.json"), (lambda *a: None)
    at = lambda h, m=0: datetime(2026, 12, 23, h, m, tzinfo=s.timezone)
    ys.sync(s, SECRETS, st, at(14), q)
    channel.insert(0, {"id": "n1", "title": "New one"})
    ys.sync(s, SECRETS, st, at(19, 25), q)
    (p1,) = load_posts(s)
    assert p1.publish_at == at(20)
