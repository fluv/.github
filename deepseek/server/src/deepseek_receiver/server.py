"""GitHub webhook receiver with DeepSeek PR review handler.

v4: Migrates to dedicated deepseek-reviewer GitHub App (org-wide installation).
v3: Adds repo contents snapshot via git tree API (fluv/kube#268).
v2: Routes pull_request / issue_comment events to the DS pipeline.
v1: Smoke-test (HMAC verification, logging).

DS reviews post as GitHub PR reviews under deepseek-reviewer[bot]. The
DeepSeek API key is optional — pod starts normally without it but DS
reviews are skipped.
"""
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone

from aiohttp import web
import jwt
from prometheus_client import Counter, Histogram, generate_latest, CONTENT_TYPE_LATEST

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("webhook")

# --- Config ---

WEBHOOK_SECRET = os.environ["WEBHOOK_SECRET"].encode()
APP_ID = os.environ.get("GITHUB_APP_ID", "")
PRIVATE_KEY = os.environ.get("GITHUB_PRIVATE_KEY", "")
DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
BOT_LOGIN = os.environ.get("BOT_LOGIN", "deepseek-reviewer[bot]")
PROMPT_TEMPLATE_TTL = 3600  # seconds

DS_ENABLED = bool(APP_ID and PRIVATE_KEY and DEEPSEEK_API_KEY)
if not DS_ENABLED:
    log.warning("DS review disabled — GITHUB_APP_ID / GITHUB_PRIVATE_KEY / "
                "DEEPSEEK_API_KEY not all set")

# Peak-hour pricing windows (UTC): 01:00–03:59 and 06:00–09:59 (range upper bound exclusive).
# Push-triggered reviews are deferred during these windows to avoid 2× pricing.
# Re-check (review_requested) events are never deferred — that is the override path.
_PEAK_HOURS_UTC = frozenset(range(1, 4)) | frozenset(range(6, 10))
# First hour after each peak window — the drainer fires reviews at this transition.
_PEAK_WINDOW_END = {h: 4 for h in range(1, 4)}
_PEAK_WINDOW_END.update({h: 10 for h in range(6, 10)})


def _is_peak_hour() -> bool:
    return datetime.now(timezone.utc).hour in _PEAK_HOURS_UTC


def _next_window_end_hour() -> int:
    """UTC hour at which the current peak window ends (exclusive upper bound)."""
    return _PEAK_WINDOW_END.get(datetime.now(timezone.utc).hour, 0)


# Per-repo config — mirrors each repo's deepseek-review.yml inputs.
REPO_CONFIG = {
    "fluv/claude": {
        "label_deadlock": "vet:deadlock",
        "skip_prefixes": {"dot-claude/projects/"},
        "exclude_prefixes": {"projects/", "dot-claude/projects/"},
        "model_push": "deepseek-v4-flash",
        "model_recheck": "deepseek-v4-pro",
    },
    "fluv/kube": {
        "label_deadlock": "vet:deadlock",
        "skip_prefixes": set(),
        # Exclude the webhook receiver script itself — it contains DS template
        # placeholder strings that confuse DS's own prompt-building step.
        "exclude_prefixes": {"claude/webhook-receiver/"},
        "model_push": "deepseek-v4-flash",
        "model_recheck": "deepseek-v4-pro",
    },
}
DEFAULT_CONFIG = {
    "label_deadlock": "",
    "skip_prefixes": set(),
    "exclude_prefixes": set(),
    "model_push": "deepseek-v4-flash",
    "model_recheck": "deepseek-v4-pro",
}

# --- Metrics ---

webhook_events_total = Counter(
    "webhook_receiver_events_total",
    "Webhook events received",
    ["event", "action"],
)
reviews_posted_total = Counter(
    "webhook_receiver_reviews_posted_total",
    "DS reviews successfully posted",
    ["verdict"],
)
review_errors_total = Counter(
    "webhook_receiver_review_errors_total",
    "DS review pipeline errors",
    ["stage"],
)
webhook_to_comment_seconds = Histogram(
    "webhook_to_comment_seconds",
    "Seconds from webhook event receipt (post-HMAC) to review posted",
    buckets=[10, 20, 30, 45, 60, 90, 120, 180, 300],
)
repo_snapshot_errors_total = Counter(
    "webhook_receiver_repo_snapshot_errors_total",
    "Snapshot pipeline errors by stage",
    ["stage"],
)
reviews_deferred_total = Counter(
    "webhook_receiver_reviews_deferred_total",
    "DS reviews deferred due to peak-hour pricing",
)

# Strong reference set — prevents asyncio tasks from being GC'd mid-flight.
# Tasks remove themselves via add_done_callback(discard).
_background_tasks: set[asyncio.Task] = set()

# Dedup set for in-flight reviews. Rapid consecutive pushes to the same PR
# (e.g. force-amend followed by a fixup) would otherwise queue multiple
# full reviews. Only the first fires; subsequent synchronize events skip.
_in_flight_reviews: set[tuple[str, int]] = set()

# Reviews deferred during peak-hour windows. Maps (repo, pr_number) to
# (head_sha, base_ref, pr_author). Later pushes to the same PR replace
# the entry so the drainer always reviews the latest head.
_deferred_reviews: dict[tuple[str, int], tuple[str, str, str]] = {}

# --- HMAC ---

def _verify_sig(body: bytes, header: str) -> bool:
    if not header or not header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(WEBHOOK_SECRET, body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header)

# --- GitHub App auth ---

_gh_token: str = ""
_gh_token_expiry: float = 0.0
_installation_id: str = ""

def _make_jwt() -> str:
    now = int(time.time())
    return jwt.encode(
        {"iat": now - 60, "exp": now + 600, "iss": APP_ID},
        PRIVATE_KEY,
        algorithm="RS256",
    )

def _discover_installation_id() -> str:
    j = _make_jwt()
    req = urllib.request.Request("https://api.github.com/app/installations")
    req.add_header("Authorization", f"Bearer {j}")
    req.add_header("Accept", "application/vnd.github.v3+json")
    req.add_header("User-Agent", "zuzak-webhook-receiver/2.0")
    with urllib.request.urlopen(req, timeout=30) as resp:
        installations = json.load(resp)
    if not installations:
        raise RuntimeError("No installations found for this GitHub App")
    return str(installations[0]["id"])

def _get_gh_token() -> str:
    global _gh_token, _gh_token_expiry, _installation_id
    now = time.time()
    if _gh_token and now < _gh_token_expiry - 120:
        return _gh_token
    if not _installation_id:
        _installation_id = _discover_installation_id()
    j = _make_jwt()
    url = f"https://api.github.com/app/installations/{_installation_id}/access_tokens"
    req = urllib.request.Request(url, method="POST", data=b"{}")
    req.add_header("Authorization", f"Bearer {j}")
    req.add_header("Accept", "application/vnd.github.v3+json")
    req.add_header("User-Agent", "zuzak-webhook-receiver/2.0")
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.load(resp)
    _gh_token = data["token"]
    _gh_token_expiry = now + 3600
    return _gh_token

_GH_API = "https://api.github.com"


def _build_request(path: str, method: str = "GET",
                    body: bytes | None = None) -> urllib.request.Request:
    token = _get_gh_token()
    url = f"{_GH_API}{path}"
    req = urllib.request.Request(url, method=method, data=body)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github.v3+json")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "zuzak-webhook-receiver/2.0")
    return req


def _gh_response(path: str, method: str = "GET", body=None):
    data = json.dumps(body).encode() if body else None
    retries = 3 if method == "GET" else 1
    for attempt in range(retries):
        req = _build_request(path, method=method, body=data)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp), resp.headers.get("Link", "")
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == retries - 1:
                raise
            log.warning("_gh transient error %d path=%s attempt=%d — retrying", e.code, path, attempt + 1)
            time.sleep(2 ** attempt)
        except urllib.error.URLError as e:
            if attempt == retries - 1:
                raise
            log.warning("_gh network error path=%s attempt=%d: %s — retrying", path, attempt + 1, e)
            time.sleep(2 ** attempt)

def _gh(path: str, method: str = "GET", body=None):
    result, _ = _gh_response(path, method, body)
    return result


def _next_link(link_header: str) -> str | None:
    for part in link_header.split(","):
        segments = part.strip().split(";")
        if len(segments) >= 2 and 'rel="next"' in segments[1]:
            return segments[0].strip().strip("<>")
    return None

def _gh_paginated(path: str) -> list:
    sep = "&" if "?" in path else "?"
    url = f"{_GH_API}{path}{sep}per_page=100"
    results = []
    while url:
        page, link = _gh_response(url.removeprefix(_GH_API))
        results.extend(page)
        url = _next_link(link)
    return results

# --- Prompt template cache ---

_prompt_template: str = ""
_prompt_template_fetched_at: float = 0.0

def _get_prompt_template() -> str:
    global _prompt_template, _prompt_template_fetched_at
    now = time.time()
    if _prompt_template and now < _prompt_template_fetched_at + PROMPT_TEMPLATE_TTL:
        return _prompt_template
    data = _gh("/repos/fluv/.github/contents/deepseek/prompt-template.md")
    _prompt_template = base64.b64decode(data["content"]).decode()
    _prompt_template_fetched_at = now
    return _prompt_template

# --- DS pipeline helpers ---

def _get_patch(repo: str, base_ref: str, head_sha: str) -> str:
    token = _get_gh_token()
    url = f"https://api.github.com/repos/{repo}/compare/{base_ref}...{head_sha}"
    req = urllib.request.Request(url)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github.v3.diff")
    req.add_header("User-Agent", "zuzak-webhook-receiver/2.0")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", errors="replace")

def _get_repo_context(repo: str, head_sha: str) -> str:
    """Fetch .github/deepseek/*.md repo-specific context files."""
    try:
        items = _gh(f"/repos/{repo}/contents/.github/deepseek?ref={head_sha}")
        parts = []
        for item in sorted(items, key=lambda x: x["name"]):
            if item["name"].endswith(".md"):
                blob = _gh(f"/repos/{repo}/git/blobs/{item['sha']}")
                parts.append(base64.b64decode(blob["content"]).decode())
        return "\n".join(parts)
    except Exception:
        return ""

def _get_repo_snapshot(repo: str, head_sha: str, exclude_prefixes: set,
                       max_bytes: int = 400_000) -> str:
    """Fetch repo files at head_sha for the repo-contents prompt snapshot.
    400KB cap, paths sorted, file-header per entry, truncation note at end.
    Skips paths matching any exclude prefix."""
    try:
        tree = _gh(f"/repos/{repo}/git/trees/{head_sha}?recursive=1")
    except Exception as e:
        log.warning("repo snapshot tree fetch failed repo=%s: %s", repo, e)
        repo_snapshot_errors_total.labels(stage="tree").inc()
        return "_(repository snapshot unavailable)_"

    chunks = []
    total = 0
    truncated = False
    for item in sorted(tree.get("tree", []), key=lambda x: x["path"]):
        if item.get("type") != "blob":
            continue
        path = item["path"]
        if any(path.startswith(p) for p in exclude_prefixes):
            continue
        try:
            blob = _gh(f"/repos/{repo}/git/blobs/{item['sha']}")
        except Exception:
            repo_snapshot_errors_total.labels(stage="blob").inc()
            continue
        try:
            if blob.get("encoding") == "base64":
                content = base64.b64decode(blob["content"]).decode("utf-8", errors="replace")
            else:
                content = blob.get("content", "")
        except Exception:
            repo_snapshot_errors_total.labels(stage="decode").inc()
            continue
        chunk = f"=== {path} ===\n{content}\n"
        if total + len(chunk) > max_bytes:
            truncated = True
            break
        chunks.append(chunk)
        total += len(chunk)
    if truncated:
        chunks.append(f"\n_(remaining files truncated at {max_bytes} bytes)_\n")
    return "".join(chunks)

def _get_prior_thread(repo: str, pr_number: int) -> str:
    repo_path = f"/repos/{repo}"
    pull_path = f"{repo_path}/pulls/{pr_number}"
    entries = []

    def add_entry(kind, item, timestamp, **metadata):
        entries.append({
            "kind": kind,
            "id": item["id"],
            "author": (item.get("user") or {}).get("login"),
            "timestamp": timestamp,
            **metadata,
            "body": item.get("body"),
        })

    for review in _gh_paginated(f"{pull_path}/reviews"):
        submitted_at = review.get("submitted_at")
        if not submitted_at or review["state"] == "PENDING":
            continue
        add_entry("review", review, submitted_at, state=review["state"], commit=review["commit_id"])

    for comment in _gh_paginated(f"{pull_path}/comments"):
        add_entry(
            "inline_comment", comment, comment["created_at"],
            review_id=comment["pull_request_review_id"],
            in_reply_to_id=comment.get("in_reply_to_id"),
            path=comment["path"],
            line=comment.get("line"),
            original_line=comment.get("original_line"),
        )

    for comment in _gh_paginated(f"{repo_path}/issues/{pr_number}/comments"):
        add_entry("conversation_comment", comment, comment["created_at"])

    entries.sort(key=lambda entry: entry["timestamp"])
    return json.dumps({"reviewer_login": BOT_LOGIN, "entries": entries}, ensure_ascii=False)

def _get_pr_labels(repo: str, pr_number: int) -> str:
    pr = _gh(f"/repos/{repo}/pulls/{pr_number}")
    labels = [lb["name"] for lb in pr.get("labels", [])]
    return ", ".join(labels) if labels else "(none)"

def _dismiss_changes_requested(repo: str, pr_number: int) -> None:
    reviews = _gh_paginated(f"/repos/{repo}/pulls/{pr_number}/reviews")
    for r in reviews:
        if r["user"]["login"] == BOT_LOGIN and r["state"] == "CHANGES_REQUESTED":
            try:
                _gh(
                    f"/repos/{repo}/pulls/{pr_number}/reviews/{r['id']}/dismissals",
                    method="PUT",
                    body={"message": "DS posted a clean verdict — dismissing prior CHANGES_REQUESTED"},
                )
            except Exception as e:
                log.warning("dismiss_changes_requested failed review=%s: %s", r["id"], e)

def _apply_label(repo: str, pr_number: int, label: str) -> None:
    if not label:
        return
    try:
        _gh(f"/repos/{repo}/labels", method="POST", body={
            "name": label, "color": "B60205",
            "description": "DS/author impasse",
        })
    except urllib.error.HTTPError as e:
        if e.code != 422:  # 422 = label already exists; anything else is unexpected
            log.warning("create label %r failed: %s", label, e)
    except Exception as e:
        log.warning("create label %r failed: %s", label, e)
    try:
        _gh(f"/repos/{repo}/issues/{pr_number}/labels",
            method="POST", body={"labels": [label]})
    except Exception as e:
        log.warning("apply label %r to pr=%d failed: %s", label, pr_number, e)

def _post_deferral_comment(repo: str, pr_number: int, end_hour: int) -> None:
    body = (
        f"DS review deferred until {end_hour:02d}:00 UTC — DeepSeek peak-hour pricing "
        f"is active and push-triggered reviews are paused until the window ends. "
        f"The review will run automatically at that point. "
        f"To override now, request a review from `{BOT_LOGIN}` directly."
    )
    try:
        _gh(f"/repos/{repo}/issues/{pr_number}/comments", method="POST", body={"body": body})
    except Exception as e:
        log.warning("post deferral comment failed pr=%d: %s", pr_number, e)


def _call_deepseek(prompt: str, model: str) -> dict:
    payload = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
    }).encode()
    req = urllib.request.Request(
        "https://api.deepseek.com/chat/completions",
        method="POST",
        data=payload,
    )
    req.add_header("Authorization", f"Bearer {DEEPSEEK_API_KEY}")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "zuzak-webhook-receiver/2.0")
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.load(resp)


INLINE_FINDING_INSTRUCTIONS = """## Inline findings

Use the review format below. Give each new actionable finding with a precise location in
the supplied diff its own inline block outside `<details>` and before the final verdict
marker. Keep unanchored findings in `<details>`. When rechecking an existing inline finding,
refer to its original ID without opening a duplicate thread.

```markdown
<!-- INLINE {"path":"path/from/repository/root.py","line":42,"side":"RIGHT"} -->
**D1a — Short finding title**

Explain the failure, cite the evidence, and describe what would address it.
<!-- END INLINE -->
```

Use the 1-based line number in the file. In a hunk headed `@@ -a,b +c,d @@`, start at
`c` for the new file (`RIGHT`) and count context and added lines. Start at `a` for the
old file (`LEFT`) and count context and removed lines. Use `LEFT` for a removed line.
Keep the full finding inside its block and use its ID when referring to it in the summary.
"""

_INLINE_FINDING = re.compile(
    r"^[ \t]*<!--[ \t]+INLINE[ \t]+([^\r\n]*?)[ \t]*-->[ \t]*\r?\n"
    r"(.*?)\r?\n[ \t]*<!--[ \t]+END INLINE[ \t]*-->[ \t]*\r?$",
    re.MULTILINE | re.DOTALL,
)


def _inline_findings(body: str) -> tuple[str, str, list[dict]]:
    comments = []

    def move_finding(match):
        finding = match[2].strip()
        try:
            anchor = json.loads(match[1])
        except ValueError:
            return finding
        if not isinstance(anchor, dict):
            return finding
        path, line, side = anchor.get("path"), anchor.get("line"), anchor.get("side")
        if not finding or not isinstance(path, str) or not path.strip():
            return finding
        if not isinstance(side, str) or type(line) is not int or line < 1:
            return finding
        side = side.strip().upper()
        if side not in ("LEFT", "RIGHT"):
            return finding
        comments.append({"path": path, "line": line, "side": side, "body": finding})
        return ""

    review_body = _INLINE_FINDING.sub(move_finding, body)
    fallback_body = _INLINE_FINDING.sub(lambda match: match[2].strip(), body)
    return review_body, fallback_body, comments

# --- Review pipeline ---

def _review_pr(repo: str, pr_number: int, head_sha: str, base_ref: str,
               is_recheck: bool, cfg: dict, pr_author: str = "",
               start: float = 0.0) -> None:
    if not start:
        start = time.monotonic()
    log.info("ds_review repo=%s pr=%d head=%.8s recheck=%s author=%s",
             repo, pr_number, head_sha, is_recheck, pr_author)

    try:
        patch = _get_patch(repo, base_ref, head_sha)
    except Exception as e:
        log.error("patch fetch failed pr=%d: %s", pr_number, e)
        review_errors_total.labels(stage="patch").inc()
        return

    if not patch:
        log.info("empty patch pr=%d — skip", pr_number)
        return
    if len(patch) > 200_000:
        log.info("patch too large %d bytes pr=%d — skip", len(patch), pr_number)
        return

    skip_pfx = cfg.get("skip_prefixes", set())
    if skip_pfx:
        changed = [ln[6:] for ln in patch.splitlines() if ln.startswith("+++ b/")]
        if any(any(p.startswith(pfx) for pfx in skip_pfx) for p in changed):
            log.info("skip_prefix match pr=%d", pr_number)
            return

    try:
        repo_context = _get_repo_context(repo, head_sha)
    except Exception:
        repo_context = ""
    try:
        prior_thread = _get_prior_thread(repo, pr_number)
    except Exception as e:
        log.error("review history fetch failed repo=%s pr=%d: %s", repo, pr_number, e)
        review_errors_total.labels(stage="history").inc()
        return
    try:
        labels = _get_pr_labels(repo, pr_number)
    except Exception:
        labels = "(unavailable)"

    try:
        repo_contents = _get_repo_snapshot(
            repo, head_sha, cfg.get("exclude_prefixes", set())
        )
    except Exception as e:
        log.warning("repo snapshot failed pr=%d: %s", pr_number, e)
        repo_contents = "_(repository snapshot unavailable)_"

    trigger = "recheck" if is_recheck else "first-or-push"
    model_key = "model_recheck" if is_recheck else "model_push"
    model = cfg.get(model_key, "deepseek-v4-flash")

    try:
        template = _get_prompt_template()
    except Exception as e:
        log.error("prompt template fetch failed pr=%d: %s", pr_number, e)
        review_errors_total.labels(stage="template").inc()
        return

    values = {
        "REPO_CONTEXT": repo_context,
        "TRIGGER": trigger,
        "PR_LABELS": labels,
        "PRIOR_REVIEW_THREAD": prior_thread,
        "REPO_CONTENTS": repo_contents,
        "PATCH": patch,
    }
    prompt = re.sub(r"\{\{([A-Z_]+)\}\}", lambda match: values.get(match[1], match[0]), template)
    prompt = f"{INLINE_FINDING_INSTRUCTIONS}\n{prompt}"

    log.info("calling deepseek model=%s prompt_len=%d pr=%d", model, len(prompt), pr_number)
    try:
        response = _call_deepseek(prompt, model)
    except Exception as e:
        log.error("deepseek call failed pr=%d: %s", pr_number, e)
        review_errors_total.labels(stage="deepseek").inc()
        return

    if "error" in response:
        log.error("deepseek error pr=%d: %s", pr_number, response.get("error"))
        review_errors_total.labels(stage="deepseek").inc()
        return

    choice = response["choices"][0]
    body = choice["message"].get("content")
    actual_model = response.get("model", model)

    # Parse verdict marker from DS response before appending attribution footer;
    # parsing after would always match the footer line instead.
    last_line = body.strip().split("\n")[-1] if isinstance(body, str) else ""
    impasse = last_line == "<!-- IMPASSE -->"
    request_changes = last_line == "<!-- REQUEST CHANGES -->"
    approve = last_line == "<!-- APPROVE -->"
    if not (impasse or request_changes or approve):
        log.error("no valid review verdict repo=%s pr=%d head=%.8s model=%s finish_reason=%s",
                  repo, pr_number, head_sha, actual_model, choice.get("finish_reason"))
        review_errors_total.labels(stage="missing_marker").inc()
        return

    body += (
        f"\n\n_Reviewed by {actual_model} against "
        f"https://github.com/{repo}/compare/{base_ref}...{head_sha}"
        f" with prior review thread as continuity_"
    )

    if approve:
        _dismiss_changes_requested(repo, pr_number)

    verdict = "impasse" if impasse else "request_changes" if request_changes else "approve"

    review_path = f"/repos/{repo}/pulls/{pr_number}/reviews"
    event = {"request_changes": "REQUEST_CHANGES", "approve": "APPROVE"}.get(verdict, "COMMENT")
    review_body, fallback_body, comments = _inline_findings(body)
    review = {"commit_id": head_sha, "body": review_body, "event": event}
    inline_count = 0
    try:
        if impasse:
            _apply_label(repo, pr_number, cfg.get("label_deadlock", ""))
        if comments:
            try:
                _gh(review_path, method="POST", body={**review, "comments": comments})
                inline_count = len(comments)
            except urllib.error.HTTPError as e:
                if e.code != 422:
                    raise
                log.warning("GitHub rejected %d inline findings repo=%s pr=%d head=%.8s; using review body",
                            len(comments), repo, pr_number, head_sha)
                _gh(review_path, method="POST", body={**review, "body": fallback_body})
        else:
            _gh(review_path, method="POST", body=review)
    except Exception as e:
        log.error("post review failed pr=%d verdict=%s: %s", pr_number, verdict, e)
        review_errors_total.labels(stage="post").inc()
        return

    elapsed = time.monotonic() - start
    webhook_to_comment_seconds.observe(elapsed)
    reviews_posted_total.labels(verdict=verdict).inc()
    log.info("review posted pr=%d verdict=%s model=%s inline=%d elapsed=%.1fs",
             pr_number, verdict, actual_model, inline_count, elapsed)

# --- Deferred review drainer ---

async def _deferred_review_drainer() -> None:
    """Background task: fires deferred reviews once peak-hour windows end.

    Polls every 60 s. When no longer in a peak window, drains _deferred_reviews
    and starts a review task per entry. The entry always holds the latest head_sha
    — if a PR received multiple pushes during the window, only the most recent
    head is reviewed.
    """
    while True:
        await asyncio.sleep(60)
        if not _deferred_reviews or _is_peak_hour():
            continue
        log.info("peak window ended — draining %d deferred review(s)", len(_deferred_reviews))
        for review_key, (head_sha, base_ref, pr_author) in list(_deferred_reviews.items()):
            repo, pr_number = review_key
            _deferred_reviews.pop(review_key, None)
            if review_key in _in_flight_reviews:
                log.info("deferred review %s#%d already in flight — skip", repo, pr_number)
                continue
            cfg = REPO_CONFIG.get(repo, DEFAULT_CONFIG)
            _in_flight_reviews.add(review_key)
            event_start = time.monotonic()
            task = asyncio.create_task(asyncio.to_thread(
                _review_pr,
                repo, pr_number, head_sha, base_ref,
                False, cfg, pr_author, event_start,
            ))
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)
            task.add_done_callback(lambda t, k=review_key: _in_flight_reviews.discard(k))
            task.add_done_callback(
                lambda t: log.error("deferred review task raised: %s", t.exception())
                if t.exception() else None
            )
            log.info("deferred review started %s#%d head=%.8s", repo, pr_number, head_sha)


async def _start_drainer(app: web.Application) -> None:
    task = asyncio.create_task(_deferred_review_drainer())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


# --- HTTP handlers ---

async def github_handler(request: web.Request) -> web.Response:
    body = await request.read()
    sig = request.headers.get("X-Hub-Signature-256", "")
    if not _verify_sig(body, sig):
        log.warning("hmac_fail remote=%s", request.remote)
        return web.Response(status=401)

    event = request.headers.get("X-GitHub-Event", "unknown")
    delivery = request.headers.get("X-GitHub-Delivery", "")
    payload = json.loads(body)
    repo = payload.get("repository", {}).get("full_name", "?")
    action = payload.get("action", "")

    log.info(
        "event=%s action=%s repo=%s delivery=%s received_at=%s",
        event, action, repo, delivery,
        datetime.now(timezone.utc).isoformat(),
    )
    webhook_events_total.labels(event=event, action=action).inc()

    if DS_ENABLED:
        cfg = REPO_CONFIG.get(repo, DEFAULT_CONFIG)

        if event == "pull_request" and action in ("opened", "synchronize", "reopened"):
            pr = payload["pull_request"]
            review_key = (repo, pr["number"])
            if review_key in _in_flight_reviews:
                log.info("skip review %s#%d — already in flight", repo, pr["number"])
                return web.Response(status=204)
            if _is_peak_hour():
                reviews_deferred_total.inc()
                end_hour = _next_window_end_hour()
                is_new_deferral = review_key not in _deferred_reviews
                _deferred_reviews[review_key] = (
                    pr["head"]["sha"], pr["base"]["ref"], pr["user"]["login"]
                )
                log.info("deferred review %s#%d — peak-hour pricing, window ends %02d:00 UTC",
                         repo, pr["number"], end_hour)
                if is_new_deferral:
                    _t = asyncio.create_task(asyncio.to_thread(
                        _post_deferral_comment, repo, pr["number"], end_hour
                    ))
                    _background_tasks.add(_t)
                    _t.add_done_callback(_background_tasks.discard)
                return web.Response(status=204)
            _in_flight_reviews.add(review_key)
            event_start = time.monotonic()
            task = asyncio.create_task(asyncio.to_thread(
                _review_pr,
                repo, pr["number"], pr["head"]["sha"], pr["base"]["ref"],
                False, cfg,
                pr["user"]["login"],
                event_start,
            ))
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)
            task.add_done_callback(lambda t, k=review_key: _in_flight_reviews.discard(k))
            task.add_done_callback(
                lambda t: log.error("review task raised: %s", t.exception())
                if t.exception() else None
            )

        elif (event == "pull_request" and action == "review_requested"
              and payload.get("requested_reviewer", {}).get("login") == BOT_LOGIN):
            pr = payload["pull_request"]
            event_start = time.monotonic()
            task = asyncio.create_task(asyncio.to_thread(
                _review_pr,
                repo, pr["number"], pr["head"]["sha"], pr["base"]["ref"],
                True, cfg,
                pr["user"]["login"],
                event_start,
            ))
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)
            task.add_done_callback(
                lambda t: log.error("review task raised: %s", t.exception())
                if t.exception() else None
            )

    return web.Response(status=204)

async def metrics_handler(request: web.Request) -> web.Response:
    return web.Response(
        body=generate_latest(),
        headers={"Content-Type": CONTENT_TYPE_LATEST},
    )

async def healthz(request: web.Request) -> web.Response:
    return web.Response(text="ok")

def main() -> None:
    app = web.Application()
    app.on_startup.append(_start_drainer)
    app.router.add_post("/github/deepseek", github_handler)
    app.router.add_get("/metrics", metrics_handler)
    app.router.add_get("/healthz", healthz)
    web.run_app(app, host="0.0.0.0", port=8080, access_log=None)

if __name__ == "__main__":
    main()
