"""Running a marketplace sync, in one place.

Both the button on the dashboard and the background timer need to do exactly the
same thing — reach each platform the user has linked, pull the listings, then pull
the sales — so the sequence lives here rather than being written twice and
drifting apart.

A sync is blocking: the adapters use synchronous HTTP. Anything on the event loop
must therefore call these through ``asyncio.to_thread``.
"""

from __future__ import annotations

from typing import Any, Dict, List

from src.database import SessionLocal
from src.models import MarketplaceAccount, UserMarketplaceCredential


def user_credentials(db, user_id: int, platform: str) -> Dict[str, str]:
    """The user's decrypted credentials for one platform.

    Decrypted here and held only in memory. Values are filtered to the ones that
    are actually set, so a blank row cannot shadow a working default.
    """
    return {
        row.credential_key: row.value
        for row in db.query(UserMarketplaceCredential)
        .filter(
            UserMarketplaceCredential.user_id == user_id,
            UserMarketplaceCredential.platform == platform,
        )
        .all()
        if row.value
    }


def connected_platforms(db, user_id: int) -> List[str]:
    """Platforms this user has actually linked, in a stable order.

    Read from the connection rows rather than from the credential rows: having
    saved an API key is not the same as having authorised the account, and
    syncing a platform that was never connected would only produce an error.
    """
    rows = (
        db.query(MarketplaceAccount.platform)
        .filter(MarketplaceAccount.user_id == user_id)
        .all()
    )
    seen = []
    for (platform,) in rows:
        name = (platform or "").strip().lower()
        if name and name not in seen:
            seen.append(name)
    return sorted(seen)


def sync_platform(db, user_id: int, platform: str,
                  credentials: Dict[str, Any] = None) -> Dict[str, Any]:
    """Pull listings and then sales for one platform.

    Sales are a separate, additive pass and must run even when the listing sync
    found nothing: an account whose items have all sold has no active listings
    but plenty of sales, and every listing endpoint drops an item the moment it
    sells. A platform with no sales API reports ``supported: False`` rather than
    failing.
    """
    from src.adapters import get_adapter

    adapter = get_adapter(platform)
    if credentials is None:
        credentials = user_credentials(db, user_id, platform)

    result = adapter.sync_all(db, user_id=user_id, credentials=credentials)

    try:
        result["sales"] = adapter.sync_sales(
            db, user_id=user_id, credentials=credentials)
    except Exception as exc:  # noqa: BLE001 - one platform must not sink the rest
        result["sales"] = {"supported": True, "success": False, "fetched": 0,
                           "recorded": 0, "created": 0, "error": str(exc)}

    # A sync that reports neither error nor success is the dangerous case: it
    # looks fine on the dashboard while having changed nothing.
    if result.get("errors"):
        result["success"] = False
    return result


def sync_all_for_user(db, user_id: int) -> Dict[str, Any]:
    """Every platform this user has linked.

    One platform failing must never stop the others, so the failure is captured
    per platform and returned alongside the successes. That is what makes a
    partial result readable instead of looking like a total failure.
    """
    platforms = connected_platforms(db, user_id)
    results: Dict[str, Any] = {}
    for platform in platforms:
        try:
            results[platform] = sync_platform(db, user_id, platform)
        except Exception as exc:  # noqa: BLE001
            results[platform] = {"success": False, "error": str(exc),
                                 "listings_fetched": 0, "listings_added": 0}
    return {"platforms": platforms, "results": results}


def sync_one_for_user(user_id: int, platform: str) -> Dict[str, Any]:
    """One platform, with its own session, safe to run in a worker thread.

    A sync is blocking HTTP that can take tens of seconds. Run on the event loop
    it freezes the whole server for that long. Off it, the session must belong to
    the worker: SQLAlchemy sessions are not thread-safe, even though the SQLite
    connection underneath tolerates the thread change.
    """
    db = SessionLocal()
    try:
        return sync_platform(db, user_id, platform)
    finally:
        db.close()


def sync_all_threadsafe(user_id: int) -> Dict[str, Any]:
    """Every platform for one user, with its own session. For ``to_thread``."""
    db = SessionLocal()
    try:
        return sync_all_for_user(db, user_id)
    finally:
        db.close()


def sync_every_account() -> List[Dict[str, Any]]:
    """Sync every connected marketplace for every user.

    This is what the background timer runs, and it is deliberately not scoped to
    one user: the timer has no request and therefore no session to read a user
    from. Each account is synced with its OWN stored credentials, so this cannot
    cross one seller's data into another's.
    """
    db = SessionLocal()
    try:
        accounts = db.query(MarketplaceAccount).all()
        pairs = sorted({(a.user_id, (a.platform or "").strip().lower())
                        for a in accounts
                        if a.user_id is not None and (a.platform or "").strip()})
    finally:
        db.close()

    summary: List[Dict[str, Any]] = []
    for user_id, platform in pairs:
        db = SessionLocal()
        try:
            result = sync_platform(db, user_id, platform)
            summary.append({"user_id": user_id, "platform": platform,
                            "ok": bool(result.get("success", True)),
                            "listings_fetched": result.get("listings_fetched", 0),
                            "listings_added": result.get("listings_added", 0),
                            "sales": (result.get("sales") or {}).get("created", 0),
                            "error": result.get("error")})
        except Exception as exc:  # noqa: BLE001
            summary.append({"user_id": user_id, "platform": platform,
                            "ok": False, "error": str(exc)})
        finally:
            db.close()
    return summary


# ---------------------------------------------------------------------------
# Background sync jobs (avoids Cloudflare's 100-second HTTP 524 timeout when
# syncing large eBay inventories, and feeds real-time stage updates to the UI).
# ---------------------------------------------------------------------------
import secrets
import threading
import time

_SYNC_JOBS: Dict[str, Dict[str, Any]] = {}
_SYNC_JOBS_LOCK = threading.Lock()
_SYNC_JOB_TTL_SECS = 1800  # 30 minutes


def _prune_sync_jobs() -> None:
    now = time.time()
    stale = [
        jid for jid, job in _SYNC_JOBS.items()
        if job.get("status") != "running" and (now - job.get("updated_at", now)) > _SYNC_JOB_TTL_SECS
    ]
    for jid in stale:
        _SYNC_JOBS.pop(jid, None)


def _update_job(job_id: str, **fields: Any) -> None:
    with _SYNC_JOBS_LOCK:
        job = _SYNC_JOBS.get(job_id)
        if job is not None:
            job.update(fields)
            job["updated_at"] = time.time()


def get_sync_job(job_id: str, user_id: int) -> Dict[str, Any] | None:
    """Return a snapshot of a background sync job owned by ``user_id``."""
    with _SYNC_JOBS_LOCK:
        job = _SYNC_JOBS.get(job_id)
        if not job or job.get("user_id") != user_id:
            return None
        return dict(job)


def start_sync_job(user_id: int, platform: str | None = None) -> Dict[str, Any]:
    """Kick off a background sync for one platform or all connected platforms.

    Returns immediately with ``{"ok": True, "job_id": ...}`` so HTTP requests
    behind Cloudflare never hit the 100s 524 timeout.
    """
    from src.adapters import get_adapter

    db = SessionLocal()
    try:
        if platform:
            target_platforms = [platform.strip().lower()]
        else:
            target_platforms = connected_platforms(db, user_id)
    finally:
        db.close()

    if not target_platforms:
        return {
            "ok": False,
            "error": "No marketplaces connected yet. Connect one on the My Accounts page first.",
        }

    job_id = secrets.token_urlsafe(12)
    now = time.time()
    with _SYNC_JOBS_LOCK:
        _prune_sync_jobs()
        _SYNC_JOBS[job_id] = {
            "job_id": job_id,
            "user_id": user_id,
            "mode": "single" if platform else "all",
            "platforms": target_platforms,
            "status": "running",
            "stage": f"Starting sync for {', '.join(p.upper() for p in target_platforms)}…",
            "percent": 5,
            "started_at": now,
            "updated_at": now,
            "result": None,
            "error": None,
        }

    def _runner():
        results: Dict[str, Any] = {}
        total = max(1, len(target_platforms))
        try:
            for idx, plat in enumerate(target_platforms):
                base_pct = int((idx / total) * 90) + 5
                mid_pct = int(((idx + 0.6) / total) * 90) + 5
                label = plat.upper()
                _update_job(job_id, stage=f"Syncing {label} active listings & prices…", percent=base_pct)
                worker_db = SessionLocal()
                try:
                    adapter = get_adapter(plat)
                    creds = user_credentials(worker_db, user_id, plat)
                    res = adapter.sync_all(worker_db, user_id=user_id, credentials=creds)
                    _update_job(
                        job_id,
                        stage=f"Syncing {label} orders, discounts, fees & shipping labels…",
                        percent=mid_pct,
                    )
                    try:
                        res["sales"] = adapter.sync_sales(
                            worker_db, user_id=user_id, credentials=creds
                        )
                    except Exception as exc:  # noqa: BLE001
                        res["sales"] = {
                            "supported": True, "success": False,
                            "fetched": 0, "recorded": 0, "created": 0,
                            "error": str(exc),
                        }
                    if res.get("errors"):
                        res["success"] = False
                    results[plat] = res
                except Exception as exc:  # noqa: BLE001
                    results[plat] = {
                        "success": False, "error": str(exc),
                        "listings_fetched": 0, "listings_added": 0,
                    }
                finally:
                    worker_db.close()

            if platform:
                single_res = results.get(target_platforms[0]) or {}
                err_list = list(single_res.get("errors") or [])
                if single_res.get("error"):
                    err_list.append(str(single_res["error"]))
                sales = single_res.get("sales") or {}
                if sales.get("supported") and not sales.get("success") and sales.get("error"):
                    err_list.append(f"Sales sync: {sales['error']}")
                payload = {
                    "ok": len(err_list) == 0,
                    "platform": target_platforms[0],
                    "result": single_res,
                }
                if err_list:
                    payload["error"] = "; ".join(err_list)
            else:
                failed = [p for p, r in results.items() if not r.get("success", True)]
                payload = {
                    "ok": not failed,
                    "synced": target_platforms,
                    "failed": failed,
                    "results": results,
                }

            _update_job(
                job_id,
                status="done",
                stage="Sync complete",
                percent=100,
                result=payload,
            )
        except Exception as exc:  # noqa: BLE001
            _update_job(
                job_id,
                status="error",
                stage="Sync failed",
                percent=100,
                error=str(exc),
            )

    threading.Thread(target=_runner, daemon=True, name=f"sync-{job_id[:6]}").start()
    return {"ok": True, "job_id": job_id, "platforms": target_platforms}
