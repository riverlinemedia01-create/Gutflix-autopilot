"""Daily repost of the gutflixx YouTube channel's Shorts to X and Instagram.

Each day `python -m autopost youtube-sync`:
  1. lists the channel's Shorts tab (newest first),
  2. picks the newest Short that hasn't been reposted yet (or the oldest, if order: oldest_first),
  3. writes a normal post file for it in posts/youtube/<date>.yaml, using the Short's
     own YouTube title and description, and
  4. downloads the video of any post that is due now into media/youtube/.

It uses yt-dlp, an unofficial downloader. YouTube's terms don't allow downloading
outside its own apps, and YouTube sometimes blocks it on GitHub's servers. When that
happens the day's post is retried on the next runs and you get GitHub's failure email.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path

import yaml

from .config import Secrets, Settings
from .platforms import PUBLISHERS
from .platforms.base import PublishError, local_path
from .platforms.x import weighted_length
from .posts import load_posts
from .state import State

DONE = ("posted", "missed", "failed")
X_MAX_SECONDS = 140

DEFAULTS = {
    "time": "18:30",
    "order": "newest_first",      # newest_first | oldest_first
    "published_after": None,      # e.g. 2026-11-01: never repost Shorts published before this
    "max_seconds": 180,
    "only_when_drive_empty": False,
    "mode": "new_only",           # new_only: only Shorts published after setup | backlog: one a day
    "buffer_minutes": 60,         # never repost sooner than this after the Short went up
    "use_youtube_api": True,      # spot new Shorts with YouTube's official API (GOOGLE_API_KEY)
    "video_from_drive": True,     # take the video file from Drive when a file matches the title
    "x_text": "{title}",
    "instagram_caption": "{title}\n\n{description}",
}


class _Safe(dict):
    def __missing__(self, k):
        return "{" + k + "}"


def _ydl_opts(secrets: Secrets, extra: dict | None = None) -> dict:
    opts = {"quiet": True, "no_warnings": True, "noprogress": True, "retries": 3}
    cookies = secrets.get("YT_COOKIES", required=False)
    if cookies:  # optional: a cookies.txt export, for when YouTube asks to "confirm you're not a bot"
        fd, path = tempfile.mkstemp(suffix=".txt")
        with os.fdopen(fd, "w") as f:
            f.write(cookies)
        opts["cookiefile"] = path
    opts.update(extra or {})
    return opts


# YouTube app identities to try, in order, when one is asked to "confirm you're not a bot".
# None = yt-dlp's own default choice. Override with youtube_repost.player_clients in the config.
PLAYER_CLIENTS = [None, "tv_simply", "web_safari", "mweb", "android_vr", "tv", "web_embedded", "ios"]
_working: dict = {"client": "unset"}   # remembers what worked within one run


def _client_opts(client):
    return {} if client is None else {"extractor_args": {"youtube": {"player_client": [client]}}}


def _with_fallback(secrets: Secrets, extra: dict, action, clients=None, log=print):
    """Run action(ydl) with each player client until one isn't blocked."""
    yt_dlp = _yt_dlp()
    order = list(clients or PLAYER_CLIENTS)
    if _working["client"] != "unset":
        order.remove(_working["client"]) if _working["client"] in order else None
        order.insert(0, _working["client"])
    last = None
    for client in order:
        try:
            with yt_dlp.YoutubeDL(_ydl_opts(secrets, {**extra, **_client_opts(client)})) as ydl:
                out = action(ydl)
            if _working["client"] != client:
                log(f"  YouTube access worked using player client: {client or 'default'}")
            _working["client"] = client
            return out
        except Exception as e:  # yt-dlp raises its own error types
            last = e
            msg = str(e)
            if not any(k in msg for k in ("not a bot", "Sign in", "403", "429", "unavailable",
                                          "Requested format", "n challenge", "Signature")):
                break  # a different problem: trying other clients won't help
    raise PublishError(str(last)[:400])


def _yt_dlp():
    try:
        import yt_dlp
    except ImportError as e:
        raise PublishError("yt-dlp isn't installed (the workflow installs it with pip)") from e
    return yt_dlp


def channel_url(channel: str) -> str:
    channel = channel.strip()
    if channel.startswith("http"):
        base = channel.rstrip("/")
        base = re.sub(r"/(shorts|videos|featured)$", "", base)
    else:
        base = "https://www.youtube.com/" + (channel if channel.startswith(("@", "channel/")) else "@" + channel)
    return base + "/shorts"


def list_shorts(channel: str, secrets: Secrets) -> list[dict]:
    """Shorts on the channel, newest first: [{'id', 'title'}]."""
    yt_dlp = _yt_dlp()
    try:
        with yt_dlp.YoutubeDL(_ydl_opts(secrets, {"extract_flat": "in_playlist"})) as ydl:
            info = ydl.extract_info(channel_url(channel), download=False)
    except Exception as e:  # yt-dlp raises its own DownloadError types
        raise PublishError(f"couldn't list the channel's Shorts: {str(e)[:300]}")
    out = []
    for e in info.get("entries") or []:
        if e and e.get("id"):
            out.append({"id": e["id"], "title": e.get("title") or ""})
    return out


def details(video_id: str, secrets: Secrets) -> dict:
    try:
        info = _with_fallback(secrets, {"skip_download": True}, lambda ydl: ydl.extract_info(
            f"https://www.youtube.com/shorts/{video_id}", download=False), _CLIENTS)
    except PublishError as e:
        raise PublishError(f"couldn't read Short {video_id}: {e}")
    return {k: info.get(k) for k in ("id", "title", "description", "duration", "upload_date", "timestamp",
                                       "release_timestamp", "width", "height", "availability", "live_status")}


def download(video_id: str, dest: Path, secrets: Secrets, log=print) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    opts = {
        # H.264 + AAC in MP4 plays everywhere X and Instagram accept.
        "format": "bv*[vcodec^=avc1][ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b",
        "merge_output_format": "mp4",
        "outtmpl": str(dest.with_suffix("")) + ".%(ext)s",
        "overwrites": True,
    }
    extra = opts
    try:
        _with_fallback(secrets, extra, lambda ydl: ydl.download(
            [f"https://www.youtube.com/shorts/{video_id}"]), _CLIENTS, log)
    except PublishError as e:
        raise PublishError(f"couldn't download Short {video_id}: {e}")
    if not dest.exists():
        got = sorted(dest.parent.glob(dest.stem + ".*"))
        if got:
            os.replace(got[0], dest)
    if not dest.exists():
        raise PublishError(f"download of {video_id} produced no file")
    log(f"  downloaded {dest.name} ({dest.stat().st_size / 1e6:.1f} MB)")


YT_API = "https://www.googleapis.com/youtube/v3"


def _iso_seconds(d: str) -> int:
    """PT1M5S -> 65"""
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", d or "")
    if not m:
        return 0
    dd, h, mi, se = (int(x or 0) for x in m.groups())
    return ((dd * 24 + h) * 60 + mi) * 60 + se


def api_list_shorts(channel: str, key: str) -> list[dict]:
    """Shorts on the channel, newest first, through YouTube's official Data API.
    [{'id','title','description','timestamp','duration'}]"""
    from .platforms.base import http
    handle = channel.strip()
    if handle.startswith("http"):
        handle = re.sub(r"/(shorts|videos|featured)$", "", handle.rstrip("/")).rsplit("/", 1)[1]
    params = {"part": "id", "key": key}
    if handle.startswith("UC"):
        params["id"] = handle
    else:
        params["forHandle"] = handle if handle.startswith("@") else "@" + handle
    try:
        items = http("GET", f"{YT_API}/channels", params=params).json().get("items") or []
    except PublishError as e:
        raise PublishError(f"YouTube API: {e} (is 'YouTube Data API v3' enabled for GOOGLE_API_KEY?)")
    if not items:
        raise PublishError(f"YouTube API: channel {channel} not found")
    cid = items[0]["id"]
    # "UUSH" + channel id is the channel's Shorts-only playlist.
    j = http("GET", f"{YT_API}/playlistItems", params={
        "part": "snippet,contentDetails", "playlistId": "UUSH" + cid[2:], "maxResults": 50, "key": key}).json()
    out = []
    for it in j.get("items") or []:
        sn, cd = it.get("snippet") or {}, it.get("contentDetails") or {}
        vid = cd.get("videoId") or (sn.get("resourceId") or {}).get("videoId")
        if not vid or sn.get("title") in ("Private video", "Deleted video"):
            continue
        ts = cd.get("videoPublishedAt") or sn.get("publishedAt")
        out.append({"id": vid, "title": sn.get("title") or "", "description": sn.get("description") or "",
                    "timestamp": int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()) if ts else None})
    if out:  # durations, one call for all
        v = http("GET", f"{YT_API}/videos", params={
            "part": "contentDetails", "id": ",".join(o["id"] for o in out), "key": key}).json()
        dur = {x["id"]: _iso_seconds((x.get("contentDetails") or {}).get("duration")) for x in v.get("items") or []}
        for o in out:
            o["duration"] = dur.get(o["id"]) or None
    out.sort(key=lambda o: o.get("timestamp") or 0, reverse=True)
    return out


_STOP = set("""a an the and or but if is are was were be been to of in on for with at by from as it its this that
these those your you our we can can't cannot not no do does did why what how when who which will would should could
still just more most very really lets let's dive deeper may might than then so too also into about over under
hai hain kya nahi aur ka ki ke se mein ko""".split())


def _words(t: str) -> set:
    t = re.sub(r"#\w+", " ", (t or "").lower()).replace("_", " ")
    return {w for w in re.findall(r"[^\W\d_][\w'-]*", t) if len(w) >= 3 and w not in _STOP}


def _used_drive_files(root: Path) -> set:
    used = set()
    for name in ("youtube.json", "drive.json"):
        p = root / "state" / name
        if p.exists():
            d = json.loads(p.read_text())
            if name == "drive.json":
                used |= set(d.get("used", {}))
            else:
                used |= {u.get("drive_file") for u in d.get("used", {}).values() if u.get("drive_file")}
    return used


def drive_match(settings: Settings, secrets: Secrets, title: str, log=print, duration=None):
    """The Drive video for a YouTube Short: (drive: ref, file name, file id), or None.

    Exact title match first; otherwise the unused Drive file sharing the most key words with
    the YouTube title (at least 2, and clearly ahead of the runner-up). Duration breaks ties."""
    from .drive import DEFAULTS as DD, clean_name, collect, _ext
    srcs = (settings.drive_daily or {}).get("sources")
    key = secrets.get("GOOGLE_API_KEY", required=False)
    if not (srcs and key and title):
        return None
    try:
        vids = collect({**DD, **settings.drive_daily}, key, lambda *a: None)
    except PublishError as e:
        log(f"  couldn't read Drive to find the video: {e}")
        return None
    used = _used_drive_files(settings.root)
    vids = [v for v in vids if v["id"] not in used]
    pick = lambda v: (f"drive:{v['id']}{_ext(v['name'], v.get('mimeType', ''))}", v["name"].strip(), v["id"])
    want = _norm(title)
    for v in vids:
        have = _norm(clean_name(v["name"]))
        if len(have) >= 8 and (have == want or have.startswith(want) or want.startswith(have)):
            return pick(v)
    tw = _words(title)
    scored = []
    for v in vids:
        shared = len(tw & _words(clean_name(v["name"])))
        dur = ((v.get("videoMediaMetadata") or {}).get("durationMillis"))
        close = bool(duration and dur and abs(int(dur) / 1000 - duration) <= 1.5)
        scored.append((shared + (2 if close else 0), shared, v))
    scored.sort(key=lambda x: x[0], reverse=True)
    if scored and scored[0][1] >= 2 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        v = scored[0][2]
        log(f"  matched by key words: '{v['name'].strip()}'")
        return pick(v)
    if scored and scored[0][0] >= 2:
        log("  several Drive files look alike; not guessing")
    return None


def _fit_x(text: str) -> str:
    while weighted_length(text) > 280:
        text = text[:-2].rstrip() + "…"
    return text


def build_post(settings: Settings, cfg: dict, d: dict, day: str) -> dict:
    title = (d.get("title") or "").strip()
    desc = (d.get("description") or "").strip()
    vals = _Safe(title=title, description=desc, date=day, id=d["id"],
                 url=f"https://youtube.com/shorts/{d['id']}")
    ref = f"yt:{d['id']}.mp4"
    dur = d.get("duration")
    targets, notes = [], []
    for acct in settings.resolve_targets(cfg.get("accounts") or list(settings.accounts)):
        platform = settings.accounts[acct].platform
        if platform == "instagram":
            cap = re.sub(r"\n{3,}", "\n\n", cfg["instagram_caption"].format_map(vals)).strip()
            # Instagram allows 30 hashtags: drop extras from the end
            while cap.count("#") > 30:
                cap = cap[:cap.rfind("#")].rstrip()
            targets.append({"account": acct, "type": "reel", "media": [ref], "caption": cap[:2200]})
        elif platform == "x":
            if dur and dur > X_MAX_SECONDS:
                notes.append(f"{acct} left out: {dur:.0f}s is over X's {X_MAX_SECONDS}s limit without Premium")
                continue
            targets.append({"account": acct, "media": [ref],
                            "text": _fit_x(re.sub(r"[ \t]+", " ", cfg["x_text"].format_map(vals)).strip())})
        else:
            notes.append(f"{acct} left out: reposting to YouTube itself makes no sense")
    post = {"id": f"yt-{day}", "publish_at": f"{day} {cfg['time']}",
            "youtube": {"id": d["id"], "title": title, "uploaded": d.get("upload_date")},
            "targets": targets}
    if notes:
        post["notes"] = notes
    return post


def _norm(t: str) -> str:
    t = re.sub(r"#\w+", "", (t or "").lower())
    return re.sub(r"[^\w]+", "", t)


def _posted_from_drive(root: Path) -> list[str]:
    p = root / "state" / "drive.json"
    if not p.exists():
        return []
    from .drive import clean_name
    used = json.loads(p.read_text()).get("used", {})
    return [n for n in (_norm(clean_name(u.get("name", ""))) for u in used.values()) if len(n) >= 12]


def _drive_has_today(root: Path, today: str) -> bool:
    p = root / "state" / "drive.json"
    return p.exists() and bool(json.loads(p.read_text()).get("days", {}).get(today))


def _connected(settings, secrets, cfg):
    return [a for a in settings.resolve_targets(cfg.get("accounts") or list(settings.accounts))
            if all(secrets.has(*alts) for alts in
                   PUBLISHERS[settings.accounts[a].platform].secrets_needed(settings.accounts[a]))]


_CLIENTS = None


def sync(settings: Settings, secrets: Secrets, state: State, now: datetime, log=print) -> int:
    global _CLIENTS
    raw = settings.youtube_repost
    if raw and raw.get("player_clients"):
        _CLIENTS = [None if c in (None, "default") else c for c in raw["player_clients"]]
    cfg = {**DEFAULTS, **(raw or {})}
    if not raw or not cfg.get("enabled", True) or not cfg.get("channel"):
        log("YouTube reposting is off (set youtube_repost in config/accounts.yaml).")
        return 0
    if not _connected(settings, secrets, cfg):
        log("YouTube reposting is waiting: none of its accounts are connected yet.")
        return 0

    root = settings.root
    ypath = root / "state" / "youtube.json"
    ystate = json.loads(ypath.read_text()) if ypath.exists() else {}
    used: dict = ystate.setdefault("used", {})
    days: dict = ystate.setdefault("days", {})
    skipped: dict = ystate.setdefault("skipped", {})
    rc = 0

    if cfg["mode"] == "new_only":
        rc = _sync_new_only(settings, secrets, cfg, ystate, now, log)
        ypath.parent.mkdir(parents=True, exist_ok=True)
        ypath.write_text(json.dumps(ystate, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                         encoding="utf-8")
        return max(rc, _download_due(settings, secrets, state, now, log))

    today = now.astimezone(settings.timezone).date().isoformat()
    if today not in days and cfg.get("only_when_drive_empty") and _drive_has_today(root, today):
        log("YouTube: today's slot is taken by a Drive Short, so no YouTube repost today.")
    elif today not in days:
        drive_titles = _posted_from_drive(root)
        try:
            shorts = list_shorts(cfg["channel"], secrets)
        except PublishError as e:
            # Not recorded as done, so the next run tries again today.
            log(f"ERROR: {e}")
            log("If this says 'confirm you're not a bot', add the YT_COOKIES secret (README).")
            return 1
        if cfg["order"] == "oldest_first":
            shorts = list(reversed(shorts))
        after = str(cfg["published_after"]).replace("-", "") if cfg.get("published_after") else None
        log(f"YouTube: {len(shorts)} Shorts on the channel, "
            f"{sum(1 for s in shorts if s['id'] not in used and s['id'] not in skipped)} not reposted yet")
        chosen = None
        for s in shorts:
            if s["id"] in used or s["id"] in skipped:
                continue
            nt = _norm(s["title"])
            if nt and any(nt.startswith(d_) or d_.startswith(nt) for d_ in drive_titles):
                skipped[s["id"]] = {"title": s["title"], "reason": "already posted from Drive"}
                log(f"  skipping '{s['title']}': already posted from Drive")
                continue
            try:
                d = details(s["id"], secrets)
            except PublishError as e:
                log(f"ERROR: {e}")
                return 1
            if d.get("live_status") not in (None, "not_live", "was_live") or \
                    d.get("availability") not in (None, "public", "unlisted"):
                skipped[s["id"]] = {"title": d.get("title"), "reason": "not a public, finished video"}
                continue
            if after and d.get("upload_date") and d["upload_date"] < after:
                if cfg["order"] == "newest_first":
                    break  # everything after this is older still
                skipped[s["id"]] = {"title": d.get("title"), "reason": f"published before {cfg['published_after']}"}
                continue
            if d.get("width") and d.get("height") and d["width"] > d["height"]:
                skipped[s["id"]] = {"title": d.get("title"), "reason": "horizontal video, not a Short"}
                continue
            if d.get("duration") and d["duration"] > cfg["max_seconds"]:
                skipped[s["id"]] = {"title": d.get("title"), "reason": f"{d['duration']}s is longer than a Short"}
                continue
            chosen = d
            break
        if not chosen:
            log("WARNING: no Shorts left to repost from the channel; nothing scheduled today.")
            days[today] = None
            rc = 1
        else:
            post = build_post(settings, cfg, chosen, today)
            out = root / "posts" / "youtube" / f"{today}.yaml"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text("# Made automatically from the YouTube channel. Edit it before "
                           f"{cfg['time']} to change today's wording, or set enabled: false to skip.\n"
                           + yaml.safe_dump(post, sort_keys=False, allow_unicode=True, width=1000),
                           encoding="utf-8")
            used[chosen["id"]] = {"post": post["id"], "title": chosen.get("title"), "day": today}
            days[today] = post["id"]
            log(f"Scheduled YouTube Short '{chosen.get('title')}' ({chosen['id']}) for {today} {cfg['time']}")
            for n in post.get("notes", []):
                log(f"  note: {n}")
        ypath.parent.mkdir(parents=True, exist_ok=True)
        ypath.write_text(json.dumps(ystate, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                         encoding="utf-8")

    return max(rc, _download_due(settings, secrets, state, now, log))


def _download_due(settings, secrets, state, now, log) -> int:
    """Download the video of anything due now and not yet posted."""
    rc = 0
    ydir = settings.root / "posts" / "youtube"
    if ydir.exists():
        for post in load_posts(settings, ydir):
            for t in post.targets:
                if t.publish_at > now or state.status(t.key) in DONE:
                    continue
                for ref in [str(r) for r in (t.fields.get("media") or []) if str(r).startswith(("yt:", "drive:"))]:
                    dest = local_path(settings, ref)
                    if dest.exists():
                        continue
                    try:
                        if ref.startswith("drive:"):
                            from .drive import download as drive_download
                            drive_download(ref[6:].rsplit(".", 1)[0], secrets.get("GOOGLE_API_KEY"), dest, log)
                        else:
                            download(ref[3:].rsplit(".", 1)[0], dest, secrets, log)
                    except PublishError as e:
                        log(f"ERROR: {e}")
                        rc = 1
    return rc


def _planned_titles(settings) -> set:
    out = set()
    for f in (settings.root / "posts").rglob("*.y*ml"):
        try:
            for doc in yaml.safe_load_all(f.read_text(encoding="utf-8")):
                if isinstance(doc, dict) and doc.get("youtube_title"):
                    out.add(_norm(str(doc["youtube_title"])))
        except yaml.YAMLError:
            continue
    out.discard("")
    return out


def _sync_new_only(settings, secrets, cfg, ystate, now, log) -> int:
    """Repost each Short that appears on the channel after setup, at the daily time
    (8 PM) on the day it goes up, and never sooner than buffer_minutes after it went up."""
    from datetime import timedelta
    seen: dict = ystate.setdefault("seen", {})
    used: dict = ystate.setdefault("used", {})
    shorts, via_api = None, False
    key = secrets.get("GOOGLE_API_KEY", required=False)
    if key and cfg.get("use_youtube_api", True):
        try:
            shorts, via_api = api_list_shorts(cfg["channel"], key), True
        except PublishError as e:
            log(f"  {e}; falling back to yt-dlp to list the channel")
    if shorts is None:
        try:
            shorts = list_shorts(cfg["channel"], secrets)
        except PublishError as e:
            log(f"ERROR: {e}")
            return 1
    stamp = now.isoformat(timespec="minutes")
    if not seen:
        # First run: everything already on the channel is old. Nothing gets reposted.
        for s_ in shorts:
            seen[s_["id"]] = {"first_seen": stamp, "title": s_["title"], "old": True}
        log(f"YouTube: noted the {len(shorts)} Shorts already on the channel as old. "
            "Only Shorts published from now on will be reposted.")
        return 0
    new = [s_ for s_ in shorts if s_["id"] not in seen]
    # Shorts already scheduled by hand in posts/ (youtube_title: ...) aren't reposted again.
    planned = _planned_titles(settings)
    for s_ in [x for x in new if _norm(x["title"]) in planned]:
        seen[s_["id"]] = {"first_seen": now.isoformat(timespec="minutes"), "title": s_["title"],
                          "already_scheduled": True}
        log(f"YouTube: '{s_['title']}' is already scheduled in posts/, not reposting it again")
    new = [x for x in new if _norm(x["title"]) not in planned]
    if not new:
        log(f"YouTube: no new Shorts ({len(shorts)} on the channel, all seen before).")
        return 0
    rc = 0
    hh, mm = (int(x) for x in str(cfg["time"]).split(":"))
    buffer = timedelta(minutes=int(cfg["buffer_minutes"]))
    for s_ in reversed(new):  # oldest new one first
        seen[s_["id"]] = {"first_seen": stamp, "title": s_["title"]}
        if via_api:
            d = dict(s_)       # the official API already gave title, description, time, length
        else:
            try:
                d = details(s_["id"], secrets)
            except PublishError as e:
                log(f"  couldn't read details of '{s_['title']}', posting with its title only ({e})")
                d = {"id": s_["id"], "title": s_["title"], "description": ""}
        if d.get("width") and d.get("height") and d["width"] > d["height"]:
            log(f"  skipping '{s_['title']}': horizontal, not a Short")
            continue
        if d.get("duration") and d["duration"] > cfg["max_seconds"]:
            log(f"  skipping '{s_['title']}': longer than a Short")
            continue
        local = now.astimezone(settings.timezone)
        went_up = None
        ts = d.get("timestamp") or d.get("release_timestamp")
        if ts:
            went_up = datetime.fromtimestamp(int(ts), tz=settings.timezone)
        slot = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if went_up is None and slot - buffer <= local <= slot:
            went_up = slot - buffer   # noticed between 7 and 8 PM: it went up at the usual 7 PM
        earliest = (went_up or local) + buffer   # first seen is always after it went up
        when = max(slot, earliest)
        day = when.date().isoformat()
        post = build_post(settings, cfg, d, day)
        post["id"] = f"yt-{s_['id']}"
        match = drive_match(settings, secrets, d.get("title") or "", log, d.get("duration")) \
            if cfg.get("video_from_drive", True) else None
        if match:
            ref, fname, fid = match
            used[s_["id"]] = {"post": f"yt-{s_['id']}", "title": d.get("title"), "day": day, "drive_file": fid}
            for t in post["targets"]:
                t["media"] = [ref]
            post["youtube"]["video_from_drive"] = fname
            log(f"  using the Drive file '{fname}' for the video")
        else:
            log("  no matching Drive file; the video will be downloaded from YouTube")
        post["publish_at"] = when.strftime("%Y-%m-%d %H:%M")
        out = settings.root / "posts" / "youtube" / f"{day}-{s_['id']}.yaml"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("# Made automatically when this Short appeared on YouTube. Edit it before "
                       f"{post['publish_at']} to change the wording, or set enabled: false to skip.\n"
                       + yaml.safe_dump(post, sort_keys=False, allow_unicode=True, width=1000),
                       encoding="utf-8")
        used[s_["id"]] = {**used.get(s_["id"], {}), "post": post["id"], "title": d.get("title"), "day": day}
        log(f"YouTube: new Short '{d.get('title')}' -> reposting at {post['publish_at']}")
    return rc


def preview(settings: Settings, secrets: Secrets, count: int = 15, log=print) -> None:
    cfg = {**DEFAULTS, **(settings.youtube_repost or {})}
    ypath = settings.root / "state" / "youtube.json"
    used = (json.loads(ypath.read_text()) if ypath.exists() else {}).get("used", {})
    shorts = list_shorts(cfg["channel"], secrets)
    if cfg["order"] == "oldest_first":
        shorts = list(reversed(shorts))
    n = 0
    for s in shorts:
        if s["id"] in used:
            continue
        n += 1
        log(f"{n:3}. {s['title']}  (youtube.com/shorts/{s['id']})")
        if n >= count:
            break
    log(f"{sum(1 for s in shorts if s['id'] not in used)} Shorts not reposted yet.")
