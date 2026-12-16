"""Read-only resource inventory. Never dispatch, rank, reserve, or update the auth ledger."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import math
import sys
import time

from council_quota import assess_quota
from council_quota_probes import SAFE_ID, PROBE_TIMEOUT


# Static adapter capabilities, not model qualifications or permissions.
_MEMBER = ("consult", "implement", "review", "chair")
_ADAPTERS = {
    "codex": ("codex", "ChatGPT subscription", _MEMBER),
    "gemini": ("agy", "Antigravity subscription", _MEMBER),
    "claude": ("claude", "Claude subscription", _MEMBER),
    "ollama": ("ollama", "local compute", ("implement",)),
    "openrouter": ("codex", "OpenRouter metered", ("implement",)),
}


def _profiles(core, name, cfg):
    runtime, funding, capabilities = _ADAPTERS[name]
    member = name in core.CLOUD_MEMBERS
    for tier in core.TIERS:
        model, effort = core.resolve_tier(cfg, tier)
        if not all(x is None or isinstance(x, str) and SAFE_ID.fullmatch(x) for x in (model, effort)):
            raise ValueError
        preset = (cfg.get("tiers") or {}).get(tier) or {}
        tags = preset.get("inventory_tags", cfg.get("inventory_tags", []))
        if not isinstance(tags, list) or not all(isinstance(t, str) and SAFE_ID.fullmatch(t) for t in tags):
            raise ValueError
        yield {
            "agent": name, "role": "member" if member else "delegate",
            "runtime": runtime, "funding": funding, "capabilities": list(capabilities),
            "inventory_tags": list(tags),
            "enabled": bool(cfg.get("enabled")), "tier": tier, "model": model,
            "effort": effort if member else None, "effort_supported": member,
            "extra_args_present": bool(cfg.get("extra_args")),
        }


def _public_models():
    # Public catalog only. Never resolve a key, follow redirects, or send any project data.
    conn = http.client.HTTPSConnection("openrouter.ai", timeout=PROBE_TIMEOUT)
    try:
        conn.request("GET", "/api/v1/models")
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError
        limit = 8 * 1024 * 1024
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise ValueError
        rows = json.loads(raw)["data"]
        if not isinstance(rows, list):
            raise ValueError
        models = {}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                continue
            ident = row["id"]
            if not SAFE_ID.fullmatch(ident):
                continue
            prices = {}
            pricing = row.get("pricing")
            for field in ("prompt", "completion"):
                try:
                    if isinstance(pricing[field], bool):
                        continue
                    value = float(pricing[field]) * 1_000_000
                except (TypeError, KeyError, ValueError, OverflowError):
                    continue
                if math.isfinite(value) and value >= 0:
                    prices[field] = value
            models[ident] = {"model": ident, "usd_per_million": prices}
        return [models[key] for key in sorted(models)]
    finally:
        conn.close()


def _cloud(core, name, cfg):
    # _roster also persists auth observations. Call its bounded probe directly instead.
    exe = core.ADAPTERS[name](cfg).executable()
    snap = core._quota_snapshot(name, cfg, executable=exe, include_efforts=True)
    report = {k: snap.get(k) for k in ("status", "source", "observed_at", "observed_model",
                                       "observed_effort", "reason")}
    report["auth"] = snap.get("auth", {}).get("state", "unknown")
    report["buckets"] = snap["buckets"]
    report["models"] = []
    # A configured model or bucket label alone is not evidence of a catalog entry.
    for model in sorted(set(snap.get("available_models", []))):
        assessment = assess_quota(snap, model)
        entry = {"model": model, "bucket_ids": assessment["bucket_ids"], "quota": assessment["status"]}
        if model in snap.get("effort_options", {}):
            entry["effort_options"] = snap["effort_options"][model]
        if name == "gemini":
            suffix = model.rsplit("-", 1)[-1]
            if suffix in {"none", "low", "medium", "high", "xhigh", "max"}:
                entry["effort_variant"] = suffix
        report["models"].append(entry)
    report["catalog_reported"] = "available_models" in snap
    return report


def _discover(core, name, cfg):
    if not cfg.get("enabled"):
        return {"status": "disabled"}
    try:
        if name in core.CLOUD_MEMBERS:
            return _cloud(core, name, cfg)
        if name == "ollama":
            data = core._ollama_http(cfg.get("base_url") or "http://127.0.0.1:11434", "/api/tags", timeout=PROBE_TIMEOUT)
            if not isinstance(data["models"], list):
                raise ValueError
            ids = {row["name"] for row in data["models"] if isinstance(row, dict)
                   and isinstance(row.get("name"), str) and SAFE_ID.fullmatch(row["name"])}
            models = [{"model": ident} for ident in sorted(ids)]
            source = "Ollama /api/tags"
        else:
            models = _public_models()
            source = "OpenRouter public catalog"
        return {"status": "live", "source": source, "observed_at": time.time(),
                "models": models, "catalog_reported": True}
    except core.MemberUnavailable:
        return {"status": "unavailable", "reason": "CLI unavailable"}
    except (OSError, http.client.HTTPException, KeyError, TypeError, ValueError, RecursionError):
        # Never include raw responses, command lines, URLs with credentials or local paths.
        return {"status": "unavailable", "reason": "metadata request failed"}


def inventory(core, config, agent=None, discover=False):
    names = (agent,) if agent else core.WRITE_MEMBERS
    actors = {name: config["members" if name in core.CLOUD_MEMBERS else "delegates"][name]
              for name in names}
    profiles = [profile for name, cfg in actors.items() for profile in _profiles(core, name, cfg)]
    result = {"schema": "council-resources/1", "mode": "discovery" if discover else "static",
              "profiles": profiles, "discovery": {}}
    if discover:
        with ThreadPoolExecutor(max_workers=len(actors)) as pool:
            pending = {name: pool.submit(_discover, core, name, cfg) for name, cfg in actors.items()}
            result["discovery"] = {name: job.result() for name, job in pending.items()}
    return result


def _display(data):
    print("Configured profiles (requested settings only)")
    previous = None
    for p in data["profiles"]:
        name = p["agent"]
        if name != previous:
            print(f"\n{name} [{p['role']}]  {p['runtime']} | {p['funding']} | "
                  f"{', '.join(p['capabilities'])}" + ("" if p["enabled"] else "  DISABLED"))
            if p["extra_args_present"]:
                print("  Extra arguments may override requested settings.")
            previous = name
        effort = (p["effort"] or "default") if p["effort_supported"] else "unsupported"
        tags = "  " + ", ".join(p["inventory_tags"]) if p["inventory_tags"] else ""
        print(f"  {p['tier']:9} {p['model'] or 'default':32} effort {effort}{tags}")
    for name, live in data["discovery"].items():
        print(f"\n{name} / {live['status']}  {live.get('reason') or live.get('source', '')}")
        if live.get("observed_model"):
            print(f"  Observed default: {live['observed_model']} / {live.get('observed_effort') or '?'}")
        for bucket in live.get("buckets", []):
            windows = []
            for w in bucket["windows"]:
                used = w["used_percent"]
                value = "?" if used is None else f"{used:.2f}%"
                windows.append(f"{w['duration_minutes']}m {value} used")
            print(f"  Pool {bucket['id']}: {', '.join(windows)}")
        if live["status"] != "live":
            continue
        models = live["models"]
        if not live["catalog_reported"]:
            print("  Catalog unknown")
        else:
            print(f"  {len(models)} catalog entries (availability unverified)")
        configured = {p["model"] for p in data["profiles"] if p["agent"] == name}
        for item in models:
            if name == "openrouter" and item["model"] not in configured:
                continue
            pools = ", ".join(item.get("bucket_ids", []))
            detail = f"  pools: {pools or '?'}" if "bucket_ids" in item else ""
            if item.get("effort_options"):
                detail += "  effort: " + ", ".join(item["effort_options"])
            print(f"    {item['model']}{detail}")
        if name == "openrouter":
            print("  Only configured matches shown. Use --json for the full public catalog.")


def run(args, config, core):
    try:
        data = inventory(core, config, args.agent, args.discover)
    except (AttributeError, KeyError, TypeError, ValueError):
        print("Invalid resource profile. Check models, efforts, tiers and inventory_tags.", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(data, indent=2, allow_nan=False))
    else:
        _display(data)
    return 0
