"""Confirm engagement writes by X's answer to the page's own request.

X changes a button before its server answers, so the look of a button proves
nothing: a cancelled repost request still looked like a repost. Each write
here is armed right before the click and then judged by the matching GraphQL
mutation or REST follow request. Request and answer bodies are only parsed,
never logged or copied into errors.
"""
import asyncio
import json
import re
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlsplit

from .errors import BrowserActionError, BrowserBlocked

_HOSTS = frozenset({"x.com", "api.x.com"})
_GRAPHQL = re.compile(r"^(?:/i/api)?/graphql/[^/]+/([A-Za-z0-9_]+)$")
_FRIENDSHIP = re.compile(r"^(?:/i/api)?/1\.1/friendships/(create|destroy)\.json$")
# Write name (the data-testid of the clicked control) -> GraphQL operations and the older id variable.
# The new web client (scripts read in December 2026) posts to api.x.com/graphql/<id>/<operation>
# and names the variable "tweetId"; the other names and variables are the older client's.
_MUTATIONS = {
    "like": (("FavoriteTweet",), "tweet_id"),
    "unlike": (("likeButtonControlUnfavoriteMutation", "UnfavoriteTweet"), "tweet_id"),
    "retweet": (("CreateRetweet", "useRetweetMutation"), "tweet_id"),
    "unretweet": (("retweetButtonUnretweetMutation", "DeleteRetweet"), "source_tweet_id"),
    "bookmark": (("BookmarkAdd", "CreateBookmark"), "tweet_id"),
    "removeBookmark": (("BookmarkDelete", "DeleteBookmark"), "tweet_id"),
}
_FRIENDSHIPS = {"follow": "create", "unfollow": "destroy"}
# X error codes which say that the account itself must stop.
_BLOCKING_CODES = {64: "account_suspended", 88: "rate_limited", 226: "challenge",
                   326: "account_locked", 344: "rate_limited"}
_BLOCKING_STATUSES = {401: "login_required", 429: "rate_limited"}
# How long a failed button check still waits for a refusal that explains it.
_REFUSAL_GRACE_SECONDS = 1
# Answers after which X's client renews a token or a signature and sends the same request again.
_CSRF_CODE = 353
_SESSION_BINDING = ("x-tfe-auth-result-code", "3071")

_OK, _UNKNOWN, _SKIP = "ok", "unknown", "skip"  # "skip": a later answer decides.


def follow_user_id(testid):
    """The account id which the old layout keeps in "<id>-follow" and "<id>-unfollow"."""
    found = re.fullmatch(r"([0-9]+)-(?:un)?follow", testid or "")
    return found[1] if found else None


class _Watch:
    """The requests of one write, seen from the moment it is armed."""

    def __init__(self, page, write, *, tweet_id=None, handle=None, user_id=None):
        self.page = page
        self.write = write
        self.tweet_id = tweet_id
        self.handle = handle
        self.user_id = user_id
        self.sent = False
        self._requests = set()
        self._events = asyncio.Queue()
        self._listeners = (("request", self._on_request), ("response", self._on_response),
                           ("requestfailed", self._on_failure))

    def __enter__(self):
        for event, listener in self._listeners:
            self.page.on(event, listener)
        return self

    def __exit__(self, *_):
        for event, listener in self._listeners:
            self.page.remove_listener(event, listener)

    def _matches(self, request):
        url = urlsplit(request.url)
        if request.method != "POST" or url.scheme != "https" or url.hostname not in _HOSTS:
            return False
        if self.write in _MUTATIONS:
            operations, older_field = _MUTATIONS[self.write]
            found = _GRAPHQL.match(url.path)
            if not found or found[1] not in operations:
                return False
            variables = json.loads(request.post_data)["variables"]
            return str(variables.get("tweetId", variables.get(older_field))) == self.tweet_id
        found = _FRIENDSHIP.match(url.path)
        if not found or found[1] != _FRIENDSHIPS[self.write]:
            return False
        form = parse_qs(request.post_data or "")
        return all(value is None or name not in form or form[name][0].lower() == value.lower()
                   for name, value in (("user_id", self.user_id), ("screen_name", self.handle)))

    def _on_request(self, request):
        try:
            matches = self._matches(request)
        except Exception:
            return  # An unreadable request cannot prove that it is about this target.
        if matches:
            self.sent = True
            self._requests.add(request)

    def _on_response(self, response):
        if response.request in self._requests:
            self._events.put_nowait(response)

    def _on_failure(self, request):
        if request in self._requests:
            self._events.put_nowait(None)

    async def _judge(self, response):
        status = response.status
        name, value = _SESSION_BINDING
        if status in (401, 403) and response.headers.get(name) == value:
            return _SKIP
        try:
            body = json.loads(await response.text())
        except Exception:
            body = None
        errors = body.get("errors") if isinstance(body, dict) else None
        codes = []
        for error in errors if isinstance(errors, list) else []:
            code = error.get("code") if isinstance(error, dict) else None
            if isinstance(code, int):
                codes.append(code)
        if status == 403 and _CSRF_CODE in codes:
            return _SKIP
        if status in _BLOCKING_STATUSES:
            raise BrowserBlocked(_BLOCKING_STATUSES[status])
        for code in codes:
            if code in _BLOCKING_CODES:
                raise BrowserBlocked(_BLOCKING_CODES[code])
        data = body.get("data") if isinstance(body, dict) else None
        applied = isinstance(data, dict) and any(value is not None for value in data.values())
        refused = 400 <= status < 500 and status != 408
        if errors or refused:
            if applied:
                return _UNKNOWN  # Errors beside a result: neither a refusal nor a clean success.
            said = ", code " + ", ".join(map(str, codes)) if codes else ""
            raise BrowserActionError("rejected_by_x", detail=f"X refused the request (HTTP {status}{said}).")
        if not 200 <= status < 300 or not isinstance(body, dict):
            return _UNKNOWN
        if self.write in _MUTATIONS:
            return _OK if applied else _UNKNOWN
        name = body.get("screen_name")
        if not isinstance(name, str):
            return _UNKNOWN
        return _OK if name.lower() == self.handle.lower() else _SKIP

    async def _outcome(self):
        while True:
            response = await self._events.get()
            if response is None:
                return _UNKNOWN
            outcome = await self._judge(response)
            if outcome != _SKIP:
                return outcome

    async def outcome(self, seconds):
        """True when X confirmed; raises when it refused; False when nothing decides."""
        try:
            return await asyncio.wait_for(self._outcome(), seconds) == _OK
        except asyncio.TimeoutError:
            return False


class ServerConfirmationMixin:
    confirm_by_response = True

    @asynccontextmanager
    async def _server_confirmation(self, write, **target):
        """Wrap one click: X's answer to its request decides the outcome.

        Yields True when the button has to prove the write instead, which is
        only so with confirmation by response switched off. X redraws the page
        after a write, so the answer never depends on finding the target again:
        it was verified before the click. Nothing is clicked again.
        """
        if not self.confirm_by_response:
            yield True
            return
        with _Watch(self.page, write, **target) as watch:
            failure = None
            try:
                yield False
            except BrowserBlocked:
                raise
            except Exception as error:
                failure = error
            # Without a request after a failed check there is little to wait for.
            wait = (self.action_confirmation_timeout_ms / 1000
                    if failure is None or watch.sent else _REFUSAL_GRACE_SECONDS)
            if not await watch.outcome(wait):
                detail = (
                    "The request was sent, but X gave no answer which confirms it. Check on X before any retry."
                    if watch.sent else
                    "No request for this target was seen, so nothing is confirmed. Check on X before any retry.")
                if failure is None:
                    raise BrowserActionError("outcome_unknown", detail=detail)
                if isinstance(failure, BrowserActionError) and not failure.detail:
                    failure.detail = detail
                raise failure
        await self.check_blocked()
