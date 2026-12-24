"""Identity shared by scheduled PR reviews and the board-health Retry action."""

KEY_PREFIX = "pr-risk-gate-"
RETRY_SUFFIX = "-slot-retry"
INTRO_PREFIX = "An open non-agent pull request needs automated pre-merge disruption and risk review: "
CAPACITY = "capacity"
BLOCKED = "blocked"


def sibling_keys(scheduled_reviews: list) -> list[str]:
    """At most one key to check for each requested, blocked review."""
    keys = {
        key for _, key, _, _, status, _ in scheduled_reviews
        if status == BLOCKED and isinstance(key, str) and key.startswith(KEY_PREFIX)
    }
    return [
        key.removesuffix(RETRY_SUFFIX) if key.endswith(RETRY_SUFFIX) else key + RETRY_SUFFIX
        for key in keys
    ]


def coalesce_retries(ids: list[str], scheduled_reviews: list) -> list[str]:
    """One Retry target per verified pair, never adding an unrequested ID.

    The caller has checked the scheduled stamp and platform assignee. A
    matching title alone isn't enough: the first line binds the repository,
    PR, branch and full head, and the keys identify the two attempts. Keep
    the newer one even on a repeated press after it has already moved.
    """
    attempts = {
        key: (task_id, title, intro, status, kind)
        for task_id, key, title, intro, status, kind in scheduled_reviews
        if isinstance(key, str) and key.startswith(KEY_PREFIX)
        and isinstance(title, str) and title
        and isinstance(intro, str) and intro.startswith(INTRO_PREFIX)
    }
    skip = set()
    for key, (task_id, title, intro, status, kind) in attempts.items():
        retry = attempts.get(key + RETRY_SUFFIX)
        if not retry or kind != CAPACITY:
            continue
        retry_id, retry_title, retry_intro, _, _ = retry
        if (title, intro) != (retry_title, retry_intro):
            continue
        # If the original has itself moved, don't start its sibling either.
        skip.add(task_id if status == BLOCKED else retry_id)
    return [task_id for task_id in ids if task_id not in skip]
