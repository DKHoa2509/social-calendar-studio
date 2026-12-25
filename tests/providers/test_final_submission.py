"""What each provider reports when the call that makes a post live goes wrong.

Every provider ends in one request after which the post may exist. Losing its
answer must surface as ``PublishOutcomeUnknownError`` (the engine never
retries it); a refusal, or a failure before that request, must stay retryable.
"""

import socket
import threading

import httpx
import pytest

from providers import get_provider
from providers.exceptions import ProviderError, PublishOutcomeUnknownError, RateLimitError
from providers.types import PostType, PublishContent

IMG = ["https://cdn.example.com/a.jpg"]
VID = ["https://cdn.example.com/a.mp4"]
FILE = "<file>"

# platform, content kwargs, (method, URL ending) of the final request
CASES = {
    "facebook-text": ("facebook", {"text": "t", "extra": {"page_id": "p"}}, ("POST", "/p/feed")),
    "facebook-photo": ("facebook", {"media_urls": IMG, "post_type": PostType.IMAGE, "extra": {"page_id": "p"}}, ("POST", "/p/photos")),
    "facebook-multi": ("facebook", {"media_urls": IMG * 2, "post_type": PostType.IMAGE, "extra": {"page_id": "p"}}, ("POST", "/p/feed")),
    "facebook-video": ("facebook", {"media_urls": VID, "post_type": PostType.VIDEO, "extra": {"page_id": "p"}}, ("POST", "/p/videos")),
    "facebook-reel": ("facebook", {"media_urls": VID, "post_type": PostType.REEL, "extra": {"page_id": "p"}}, ("POST", "finish")),
    "linkedin-text": ("linkedin_personal", {"text": "t", "extra": {"author": "urn:li:person:1"}}, ("POST", "/rest/posts")),
    "linkedin-article": ("linkedin_personal", {"text": "t", "post_type": PostType.ARTICLE, "link_url": "https://e.com", "extra": {"author": "a"}}, ("POST", "/rest/posts")),
    "linkedin-poll": ("linkedin_personal", {"text": "t", "post_type": PostType.POLL, "extra": {"author": "a", "poll_options": ["a", "b"]}}, ("POST", "/rest/posts")),
    "linkedin-image": ("linkedin_personal", {"text": "t", "post_type": PostType.IMAGE, "media_files": [FILE], "extra": {"author": "a"}}, ("POST", "/rest/posts")),
    "linkedin-video": ("linkedin_personal", {"text": "t", "post_type": PostType.VIDEO, "media_files": [FILE], "extra": {"author": "a"}}, ("POST", "/rest/posts")),
    "pinterest-image": ("pinterest", {"media_urls": IMG, "post_type": PostType.PIN, "extra": {"board_id": "b"}}, ("POST", "/pins")),
    "pinterest-video": ("pinterest", {"media_files": [FILE], "post_type": PostType.PIN, "extra": {"board_id": "b", "is_video": True}}, ("POST", "/pins")),
    "bluesky": ("bluesky", {"text": "t"}, ("POST", "createRecord")),
    "devto": ("devto", {"title": "T", "text": "t", "post_type": PostType.ARTICLE}, ("POST", "/articles")),
    "google_business": ("google_business", {"text": "t"}, ("POST", "/localPosts")),
    "threads-text": ("threads", {"text": "t"}, ("POST", "threads_publish")),
    "threads-carousel": ("threads", {"media_urls": IMG * 2, "post_type": PostType.CAROUSEL}, ("POST", "threads_publish")),
    "instagram": ("instagram", {"media_urls": IMG, "post_type": PostType.IMAGE, "extra": {"ig_user_id": "i"}}, ("POST", "media_publish")),
    "instagram_login": ("instagram_login", {"media_urls": IMG, "post_type": PostType.IMAGE}, ("POST", "media_publish")),
    "youtube": ("youtube", {"title": "T", "media_files": [FILE], "post_type": PostType.VIDEO}, ("PUT", "/upload-session")),
    "tiktok-file": ("tiktok", {"media_files": [FILE], "post_type": PostType.VIDEO}, ("PUT", "/upload-session")),
    "tiktok-url": ("tiktok", {"media_urls": VID, "post_type": PostType.VIDEO}, ("POST", "/video/init/")),
}  # fmt: skip

UPLOAD = "https://upload.example.com/upload-session"
# One answer that satisfies every step before (and including) the final one.
ANSWER = {
    "id": "x1", "user_id": "u1", "did": "did:plc:1", "handle": "h", "uri": "at://x/y/z",
    "name": "accounts/1", "video_id": "v1", "upload_url": UPLOAD, "media_id": "m1",
    "accounts": [{"name": "accounts/1"}], "locations": [{"name": "locations/1"}],
    "status": "AVAILABLE", "status_code": "FINISHED",
    "value": {
        "uploadUrl": UPLOAD, "image": "urn:li:image:1", "video": "urn:li:video:1", "uploadToken": "",
        "uploadInstructions": [{"uploadUrl": UPLOAD, "firstByte": 0, "lastByte": 3}],
    },
    "data": {"upload_url": UPLOAD, "publish_id": "pub1"},
}  # fmt: skip


class _Transport(httpx.MockTransport):
    """MockTransport reads the whole body first; this can fail before that."""

    def __init__(self, handler, cut):
        super().__init__(handler)
        self.cut = cut

    def handle_request(self, request):
        if self.cut and self.cut(request):
            raise httpx.ReadError("connection reset")
        return super().handle_request(request)


@pytest.fixture
def publish(monkeypatch, tmp_path):
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"data")
    real_client = httpx.Client

    def run(case, final_answer, earlier_answer=None, cut_upload=False):
        """Publish ``case``; ``*_answer(request)`` returns a response or raises."""
        platform, kwargs, (method, ending) = CASES[case]
        kwargs = {**kwargs}
        if "media_files" in kwargs:
            kwargs["media_files"] = [str(media)]
        seen = []

        def cut(request):
            return cut_upload and request.method == method and str(request.url).endswith(ending)

        def handler(request):
            body = request.read().decode(errors="ignore")
            url = str(request.url).split("?")[0]
            is_final = request.method == method and (
                url.endswith(ending) or (ending == "finish" and "upload_phase=finish" in body)
            )
            if case == "facebook-multi" and url.endswith("/photos"):
                is_final = False
            if request.method == "DELETE":
                seen.append("delete")
                return httpx.Response(200, json={})
            seen.append("final" if is_final else "earlier")
            answer = final_answer if is_final else earlier_answer
            if answer is not None:
                return answer(request)
            payload = {**ANSWER, "status": "FINISHED"} if "threads" in url else ANSWER
            return httpx.Response(200, json=payload, headers={"Location": UPLOAD, "ETag": "e", "x-restli-id": "urn:1"})

        monkeypatch.setattr(httpx, "Client", lambda *a, **kw: real_client(transport=_Transport(handler, cut)))
        credentials = {"client_id": "id", "client_secret": "s", "app_id": "id", "app_secret": "s", "client_key": "id"}
        content = PublishContent(**kwargs)
        return get_provider(platform, credentials).publish_post("tok", content), seen

    return run


def _raises(exc):
    def answer(request):
        raise exc

    return answer


def _status(code, **kw):
    return lambda request: httpx.Response(code, **kw)


@pytest.mark.parametrize("case", CASES)
def test_the_matcher_finds_the_final_request(publish, case):
    result, seen = publish(case, None)
    assert seen.count("final") == 1
    assert result.platform_post_id


LOST_ANSWERS = pytest.mark.parametrize(
    "answer",
    [
        _raises(httpx.ReadTimeout("no answer")),
        _raises(httpx.RemoteProtocolError("disconnected")),
        _status(502, text="bad gateway"),
        _status(408, text="request timeout"),
    ],
    ids=["timeout", "disconnect", "5xx", "408"],
)


# TikTok's upload is the one whose outcome can be asked for afterwards.
@pytest.mark.parametrize("case", [c for c in CASES if c != "tiktok-file"])
@LOST_ANSWERS
def test_losing_the_final_answer_is_an_unknown_outcome(publish, case, answer):
    with pytest.raises(PublishOutcomeUnknownError) as info:
        publish(case, answer)
    assert info.value.retryable is False


@LOST_ANSWERS
def test_a_lost_tiktok_upload_answer_keeps_the_handle_to_poll(publish, answer):
    result, _ = publish("tiktok-file", answer)
    assert result.platform_post_id == "pub1"


@pytest.mark.parametrize("case", ["youtube", "tiktok-file"])
def test_an_upload_cut_off_midway_stays_retryable(publish, case):
    with pytest.raises(httpx.ReadError):
        publish(case, None, cut_upload=True)


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize(
    "answer",
    [
        _raises(httpx.ConnectError("refused")),
        _raises(httpx.ConnectTimeout("no route")),
        _raises(httpx.PoolTimeout("busy")),
        _raises(httpx.WriteTimeout("stalled")),
        _status(400, json={"error": {"message": "no"}}),
    ],
    ids=["refused", "connect-timeout", "pool", "write-timeout", "4xx"],
)
def test_a_post_that_was_certainly_not_created_stays_retryable(publish, case, answer):
    with pytest.raises((ProviderError, httpx.TransportError)) as info:
        publish(case, answer)
    assert not isinstance(info.value, PublishOutcomeUnknownError)
    assert getattr(info.value, "retryable", True)


@pytest.mark.parametrize("case", CASES)
def test_a_throttled_final_request_stays_a_rate_limit(publish, case):
    with pytest.raises(RateLimitError):
        publish(case, _status(429))
    with pytest.raises(RateLimitError):
        publish(case, _status(429, headers={"Retry-After": "Fri, 25 Dec 2026 10:00:00 GMT"}))


MULTI_STEP = [
    "facebook-multi", "facebook-reel", "linkedin-image", "linkedin-video", "pinterest-video", "bluesky",
    "google_business", "threads-text", "threads-carousel", "instagram", "instagram_login", "youtube", "tiktok-file",
]  # fmt: skip


@pytest.mark.parametrize("case", MULTI_STEP)
def test_a_timeout_before_the_final_request_stays_retryable(publish, case):
    with pytest.raises(httpx.ReadTimeout):
        publish(case, None, earlier_answer=_raises(httpx.ReadTimeout("slow")))


# LinkedIn answers in a header and TikTok's upload has no body to read.
@pytest.mark.parametrize("case", [c for c in CASES if not c.startswith("linkedin") and c != "tiktok-file"])
def test_an_unreadable_success_is_an_unknown_outcome(publish, case):
    with pytest.raises(PublishOutcomeUnknownError):
        publish(case, _status(200, text="<html>"))


def test_photos_of_a_possibly_live_post_are_not_deleted(publish, monkeypatch):
    from providers.facebook import FacebookProvider

    deleted = []
    monkeypatch.setattr(FacebookProvider, "_delete_staged_photos", lambda self, token, ids: deleted.append(ids))
    with pytest.raises(PublishOutcomeUnknownError):
        publish("facebook-multi", _raises(httpx.ReadTimeout("no answer")))
    assert deleted == []
    with pytest.raises(ProviderError):
        publish("facebook-multi", _status(400, json={"error": {"message": "no"}}))
    assert deleted == [["x1", "x1"]]


@pytest.mark.parametrize("case", ["facebook-text", "facebook-multi", "devto"])
def test_a_success_without_an_id_is_an_unknown_outcome(publish, case):
    with pytest.raises(PublishOutcomeUnknownError):
        publish(case, _status(200, json={}))


def test_a_real_connection_dropped_mid_upload_is_not_an_unknown_outcome(tmp_path):
    """Over a socket the broken write surfaces as a read error or disconnect."""
    media = tmp_path / "big.mp4"
    size = 16 * 1024 * 1024  # more than the socket buffers can swallow
    media.write_bytes(bytes(size))
    server = socket.create_server(("127.0.0.1", 0))

    def drop():
        connection, _ = server.accept()
        connection.recv(1024)
        connection.close()

    thread = threading.Thread(target=drop)
    thread.start()
    provider = get_provider("youtube", {"client_id": "id", "client_secret": "s"})
    try:
        with (
            pytest.raises(httpx.TransportError),
            open(media, "rb") as video,
            provider._final_submission(video, size),
        ):
            provider._request("PUT", f"http://127.0.0.1:{server.getsockname()[1]}/", data=video)
    finally:
        thread.join()
        server.close()
