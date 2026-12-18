"""Instagram posts, through either of Meta's two connections:

* login: instagram (default) - Instagram API with Instagram Login (graph.instagram.com).
  Meta fetches every image and video from a public link (media_base_url / R2).
* login: upload-post - through Upload-Post (upload-post.com), which has its own Meta-approved
  app: connect Instagram on their site, no Meta developer account needed. Needs the
  UPLOAD_POST_API_KEY secret and upload_post_user (the profile name made on their site).
* login: facebook - Instagram API with Facebook Login (graph.facebook.com), for an Instagram
  professional account linked to a Facebook Page. Videos are uploaded straight from the
  runner (resumable upload), so no cloud storage is needed, and a Page token can be permanent.
"""

from __future__ import annotations

import time

import os

from .base import (Context, Publisher, PublishError, Result, http, is_drive, is_url, kind_of, local_path,
                   media_list, public_url)


def login_of(account) -> str:
    return str(account.options.get("login", "instagram")).lower()


def facebook_login(account) -> bool:
    return login_of(account) == "facebook"


def direct_upload(account) -> bool:
    """True when videos are sent as files (no public link needed)."""
    return login_of(account) in ("facebook", "upload-post")


UPLOAD_POST = "https://api.upload-post.com/api"

TYPES = ("image", "carousel", "reel", "story")


def infer_type(fields: dict) -> str:
    if fields.get("type"):
        return str(fields["type"]).lower()
    media = media_list(fields)
    if len(media) > 1:
        return "carousel"
    return "reel" if media and kind_of(media[0]) == "video" else "image"


def _upload_post_result(j: dict):
    """(ok, url, error) once Upload-Post has a final answer for Instagram, else None."""
    results = j.get("results") or {}
    ig = results.get("instagram") if isinstance(results, dict) else None
    if isinstance(ig, dict) and ("success" in ig or "error" in ig):
        return (bool(ig.get("success")), ig.get("url") or ig.get("post_url") or "",
                ig.get("error") or ig.get("message") or "failed")
    status = str(j.get("status", "")).lower()
    if status in ("failed", "error"):
        return (False, "", j.get("error") or j.get("message") or status)
    if status in ("completed", "complete", "success", "finished", "done") and not ig:
        return (True, "", "")
    if j.get("success") is False:
        return (False, "", j.get("error") or j.get("message") or str(j)[:300])
    return None


class Instagram(Publisher):
    platform = "instagram"

    def secrets_needed(self, account):
        if login_of(account) == "upload-post":
            return [(f"{account.secret_prefix}_UPLOAD_POST_API_KEY", "UPLOAD_POST_API_KEY")]
        return [(f"{account.secret_prefix}_ACCESS_TOKEN",)]

    def validate(self, t, settings):
        f, errs = t.fields, []
        kind = infer_type(f)
        media = media_list(f)
        if kind not in TYPES:
            return [f"type must be one of {', '.join(TYPES)}"]
        if not media:
            return ["Instagram posts need 'media'"]
        kinds = [kind_of(m) for m in media]
        if kind == "carousel":
            if not 2 <= len(media) <= 10:
                errs.append("a carousel needs 2 to 10 media files")
        elif len(media) != 1:
            errs.append(f"an Instagram {kind} takes exactly one media file")
        if kind == "reel" and kinds[0] != "video":
            errs.append("a reel needs a video file")
        if kind == "image" and kinds[0] != "image":
            errs.append("an image post needs an image (use type: reel for video)")
        for m, k in zip(media, kinds):
            if k == "image" and not m.split("?")[0].lower().endswith((".jpg", ".jpeg")):
                errs.append(f"{m}: Instagram's API only accepts JPEG images")
            if k == "unknown":
                errs.append(f"{m}: not an image or video")
            if not is_url(m) and not is_drive(m) and not m.startswith("yt:") and \
                    not (k == "video" and direct_upload(settings.accounts[t.account])):
                if not local_path(settings, m).exists():
                    errs.append(f"media file not found: {m}")
                if not settings.media_base_url:
                    errs.append("local media needs media_base_url set in config/accounts.yaml")
        caption = str(f.get("caption", ""))
        if kind == "story" and caption:
            errs.append("stories don't take a caption")
        if len(caption) > 2200:
            errs.append(f"caption is {len(caption)} characters; Instagram allows 2200")
        if caption.count("#") > 30:
            errs.append("Instagram allows at most 30 hashtags")
        return errs

    # -----------------------------------------------------------------------
    def _base(self, ctx):
        host = "graph.facebook.com" if facebook_login(ctx.account) else "graph.instagram.com"
        return f"https://{host}/{ctx.settings.instagram_api_version}"

    def _user_id(self, ctx, token) -> str:
        uid = ctx.secrets.get(f"{ctx.account.secret_prefix}_USER_ID", required=False)
        if uid:
            return uid
        if facebook_login(ctx.account):
            # A Page token: the Page's linked Instagram professional account
            j = http("GET", f"{self._base(ctx)}/me",
                     params={"fields": "instagram_business_account", "access_token": token}).json()
            iba = j.get("instagram_business_account") or {}
            if not iba.get("id"):
                raise PublishError("this token's Facebook Page has no linked Instagram professional "
                                   "account (use the Page token, and link Instagram to the Page)",
                                   retriable=False)
            return str(iba["id"])
        r = http("GET", f"{self._base(ctx)}/me", params={"fields": "user_id,username", "access_token": token})
        j = r.json()
        return str(j.get("user_id") or j["id"])

    def _container(self, ctx, uid, token, params) -> str:
        r = http("POST", f"{self._base(ctx)}/{uid}/media", data={**params, "access_token": token})
        return r.json()["id"]

    def _wait(self, ctx, cid, token, timeout=900):
        deadline = time.time() + timeout
        while True:
            r = http("GET", f"{self._base(ctx)}/{cid}",
                     params={"fields": "status_code,status", "access_token": token})
            j = r.json()
            code = j.get("status_code")
            if code in ("FINISHED", "PUBLISHED"):
                return
            if code in ("ERROR", "EXPIRED"):
                raise PublishError(f"Instagram couldn't process the media: {j.get('status', code)}",
                                   retriable=False)
            if time.time() > deadline:
                raise PublishError("Instagram took too long to process the media")
            time.sleep(10)

    def _upload(self, ctx, container_json, token, path):
        """Resumable upload of a local video to a container (Facebook Login only)."""
        cid = container_json["id"]
        uri = container_json.get("uri") or \
            f"https://rupload.facebook.com/ig-api-upload/{ctx.settings.instagram_api_version}/{cid}"
        size = os.path.getsize(path)
        ctx.log(f"    uploading {path.name} to Instagram ({size / 1e6:.1f} MB)")
        with open(path, "rb") as fh:
            r = http("POST", uri, data=fh.read(), timeout=600, headers={
                "Authorization": f"OAuth {token}", "offset": "0", "file_size": str(size)})
        if not r.json().get("success", True):
            raise PublishError(f"Instagram upload failed: {r.text[:300]}")
        return cid

    def _publish_upload_post(self, t, ctx):
        import time as _t
        f = t.fields
        key = ctx.secrets.get(f"{ctx.account.secret_prefix}_UPLOAD_POST_API_KEY", "UPLOAD_POST_API_KEY")
        user = ctx.account.options.get("upload_post_user")
        if not user:
            raise PublishError("set upload_post_user for this account in config/accounts.yaml "
                               "(the profile name you created on upload-post.com)", retriable=False)
        kind = infer_type(f)
        refs = media_list(f)
        if kind not in ("reel", "story") or kind_of(refs[0]) != "video":
            raise PublishError("the Upload-Post connection here posts videos (Reels/Stories) only",
                               retriable=False)
        path = local_path(ctx.settings, refs[0])
        if not path.exists():
            raise PublishError(f"video file not found: {refs[0]}")
        auth = {"Authorization": f"Apikey {key}"}
        data = {"user": str(user), "platform[]": "instagram", "async_upload": "true",
                "media_type": "STORIES" if kind == "story" else "REELS",
                "title": str(f.get("caption", ""))[:2200]}
        if kind == "reel":
            data["share_to_feed"] = "true" if f.get("share_to_feed", True) else "false"
        ctx.log(f"    sending {path.name} to Instagram via Upload-Post")
        with open(path, "rb") as fh:
            r = http("POST", f"{UPLOAD_POST}/upload", headers=auth, data=data, timeout=600,
                     files={"video": (path.name, fh, "video/mp4")}, retries=1)
        j = r.json()
        deadline = _t.time() + 900
        while True:
            res = _upload_post_result(j)
            if res is not None:
                ok, url, err = res
                if not ok:
                    raise PublishError(f"Upload-Post: {err}", retriable=False)
                return Result(str(j.get("request_id") or "upload-post"), url or "posted via Upload-Post")
            rid = j.get("request_id")
            if not rid:
                raise PublishError(f"Upload-Post gave an unexpected answer: {str(j)[:300]}")
            if _t.time() > deadline:
                raise PublishError("Upload-Post is still processing after 15 minutes; check its dashboard",
                                   retriable=False)  # it may still post: don't send it twice
            _t.sleep(15)
            j = {**http("GET", f"{UPLOAD_POST}/uploadposts/status", headers=auth,
                        params={"request_id": rid}).json(), "request_id": rid}

    def publish(self, t, ctx):
        if login_of(ctx.account) == "upload-post":
            return self._publish_upload_post(t, ctx)
        f = t.fields
        token = ctx.secrets.get(f"{ctx.account.secret_prefix}_ACCESS_TOKEN")
        uid = self._user_id(ctx, token)
        kind = infer_type(f)
        refs = media_list(f)
        if facebook_login(ctx.account) and kind in ("reel", "story") and kind_of(refs[0]) == "video" \
                and not is_url(refs[0]):
            return self._publish_uploaded(t, ctx, token, uid, kind, refs[0])
        urls = [public_url(ctx.settings, m, ctx.secrets) for m in refs]
        caption = str(f.get("caption", ""))
        extra = {}
        if f.get("is_ai_generated"):
            extra["is_ai_generated"] = "true"

        def media_params(url, child=False):
            if kind_of(url) == "video":
                p = {"media_type": "VIDEO" if child else "REELS", "video_url": url}
            else:
                p = {"image_url": url}
            if child:
                p["is_carousel_item"] = "true"
            return p

        if kind == "carousel":
            children = []
            for u in urls:
                cid = self._container(ctx, uid, token, media_params(u, child=True))
                children.append(cid)
            for cid in children:
                self._wait(ctx, cid, token)
            container = self._container(ctx, uid, token, {
                "media_type": "CAROUSEL", "children": ",".join(children), "caption": caption, **extra})
        elif kind == "story":
            p = media_params(urls[0])
            p["media_type"] = "STORIES"
            container = self._container(ctx, uid, token, p)
        else:
            p = {**media_params(urls[0]), "caption": caption, **extra}
            if kind == "reel":
                p["share_to_feed"] = "true" if f.get("share_to_feed", True) else "false"
                if f.get("cover"):
                    p["cover_url"] = public_url(ctx.settings, str(f["cover"]), ctx.secrets)
                if f.get("thumb_offset_ms") is not None:
                    p["thumb_offset"] = str(int(f["thumb_offset_ms"]))
            if f.get("alt_text") and kind == "image":
                p["alt_text"] = str(f["alt_text"])
            container = self._container(ctx, uid, token, p)

        return self._finish(ctx, uid, token, container)

    def _publish_uploaded(self, t, ctx, token, uid, kind, ref):
        f = t.fields
        path = local_path(ctx.settings, ref)
        if not path.exists():
            raise PublishError(f"video file not found: {ref}")
        p = {"media_type": "STORIES" if kind == "story" else "REELS", "upload_type": "resumable"}
        if kind == "reel":
            p["caption"] = str(f.get("caption", ""))
            p["share_to_feed"] = "true" if f.get("share_to_feed", True) else "false"
            if f.get("thumb_offset_ms") is not None:
                p["thumb_offset"] = str(int(f["thumb_offset_ms"]))
            if f.get("is_ai_generated"):
                p["is_ai_generated"] = "true"
        r = http("POST", f"{self._base(ctx)}/{uid}/media", data={**p, "access_token": token})
        container = self._upload(ctx, r.json(), token, path)
        return self._finish(ctx, uid, token, container)

    def _finish(self, ctx, uid, token, container):
        ctx.log("    waiting for Instagram to process the media")
        self._wait(ctx, container, token)
        r = http("POST", f"{self._base(ctx)}/{uid}/media_publish",
                 data={"creation_id": container, "access_token": token})
        mid = r.json()["id"]
        link = ""
        try:
            link = http("GET", f"{self._base(ctx)}/{mid}",
                        params={"fields": "permalink", "access_token": token}).json().get("permalink", "")
        except PublishError:
            pass
        return Result(mid, link or f"instagram media {mid}")
