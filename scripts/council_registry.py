"""Quota resource registry for chairman selection (standard library only, pure functions).

Turns quota probe snapshots and bounded usage history into the reading shape expected by
`council_session.assess`:
    {"auth": "ok" | "expired",
     "pools": [{"id", "used", "resets_at", "confidence", "last_reset", "observed_at"}]}

`last_reset` is the time before which the pool's history no longer counts: the latest elapsed reset, or the
observation time of a stale snapshot that proves usage dropped. `remember` prunes by it.

`observed_at` is when a measured pool or reset/stale-bound evidence was observed, and None for untimestamped
or history-only pools. `remember` stores measured points by `observed_at`, so history is ordered by observation
and not by when a reading happened to be remembered.

History is a list of usage points `{"id", "at", "used", "resets_at"}`, plus optional per-pool entries:
- `{"id", "at", "bound", "resets_at"}` for accepted stale usage bounds (never used for rate projection),
- `{"id", "last_reset"}` for the latest elapsed/drop cutoff, and
- `{"id", "last_observed_at"}` when the latest accepted observation is newer than surviving points/cutoffs.

Pool IDs are `<account>/<bucket id>/<duration_minutes>` with "%" and "/" in the account escaped as "%25" and
"%2F"; use the IDs `reading` returns instead of building them from a raw account.

Callers must pass snapshots from Council's probes, whose bucket IDs are treated as public names.
"""
from __future__ import annotations

import math
import re
import time

FRESH_SECONDS = 15 * 60.0
MAX_HISTORY_AGE_SECONDS = 8 * 24 * 60 * 60.0
MIN_SPACING_SECONDS = 60.0
MIN_RATE_SPAN_SECONDS = 5 * 60.0
MAX_POINTS_PER_POOL = 128
RATE_LIMIT_SUFFIX = "/rate-limit/0"

_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,127}")
_EXPIRED_AUTH_REASONS = frozenset({"signed_out", "credential_rejected", "user_reported"})
_CONF_RANK = {"unknown": 0, "estimated": 1, "measured": 2}


def _finite(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        num = float(value)
    except OverflowError:
        return None
    return num if math.isfinite(num) else None


def _require_now(now: float | None) -> float:
    now_ts = time.time() if now is None else _finite(now)
    if now_ts is None or now_ts < 0:
        raise ValueError("now must be a finite non-negative timestamp")
    return now_ts


def _bucket_matches(bucket: dict, model_key: str | None) -> bool:
    scope = bucket.get("scope")
    if scope == "account":
        return True
    if scope not in ("group", "model") or not model_key:
        return False
    models = bucket.get("models")
    return isinstance(models, list) and any(
        isinstance(item, str) and item.strip().casefold() == model_key for item in models
    )


def _auth_state(snapshot: object) -> str:
    """Return 'expired' only on positive evidence of credential expiry."""
    if not isinstance(snapshot, dict):
        return "ok"
    auth = snapshot.get("auth")
    if isinstance(auth, dict):
        state, reason = auth.get("state"), auth.get("reason_code")
        if isinstance(reason, str) and reason in _EXPIRED_AUTH_REASONS and state in (None, "expired"):
            return "expired"
        if state == "expired" and reason is None:
            return "expired"
        return "ok"
    if auth == "expired":
        return "expired"
    if auth is None and snapshot.get("status") == "auth":
        return "expired"
    return "ok"


def _latest_reset(points: list[dict]) -> float | None:
    return next((p["resets_at"] for p in reversed(points) if p["resets_at"] is not None), None)


def _is_reset(prev: dict, curr: dict, prev_reset: float | None = None) -> bool:
    if curr["at"] > prev["at"] and curr["used"] < prev["used"]:
        return True
    reset = prev["resets_at"] if prev["resets_at"] is not None else prev_reset
    return reset is not None and reset <= curr["at"]


def _pool_rank(pool: dict) -> tuple:
    used, resets = pool["used"], pool["resets_at"]
    return (
        used is not None,
        used if used is not None else -1.0,
        resets is not None,
        resets if resets is not None else -1.0,
        _CONF_RANK.get(pool["confidence"], 0),
    )


def _trim_points(pts: list[dict], now_ts: float) -> list[dict]:
    if len(pts) <= MAX_POINTS_PER_POOL:
        return pts
    kept = pts[-MAX_POINTS_PER_POOL:]
    if _latest_reset(kept) is None:
        carried = _latest_reset(pts[:-MAX_POINTS_PER_POOL])
        if carried is not None and carried > now_ts:
            kept[-1] = dict(kept[-1], resets_at=carried)
    return kept


def _insert_point(pts: list[dict], new_pt: dict) -> tuple[list[dict], float | None]:
    """Place a measured point by its observation time, returning (points, reset_cutoff)."""
    if not pts:
        return [new_pt], None
    if _is_reset(pts[-1], new_pt, _latest_reset(pts)):
        return [new_pt], new_pt["at"]
    last = pts[-1]
    # A replacement that omits the reset time keeps the known future reset of the point it replaces.
    replacement = new_pt if new_pt["resets_at"] is not None else dict(new_pt, resets_at=last["resets_at"])
    if len(pts) >= 2 and last["at"] - pts[-2]["at"] < MIN_SPACING_SECONDS:
        return [*pts[:-1], replacement], None
    return [*pts, new_pt], None


def _apply_reset_cutoffs(
    grouped: dict[str, list[dict]],
    extra_resets: list[tuple[str, object]] | tuple[tuple[str, object], ...],
    now_ts: float,
) -> tuple[dict[str, list[dict]], dict[str, float]]:
    """Find latest non-future reset per pool across all evidence and drop points before it."""
    cutoffs: dict[str, float] = {}
    for pool_id, pts in grouped.items():
        for pt in pts:
            resets_at = pt["resets_at"]
            if resets_at is not None and resets_at <= now_ts:
                prev = cutoffs.get(pool_id)
                if prev is None or resets_at > prev:
                    cutoffs[pool_id] = resets_at
    for pool_id, raw_reset in extra_resets:
        resets_at = _finite(raw_reset)
        if resets_at is not None and 0 <= resets_at <= now_ts:
            prev = cutoffs.get(pool_id)
            if prev is None or resets_at > prev:
                cutoffs[pool_id] = resets_at

    filtered: dict[str, list[dict]] = {}
    for pool_id, pts in grouped.items():
        cutoff = cutoffs.get(pool_id)
        kept = [
            pt for pt in pts
            if (pt["resets_at"] is None or pt["resets_at"] > now_ts)
            and (cutoff is None or pt["at"] >= cutoff)
        ]
        if kept:
            filtered[pool_id] = kept
    return filtered, cutoffs


def _iter_history_items(history: object) -> list[tuple[str, dict]]:
    raw_items: list[tuple[str, dict]] = []
    if isinstance(history, dict):
        for key, pts in history.items():
            if isinstance(key, str) and isinstance(pts, (list, tuple)):
                for pt in pts:
                    if isinstance(pt, dict):
                        raw_items.append((key, pt))
    elif isinstance(history, (list, tuple)):
        for pt in history:
            if isinstance(pt, dict):
                ident = pt.get("id")
                if isinstance(ident, str):
                    raw_items.append((ident, pt))
    return raw_items


def _history_by_pool(
    history: object,
    now_ts: float,
    extra_resets: list[tuple[str, object]] | tuple[tuple[str, object], ...] = (),
) -> tuple[dict[str, list[dict]], dict[str, float], dict[str, float], dict[str, list[dict]]]:
    """Extract clean, unexpired, post-reset history points, cutoffs, watermarks, and stale bounds per pool."""
    raw_items = _iter_history_items(history)

    resets = list(extra_resets)
    watermarks: dict[str, float] = {}
    grouped: dict[str, list[dict]] = {}
    raw_bounds: dict[str, list[dict]] = {}
    for pool_id, pt in raw_items:
        if not pool_id.strip() or pool_id.endswith(RATE_LIMIT_SUFFIX):
            continue
        # A cutoff/watermark entry has no usage, so it never becomes a point below.
        resets.append((pool_id, pt.get("last_reset")))
        w_val = _finite(pt.get("last_observed_at"))
        if w_val is not None and 0 <= w_val <= now_ts and (now_ts - w_val) <= MAX_HISTORY_AGE_SECONDS:
            prev_w = watermarks.get(pool_id)
            if prev_w is None or w_val > prev_w:
                watermarks[pool_id] = w_val
        at = _finite(pt.get("at"))
        if at is None or at < 0 or at > now_ts:
            continue
        raw_reset = pt.get("resets_at")
        if raw_reset is None:
            resets_at = None
        else:
            resets_at = _finite(raw_reset)
            if resets_at is None or resets_at < 0:
                continue
        b_val = _finite(pt.get("bound"))
        if b_val is not None and 0 <= b_val <= 100 and (now_ts - at) <= MAX_HISTORY_AGE_SECONDS:
            prev_w = watermarks.get(pool_id)
            if prev_w is None or at > prev_w:
                watermarks[pool_id] = at
            resets.append((pool_id, resets_at))
            raw_bounds.setdefault(pool_id, []).append(
                {"id": pool_id, "at": at, "bound": b_val, "resets_at": resets_at}
            )
            continue
        used = _finite(pt.get("used"))
        if used is None or used < 0 or used > 100:
            continue
        if (now_ts - at) <= MAX_HISTORY_AGE_SECONDS:
            prev_w = watermarks.get(pool_id)
            if prev_w is None or at > prev_w:
                watermarks[pool_id] = at
        grouped.setdefault(pool_id, []).append(
            {"id": pool_id, "at": at, "used": used, "resets_at": resets_at}
        )

    filtered, cutoffs = _apply_reset_cutoffs(grouped, resets, now_ts)
    cleaned: dict[str, list[dict]] = {}
    for pool_id, pts in filtered.items():
        pts = [pt for pt in pts if (now_ts - pt["at"]) <= MAX_HISTORY_AGE_SECONDS]
        if not pts:
            continue
        pts.sort(key=lambda p: (p["at"], p["used"], p["resets_at"] is not None, p["resets_at"] or -1.0))
        active: list[dict] = []
        known_reset: float | None = None
        for pt in pts:
            if active and _is_reset(active[-1], pt, known_reset):
                active = [pt]
                known_reset = pt["resets_at"]
            else:
                active.append(pt)
                if pt["resets_at"] is not None:
                    known_reset = pt["resets_at"]
        if active:
            cleaned[pool_id] = _trim_points(active, now_ts)
            prev_w = watermarks.get(pool_id)
            if prev_w is None or active[-1]["at"] > prev_w:
                watermarks[pool_id] = active[-1]["at"]
    bounds: dict[str, list[dict]] = {}
    for pool_id, bpts in raw_bounds.items():
        cutoff = cutoffs.get(pool_id)
        kept_b = [
            b for b in bpts
            if (b["resets_at"] is None or b["resets_at"] > now_ts)
            and (cutoff is None or b["at"] >= cutoff)
        ]
        if kept_b:
            kept_b.sort(key=lambda b: (b["at"], b["bound"]))
            bounds[pool_id] = kept_b[-MAX_POINTS_PER_POOL:]
            prev_w = watermarks.get(pool_id)
            if prev_w is None or bounds[pool_id][-1]["at"] > prev_w:
                watermarks[pool_id] = bounds[pool_id][-1]["at"]
    return cleaned, cutoffs, watermarks, bounds


def _snapshot_windows(snapshot: object, acct: str, model_key: str | None) -> list[tuple[str, dict]]:
    if not isinstance(snapshot, dict):
        return []
    buckets = snapshot.get("buckets")
    if not isinstance(buckets, list):
        return []
    matched: list[tuple[str, dict]] = []
    for bucket in buckets:
        if not isinstance(bucket, dict) or not _bucket_matches(bucket, model_key):
            continue
        bucket_id = bucket.get("id")
        if not isinstance(bucket_id, str) or not _SAFE_ID.fullmatch(bucket_id):
            continue
        windows = bucket.get("windows")
        if not isinstance(windows, list):
            continue
        for window in windows:
            if not isinstance(window, dict):
                continue
            duration = window.get("duration_minutes")
            if isinstance(duration, bool) or not isinstance(duration, int) or duration <= 0:
                continue
            matched.append((f"{acct}/{bucket_id}/{duration}", window))
    return matched


def _rate_from_points(points: list[dict]) -> float | None:
    if len(points) < 2:
        return None
    span = points[-1]["at"] - points[0]["at"]
    if span < MIN_RATE_SPAN_SECONDS:
        return None
    return (points[-1]["used"] - points[0]["used"]) * 3600.0 / span


def _history_bound_pool(pool_id: str, points: list[dict], bound_pts: list[dict] = ()) -> dict:
    used = max([p["used"] for p in points] + [b["bound"] for b in bound_pts], default=None)
    resets = _latest_reset(points)
    if resets is None:
        resets = _latest_reset(bound_pts)
    return {"id": pool_id, "used": used, "resets_at": resets, "confidence": "unknown"}


def _project_pool(
    pool_id: str,
    points: list[dict],
    now_ts: float,
    fallback_resets: float | None,
    snap_used: float | None = None,
    snap_at: float | None = None,
    snap_can_reset: bool = False,
    bound_pts: list[dict] = (),
) -> dict:
    prior_times = [p["at"] for p in points] + [b["at"] for b in bound_pts]
    prior_used = [p["used"] for p in points] + [b["bound"] for b in bound_pts]
    if (
        snap_can_reset
        and snap_used is not None
        and snap_at is not None
        and prior_times
        and snap_at > max(prior_times)
        and snap_used < max(prior_used)
    ):
        # A proven drop is a cutoff too: export it so remember() forgets the older points. It is never
        # earlier than the elapsed-reset cutoff, because reading() rejects snapshots observed before that.
        return {"id": pool_id, "used": snap_used, "resets_at": fallback_resets, "confidence": "unknown",
                "last_reset": snap_at}
    hist_resets = _latest_reset(points)
    if hist_resets is None:
        hist_resets = _latest_reset(bound_pts)
    hist_used = max([p["used"] for p in points] + [b["bound"] for b in bound_pts], default=None)
    if snap_used is not None and (hist_used is None or snap_used > hist_used):
        bound, bound_resets = snap_used, fallback_resets
    else:
        bound, bound_resets = hist_used, (hist_resets if hist_resets is not None else fallback_resets)

    burn = _rate_from_points(points)
    if burn is None:
        return {"id": pool_id, "used": bound, "resets_at": bound_resets, "confidence": "unknown"}
    latest = points[-1]
    projected = latest["used"] + burn * ((now_ts - latest["at"]) / 3600.0)
    if not math.isfinite(projected):
        return {"id": pool_id, "used": bound, "resets_at": bound_resets, "confidence": "unknown"}
    used = max(0.0, min(100.0, projected))
    if bound is not None and bound > used:
        return {"id": pool_id, "used": bound, "resets_at": bound_resets, "confidence": "estimated"}
    resets_at = hist_resets if hist_resets is not None else fallback_resets
    return {"id": pool_id, "used": used, "resets_at": resets_at, "confidence": "estimated"}


def reading(member: str, account: str, model: str | None, snapshot: dict | None,
            history=(), now: float | None = None) -> dict:
    """Convert a quota snapshot and history into the council_session reading shape."""
    now_ts = _require_now(now)
    if not isinstance(account, str) or not account.strip():
        raise ValueError("account must be a non-empty string")
    # Escaped once, for every pool ID built or matched below: the first "/" always ends the account.
    # The account is opaque, so it is never trimmed: "acct" and "acct " are different accounts.
    acct = account.replace("%", "%25").replace("/", "%2F")
    auth = _auth_state(snapshot)
    is_dict = isinstance(snapshot, dict)
    is_live = is_dict and snapshot.get("status") == "live"
    observed_at = _finite(snapshot.get("observed_at")) if is_dict else None
    is_fresh = (
        is_live
        and observed_at is not None
        and observed_at >= 0
        and 0 <= now_ts - observed_at <= FRESH_SECONDS  # an observation from the future proves nothing
    )
    model_key = model.strip().casefold() if isinstance(model, str) and model.strip() else None
    snap_windows = _snapshot_windows(snapshot, acct, model_key)
    by_pool, cutoffs, watermarks, bounds = _history_by_pool(history, now_ts)
    orig_cutoffs = dict(cutoffs)
    pending_resets: dict[str, float] = {}
    for pool_id, window in snap_windows:
        raw_resets = window.get("resets_at")
        resets_num = _finite(raw_resets)
        if resets_num is not None and 0 <= resets_num <= now_ts:
            watermark = watermarks.get(pool_id)
            cutoff = orig_cutoffs.get(pool_id)
            eligible_reset = observed_at is None or (
                observed_at <= now_ts
                and (watermark is None or observed_at > watermark)
                and (cutoff is None or observed_at > cutoff)
            )
            if eligible_reset:
                prev = pending_resets.get(pool_id)
                if prev is None or resets_num > prev:
                    pending_resets[pool_id] = resets_num

    for pool_id, resets_num in pending_resets.items():
        cutoff = cutoffs.get(pool_id)
        cutoffs[pool_id] = max(cutoff, resets_num) if cutoff is not None else resets_num
        if pool_id in by_pool:
            by_pool[pool_id] = [
                pt for pt in by_pool[pool_id]
                if (pt["resets_at"] is None or pt["resets_at"] > now_ts) and pt["at"] >= cutoffs[pool_id]
            ]
            if not by_pool[pool_id]:
                del by_pool[pool_id]
        if pool_id in bounds:
            bounds[pool_id] = [
                b for b in bounds[pool_id]
                if (b["resets_at"] is None or b["resets_at"] > now_ts) and b["at"] >= cutoffs[pool_id]
            ]
            if not bounds[pool_id]:
                del bounds[pool_id]

    pools_by_id: dict[str, dict] = {}
    ranks_by_id: dict[str, tuple] = {}
    for pool_id, window in snap_windows:
        raw_resets = window.get("resets_at")
        resets_num = _finite(raw_resets)
        resets_past = resets_num is not None and 0 <= resets_num <= now_ts
        resets_future = resets_num if (resets_num is not None and resets_num > now_ts) else None
        resets_valid = raw_resets is None or resets_future is not None
        cutoff = cutoffs.get(pool_id)
        pts = by_pool.get(pool_id, [])
        bpts = bounds.get(pool_id, [])
        watermark = watermarks.get(pool_id)
        obs_stale_or_older = observed_at is not None and (
            (cutoff is not None and observed_at <= cutoff)
            or (watermark is not None and observed_at <= watermark)
        )
        obs_future = observed_at is not None and observed_at > now_ts
        used_num = _finite(window.get("used_percent"))
        used_valid = used_num is not None and used_num >= 0
        exhausted = window.get("exhausted")
        exhausted_valid = exhausted is None or isinstance(exhausted, bool)
        is_exhausted = exhausted is True or (used_valid and used_num >= 100.0)
        level = 100.0 if is_exhausted else (used_num if used_valid else None)
        exact_latest_point = False
        if (
            is_live
            and is_fresh
            and not resets_past
            and observed_at is not None
            and (cutoff is None or observed_at > cutoff)
            and watermark == observed_at
            and pts
            and pts[-1]["at"] == observed_at
        ):
            if is_exhausted:
                expected_used, expected_resets = 100.0, resets_future
            elif used_valid and resets_valid and exhausted_valid:
                expected_used, expected_resets = used_num, resets_future
            else:
                expected_used, expected_resets = None, None
            latest = pts[-1]
            exact_latest_point = (
                expected_used is not None
                and latest["used"] == expected_used
                and latest["resets_at"] == expected_resets
            )
        is_fresh_exhausted = False
        has_usable_usage = False
        snap_used_obs: float | None = None
        snap_resets_obs: float | None = None
        snap_can_reset_obs: bool = True

        if not is_live:
            # A failed probe never looks healthy or projects, but keeps post-cutoff history's lower bound.
            cand = _history_bound_pool(pool_id, pts, bpts)
        elif resets_past or (obs_stale_or_older and not exact_latest_point) or obs_future:
            cand = _project_pool(pool_id, pts, now_ts, None, bound_pts=bpts)
        else:
            # A lower point taken strictly after this observation proves usage dropped since, so the
            # window says nothing about current use, however fresh or exhausted it looks.
            superseded = (
                level is not None
                and observed_at is not None
                and any(p["at"] > observed_at and p["used"] < level for p in pts)
            )
            if is_fresh and is_exhausted and not superseded:
                # Exhausted or over-100% windows stay fail-closed at 100.0%.
                cand = {"id": pool_id, "used": 100.0, "resets_at": resets_future, "confidence": "measured"}
                is_fresh_exhausted = True
                has_usable_usage = True
            elif (
                is_fresh
                and used_valid
                and not superseded
                and resets_valid
                and exhausted_valid
                and not any(p["at"] >= observed_at and p["used"] > used_num for p in pts)
            ):
                cand = {"id": pool_id, "used": used_num, "resets_at": resets_future, "confidence": "measured"}
                has_usable_usage = True
            else:
                snap_used = None
                snap_can_reset = False
                if (
                    not superseded
                    and observed_at is not None
                    and 0 <= observed_at <= now_ts
                    and resets_future is not None
                ):
                    if exhausted is True:
                        snap_used = 100.0
                    elif used_num is not None and 0.0 <= used_num <= 100.0:
                        snap_used = used_num
                        snap_can_reset = resets_valid and exhausted_valid
                has_usable_usage = snap_used is not None
                snap_used_obs = snap_used
                snap_resets_obs = resets_future if snap_used is not None else None
                snap_can_reset_obs = snap_can_reset
                fallback = resets_future if resets_valid else None
                cand = _project_pool(
                    pool_id, pts, now_ts, fallback, snap_used,
                    snap_at=observed_at if snap_used is not None else None,
                    snap_can_reset=snap_can_reset,
                    bound_pts=bpts,
                )

        new_reset = pool_id in pending_resets or cand.get("last_reset") is not None
        cand.setdefault("last_reset", cutoff)
        cand["observed_at"] = (
            observed_at
            if (
                cand["confidence"] == "measured"
                or (
                    (has_usable_usage or new_reset)
                    and observed_at is not None
                    and 0 <= observed_at <= now_ts
                )
            )
            else None
        )
        if snap_used_obs is not None and snap_resets_obs is not None and snap_resets_obs != cand["resets_at"]:
            cand["observed_resets_at"] = snap_resets_obs
        if snap_used_obs is not None and not snap_can_reset_obs and cand["confidence"] != "measured":
            cand["can_reset"] = False
        if cand["confidence"] == "estimated" and snap_used_obs is not None:
            cand["observed_bound"] = snap_used_obs
        rank = (is_fresh_exhausted, has_usable_usage, *_pool_rank(cand))
        prev_rank = ranks_by_id.get(pool_id)
        if prev_rank is None or rank > prev_rank:
            pools_by_id[pool_id] = cand
            ranks_by_id[pool_id] = rank

    if not is_live:
        prefix = f"{acct}/"
        for pid in dict.fromkeys([*by_pool, *bounds]):
            if pid.startswith(prefix) and pid not in pools_by_id:
                pool = _history_bound_pool(pid, by_pool.get(pid, []), bounds.get(pid, []))
                pool.update(last_reset=cutoffs.get(pid), observed_at=None)
                pools_by_id[pid] = pool

    pools = list(pools_by_id.values())
    limited_until = _finite(snapshot.get("limited_until")) if is_dict else None
    if limited_until is not None and limited_until > now_ts:
        pools.append({
            "id": f"{acct}{RATE_LIMIT_SUFFIX}",
            "used": 100.0,
            "resets_at": limited_until,
            "confidence": "measured",
            "last_reset": None,
            "observed_at": None,
        })
    return {"auth": auth, "pools": pools}


def remember(history, pool_readings, now: float) -> list[dict]:
    """Return new bounded history with measured points added and stale/pre-reset points pruned.

    A point is stored at its pool's `observed_at`, or at `now` when that is missing or malformed;
    explicitly future-dated observations are discarded.
    Each pool's latest cutoff is stored too, for up to eight days, even when none of its points survive.
    """
    now_ts = _require_now(now)

    if isinstance(pool_readings, dict):
        raw_pools = pool_readings.get("pools")
        incoming_iter = raw_pools if isinstance(raw_pools, (list, tuple)) else ()
    elif isinstance(pool_readings, (str, bytes)) or pool_readings is None:
        incoming_iter = ()
    else:
        try:
            incoming_iter = list(pool_readings)
        except TypeError:
            incoming_iter = ()

    def _expire_pool_at(pool_id: str, t_limit: float) -> None:
        pts = by_pool.get(pool_id, [])
        bpts = bounds.get(pool_id, [])
        for row in (*pts, *bpts):
            r_at = row["resets_at"]
            if r_at is not None and r_at <= t_limit:
                cutoffs[pool_id] = max(cutoffs.get(pool_id, 0.0), r_at)
        c_at = cutoffs.get(pool_id)
        if pts:
            kept = [p for p in pts if (p["resets_at"] is None or p["resets_at"] > t_limit) and (c_at is None or p["at"] >= c_at)]
            if kept:
                by_pool[pool_id] = kept
            else:
                del by_pool[pool_id]
        if bpts:
            kept_b = [b for b in bpts if (b["resets_at"] is None or b["resets_at"] > t_limit) and (c_at is None or b["at"] >= c_at)]
            if kept_b:
                bounds[pool_id] = kept_b
            else:
                del bounds[pool_id]

    by_pool, cutoffs, watermarks, bounds = _history_by_pool(history, now_ts)
    persisted_cutoffs: dict[str, float] = {}
    for pool_id, pt in _iter_history_items(history):
        lr = _finite(pt.get("last_reset"))
        if lr is not None and 0 <= lr <= now_ts:
            persisted_cutoffs[pool_id] = max(persisted_cutoffs.get(pool_id, 0.0), lr)
    initialized: set[str] = set()
    for item in incoming_iter:
        if not isinstance(item, dict):
            continue
        pool_id = item.get("id")
        if not isinstance(pool_id, str) or not pool_id.strip() or pool_id.endswith(RATE_LIMIT_SUFFIX):
            continue
        raw_obs = item.get("observed_at")
        observed_at = _finite(raw_obs)
        if observed_at is not None and observed_at > now_ts:
            continue  # discard explicitly future-dated measurements
        at = observed_at if observed_at is not None and 0 <= observed_at <= now_ts else now_ts
        if at <= watermarks.get(pool_id, -1.0) or at <= persisted_cutoffs.get(pool_id, -1.0):
            continue
        if pool_id not in initialized:
            initialized.add(pool_id)
            if at < now_ts:
                p_obs, c_obs, _, b_obs = _history_by_pool(history, at)
                if pool_id in p_obs:
                    by_pool[pool_id] = p_obs[pool_id]
                else:
                    by_pool.pop(pool_id, None)
                if pool_id in c_obs:
                    cutoffs[pool_id] = c_obs[pool_id]
                else:
                    cutoffs.pop(pool_id, None)
                if pool_id in b_obs:
                    bounds[pool_id] = b_obs[pool_id]
                else:
                    bounds.pop(pool_id, None)
        _expire_pool_at(pool_id, at)
        if at <= watermarks.get(pool_id, -1.0) or at <= cutoffs.get(pool_id, -1.0):
            continue

        has_reset_evidence = False
        established_drop_cutoff = False
        reset_fields = (
            (item.get("resets_at"), item.get("observed_resets_at"), item.get("last_reset"))
            if (item.get("confidence") == "measured" or observed_at is not None)
            else (item.get("last_reset"),)
        )
        for raw_reset in reset_fields:
            r_val = _finite(raw_reset)
            if r_val is not None and 0 <= r_val <= now_ts:
                has_reset_evidence = True
                if raw_reset is item.get("last_reset") and r_val == at and r_val > cutoffs.get(pool_id, -1.0):
                    established_drop_cutoff = True
                if r_val <= at or raw_reset is item.get("last_reset") or (
                    item.get("confidence") != "measured" and observed_at is None
                ):
                    cutoffs[pool_id] = max(cutoffs.get(pool_id, 0.0), r_val)
                    _expire_pool_at(pool_id, max(at, r_val) if raw_reset is item.get("last_reset") else at)
        if has_reset_evidence and observed_at is not None and 0 <= observed_at <= now_ts:
            watermarks[pool_id] = max(watermarks.get(pool_id, -1.0), observed_at)

        used = _finite(item.get("used"))
        if used is None or used < 0 or used > 100:
            continue
        raw_resets = item.get("resets_at")
        if raw_resets is None:
            resets_at = None
        else:
            resets_at = _finite(raw_resets)
            if resets_at is None or resets_at <= at:
                continue
        if now_ts - at > MAX_HISTORY_AGE_SECONDS or (at <= cutoffs.get(pool_id, -1.0) and not established_drop_cutoff):
            continue
        if item.get("confidence") != "measured":
            if observed_at is not None and 0 <= observed_at <= now_ts:
                b_val = None
                if item.get("confidence") == "unknown":
                    b_val = used
                elif "observed_bound" in item:
                    ob_val = _finite(item.get("observed_bound"))
                    if ob_val is not None and 0 <= ob_val <= 100:
                        b_val = ob_val
                if b_val is not None:
                    ob_resets = resets_at
                    if "observed_resets_at" in item:
                        raw_obr = _finite(item.get("observed_resets_at"))
                        ob_resets = raw_obr if (raw_obr is not None and raw_obr > at) else None
                    if "observed_resets_at" not in item or ob_resets is not None:
                        prior_max = max(
                            [p["used"] for p in by_pool.get(pool_id, [])]
                            + [b["bound"] for b in bounds.get(pool_id, [])],
                            default=-1.0,
                        )
                        if item.get("can_reset", True) and ob_resets is not None and b_val < prior_max:
                            cutoffs[pool_id] = max(cutoffs.get(pool_id, 0.0), at)
                            by_pool.pop(pool_id, None)
                            bounds.pop(pool_id, None)
                        bounds.setdefault(pool_id, []).append(
                            {"id": pool_id, "at": at, "bound": b_val, "resets_at": ob_resets}
                        )
                watermarks[pool_id] = max(watermarks.get(pool_id, -1.0), at)
            continue
        new_pt = {"id": pool_id, "at": at, "used": used, "resets_at": resets_at}
        prior_bounds = [b["bound"] for b in bounds.get(pool_id, []) if b["at"] < at]
        pts, drop_cutoff = _insert_point(by_pool.get(pool_id, []), new_pt)
        if drop_cutoff is None and prior_bounds and used < max(prior_bounds):
            pts = [new_pt]
            drop_cutoff = at
        by_pool[pool_id] = pts
        watermarks[pool_id] = max(watermarks.get(pool_id, -1.0), at)
        if drop_cutoff is not None:
            cutoffs[pool_id] = max(cutoffs.get(pool_id, 0.0), drop_cutoff)
            if pool_id in bounds:
                bounds[pool_id] = [b for b in bounds[pool_id] if b["at"] >= cutoffs[pool_id]]
                if not bounds[pool_id]:
                    del bounds[pool_id]

    for pool_id in list(set(by_pool) | set(bounds)):
        _expire_pool_at(pool_id, now_ts)
    for pool_id in list(set(by_pool) | set(bounds)):
        if pool_id in by_pool:
            by_pool[pool_id] = [
                pt for pt in by_pool[pool_id] if now_ts - pt["at"] <= MAX_HISTORY_AGE_SECONDS
            ]
            if not by_pool[pool_id]:
                del by_pool[pool_id]
        if pool_id in bounds:
            bounds[pool_id] = [
                b for b in bounds[pool_id] if now_ts - b["at"] <= MAX_HISTORY_AGE_SECONDS
            ]
            if not bounds[pool_id]:
                del bounds[pool_id]

    result: list[dict] = []
    for pts in by_pool.values():
        if pts:
            result.extend(_trim_points(pts, now_ts))
    for bpts in bounds.values():
        if bpts:
            result.extend(bpts[-MAX_POINTS_PER_POOL:])
    result.extend(
        {"id": pool_id, "last_reset": cutoff}
        for pool_id, cutoff in cutoffs.items()
        if now_ts - cutoff <= MAX_HISTORY_AGE_SECONDS
    )
    result.extend(
        {"id": pool_id, "last_observed_at": w}
        for pool_id, w in watermarks.items()
        if now_ts - w <= MAX_HISTORY_AGE_SECONDS
        and (not by_pool.get(pool_id) or w > by_pool[pool_id][-1]["at"])
        and (not bounds.get(pool_id) or w > bounds[pool_id][-1]["at"])
        and w > cutoffs.get(pool_id, -1.0)
    )
    return result


def rate(history, pool_id: str, now: float) -> float | None:
    """Consumption rate in percent per hour over at least 5 minutes in the current window."""
    now_ts = _require_now(now)
    if not isinstance(pool_id, str) or not pool_id.strip() or pool_id.endswith(RATE_LIMIT_SUFFIX):
        return None
    by_pool, _, _, _ = _history_by_pool(history, now_ts)
    return _rate_from_points(by_pool.get(pool_id, []))


def exhausts_at(history, pool_id: str, threshold: float, now: float) -> float | None:
    """Projected timestamp of reaching threshold before the window resets, or None."""
    now_ts = _require_now(now)
    thresh = _finite(threshold)
    if thresh is None or thresh < 0 or thresh > 100:
        return None
    if not isinstance(pool_id, str) or not pool_id.strip() or pool_id.endswith(RATE_LIMIT_SUFFIX):
        return None
    by_pool, _, _, _ = _history_by_pool(history, now_ts)
    pts = by_pool.get(pool_id, [])
    if not pts:
        return None
    latest = pts[-1]
    resets_at = _latest_reset(pts)
    if latest["used"] >= thresh:
        return latest["at"]
    burn = _rate_from_points(pts)
    if burn is None or burn <= 0:
        return None
    projected = latest["at"] + (thresh - latest["used"]) * 3600.0 / burn
    if not math.isfinite(projected):
        return None
    if resets_at is not None and projected >= resets_at:
        return None
    return projected
