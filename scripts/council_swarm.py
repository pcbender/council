"""Capacity-based dispatch and orchestrator review over Council task worktrees."""
from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from council_quota import FIVE_HOUR_MINUTES, assess_quota, quota_lines
from council_budget import Budget
import council_pids


def add_command(sub, tiers, workers):
    swarm = sub.add_parser("swarm", help="Route implementation briefs and review submissions")
    actions = swarm.add_subparsers(dest="action", required=True)
    init = actions.add_parser("init", help="Start a Swarm ledger requiring one independent pass")
    init.add_argument("--chairman", required=True)
    init.add_argument("--dir", required=True)
    init.add_argument("--reviewer", help="Reserve a specific voting peer for the required pass")
    init.add_argument("--session", help="Bind this run to a session folder (.council/sessions/<id>)")
    for action in ("status", "dispatch", "answer", "resume", "review", "approve", "return"):
        p = actions.add_parser(action)
        p.add_argument("--chairman", required=True)
        p.add_argument("--dir", required=action != "status", help="Council run directory")
        if action != "status":
            p.add_argument("--task-id", required=True)
            p.add_argument("--epoch", type=int)
        if action in ("status", "dispatch", "review"):
            p.add_argument("--tier", choices=tiers, default="standard")
        if action == "status":
            p.add_argument("--json", action="store_true")
            p.add_argument("--task-id")
        elif action in ("dispatch", "review"):
            if action == "dispatch":
                p.add_argument("--brief", required=True)
            p.add_argument("--member", choices=workers, help="Pin an eligible worker or reviewer")
            p.add_argument("--model", help="Model override (requires --member)")
            p.add_argument("--effort", help="Reasoning effort (requires a cloud --member)")
        elif action == "answer":
            p.add_argument("--answer", required=True)
            p.add_argument("--brief", help="Orchestrator-approved replacement brief for a scope change")
        elif action == "resume":
            p.add_argument("--workers-stopped", action="store_true")
        else:
            p.add_argument("--fingerprint", required=True, help="Reviewed staged fingerprint")
            if action == "return":
                p.add_argument("--feedback", required=True, help="Revision instructions")
        if action in ("dispatch", "answer", "resume", "review", "return"):
            p.add_argument("--ignore-quota", action="store_true",
                           help="skip Council quota preflight and let the provider enforce its limits")


def number(value):
    return value if type(value) in (int, float) and math.isfinite(value) else None


def openrouter():
    """Only consume aggregate billing fields from the local GasGauge service."""
    conn = http.client.HTTPConnection("127.0.0.1", 4477, timeout=3)
    try:
        conn.request("GET", "/api/summary")
        response = conn.getresponse()
        if response.status != 200:
            return None
        data = json.loads(response.read(1024 * 1024))["providers"]["openrouter"]
        if data.get("ok") is not True:
            return None
        kind = data.get("spend7dKind")
        spend = data.get("localEstimate") if kind == "estimate" else data.get("spend7d")
        return {"spend7d": number(spend), "source": kind if kind in ("analytics", "tracker", "estimate", "partial") else None,
                "balance": number(data.get("credits", {}).get("balance")),
                "lifetimeSpend": number(data.get("lifetimeSpend"))}
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return None
    finally:
        conn.close()


def window_usage(row, profile, minutes):
    now = time.time()
    return max((w["used_percent"] for b in row["quota"]["buckets"] if b["id"] in profile["bucket_ids"]
                for w in b["windows"] if w["duration_minutes"] == minutes
                and (w.get("resets_at") is None or w["resets_at"] > now)
                and number(w.get("used_percent")) is not None and w["used_percent"] >= 0), default=None)


def worker_lock(core, name):
    return core._file_lock(core._state_file().parent / "swarm" / f"{name}.lock", timeout=0, required=True)


def pressure(row, profile):
    """Discount short-term pressure near reset, never erase weekly scarcity."""
    now = time.time()
    values, resets = [], {}
    if profile["weekly_used_percent"] is not None:
        values.append(profile["weekly_used_percent"])
    for b in row["quota"]["buckets"]:
        if b["id"] not in profile["bucket_ids"]:
            continue
        for w in b["windows"]:
            used, reset = number(w.get("used_percent")), number(w.get("resets_at"))
            if used is None or (reset is not None and reset <= now):
                continue
            minutes = w["duration_minutes"]
            if reset:
                resets[str(minutes)] = reset
            if reset and minutes == FIVE_HOUR_MINUTES and used < 90:
                used *= max(.4, min(1, (reset - now) / 3600))
            values.append(used)
    return max(values, default=profile["worst_used_percent"]), resets


def task_settings(task, name):
    """The chair's model and effort belong to the member they were chosen for, never to a fallback."""
    chosen = task.get("settings") or {}
    if chosen.get("member") != name:
        return {"model": None, "effort": None}
    return {"model": chosen.get("model"), "effort": chosen.get("effort")}


def settings_error(args):
    for flag in ("model", "effort"):
        value = getattr(args, flag)
        if value is None:
            continue
        if not value.strip():
            return f"--{flag} cannot be empty."
        if not args.member:
            return f"--{flag} requires --member because its values are provider specific."
    if args.effort is not None and args.member == "ollama":
        return "ollama has no effort setting. Use --model or --tier."
    return None


def capacity(core, config, chair, tier, reserved=(), *, self_task=False, task=None, ignore_quota=False):
    members, delegates, _ = core._roster(chair, config, True)
    workers = []
    for row in members + delegates:
        name = row["name"]
        profile = row.get("profiles", {}).get(tier)
        model = profile["model"] if profile else row.get("active_model")
        if profile and not model and profile.get("observed_model") and not config["members"][name].get("extra_args"):
            model = profile["observed_model"]
            profile = assess_quota(row["quota"], model)
        status = profile["status"] if profile else "local"
        if name == "openrouter":
            status = "metered"
            model = core.resolve_tier(config["delegates"][name], tier)[0]
        if chosen := task_settings(task or {}, name)["model"]:
            model = chosen
            if profile:  # The chosen model can draw on a different quota bucket than the tier's.
                profile = assess_quota(row["quota"], model)
                status = profile["status"]
        score, resets = pressure(row, profile) if profile else (None, {})
        peak = profile["worst_used_percent"] if profile else None
        reason = None
        if name == chair and not self_task:
            reason = "orchestrator"
        elif name == chair and (tier != "fast" or status != "healthy" or peak is None or peak >= 80):
            reason = "reserve chair capacity"
        elif name in reserved:
            reason = "required reviewer"
        elif row["status"] != "ready":
            reason = row["status"]
        elif row["usage"]["cooldown_remaining_s"]:
            reason = "cooldown"
        elif not ignore_quota and status == "exhausted":
            reason = status
        elif not ignore_quota and peak is not None and (peak >= 95 or (peak >= 90 and tier != "deep")):
            reason = "reserve subscription capacity"
        else:
            try:
                with worker_lock(core, name):
                    pass
            except OSError:
                reason = "busy or lock unavailable"
        workers.append({
            "name": name, "excluded": reason, "quota": status, "readiness": row["status"],
            "manual_only": name == "openrouter" and config["delegates"][name].get("auto_assign") is not True,
            "model": model, "provider_detail": quota_lines(row["quota"]) if profile else [],
            "five_hour_used_percent": window_usage(row, profile, FIVE_HOUR_MINUTES) if profile else None,
            "weekly_used_percent": profile["weekly_used_percent"] if profile else None,
            "worst_used_percent": profile["worst_used_percent"] if profile else None,
            "runs_5h": row["usage"]["runs_5h"],
            "pressure": score, "resets_at": resets,
        })

    def order(w):
        score = w["pressure"]
        if w["quota"] == "local":
            score = {"fast": -1, "standard": 79, "deep": 101}[tier]
        elif w["quota"] == "metered":
            score = 80 if tier != "deep" else 95
        elif score is None:
            score = 79.5
        return (bool(w["excluded"]), w["manual_only"], score, w["quota"] != "metered",
                w["weekly_used_percent"] or 0,
                w["runs_5h"], w["name"])

    return sorted(workers, key=order)


def submission(core, folder, task):
    unit = task.get("unit", f"{task['id']}-{task['worker']}")
    rec = core._read_task_record(folder / f"{unit}.task.json")
    wt = folder.parents[1] / "worktrees" / f"{core.run_slug(folder)}-{unit}"
    if (rec.get("status") != "DONE" or rec.get("member") != task["worker"]
            or rec.get("task_id") != task["id"] or rec.get("violations")
            or rec.get("worktree") != str(wt) or rec.get("staged_fingerprint") != task.get("fingerprint")
            or not core._matches_worker_output(rec, wt)):
        raise ValueError(f"{unit} has no unchanged DONE submission. Inspect its worktree.")


def read_task(core, path):
    task = core._read_task_record(path)
    if (not isinstance(task.get("id"), str) or path.name != f"swarm-{task['id']}.json"
            or task.get("worker") not in (*core.WRITE_MEMBERS, None) or not isinstance(task.get("round"), int)
            or task.get("unit", path.stem) != path.stem
            or not isinstance(task.get("history"), list) or task.get("tier") not in core.TIERS
            or not isinstance(task.get("settings") or {}, dict)
            or not isinstance(task.get("state"), str) or task.get("chair") not in core.CHAIR_HOSTS):
        raise ValueError(f"Invalid Swarm record {path}.")
    return task


def approved_before(task, ledger) -> bool:
    """An approval given at an earlier epoch of the run, whose votes a change of chair made void: the change can be
    reviewed and approved again. One recorded without an epoch was given before epochs were recorded with it, which on
    a run still at epoch 1 means at this epoch."""
    if task["state"] != "approved" or not ledger:
        return False
    last = next((h for h in reversed(task["history"]) if isinstance(h, dict) and h.get("action") == "approve"), {})
    return last.get("epoch", 1) != ledger["epoch"]


def board(core, folder):
    try:
        ledger = core.load_ledger(folder) if (folder / core.LEDGER_NAME).exists() else None
    except Exception:
        ledger = None
    for path in sorted(folder.glob("swarm-*.json")):
        if not re.fullmatch(r"swarm-[a-z0-9][a-z0-9_-]{0,63}\.json", path.name):
            continue  # A task id beginning with swarm- also generates *.task.json.
        task = read_task(core, path)
        if approved_before(task, ledger):
            task["state"] = "review"
        if task["state"] in ("review", "approved"):
            try:
                submission(core, folder, task)
            except ValueError:
                task["state"] = "changed"
        elif task["state"] in ("running", "offered"):
            try:
                with core._file_lock(path.with_suffix(".lock"), timeout=0, required=True):
                    task["state"] = "interrupted"
            except OSError:
                pass
        yield task


def show(args, workers, tasks, billing, budget):
    if args.json:
        print(json.dumps(dict(workers=workers, tasks=tasks, openrouter=billing, budget=budget), indent=2))
        return
    def fmt(n, suffix="%"):
        return "?" if n is None else f"{n:g}{suffix}"

    print(f"{args.tier} workers in dispatch order | 5h used | week used | quota | availability")
    for w in workers:
        print(f"{w['name']:10} {fmt(w['five_hour_used_percent']):>8} {fmt(w['weekly_used_percent']):>10}"
              f"  {w['quota']:10} {w['excluded'] or ('manual only' if w['manual_only'] else 'available')}")
        if w["quota"] == "unknown" and w["readiness"] == "ready":
            for detail in w["provider_detail"]:
                print(f"  {detail}")
    if billing:
        print(f"OpenRouter 7d USD {fmt(billing['spend7d'], '')} ({billing['source'] or '?'})"
              f" | balance USD {fmt(billing['balance'], '')} | lifetime USD {fmt(billing['lifetimeSpend'], '')}")
    else:
        print("OpenRouter unknown (GasGauge unavailable on 127.0.0.1:4477)")
    for period, row in budget.items():
        print(f"{period:6} USD {row['spent']:.4f} spent, {row['reserved']:.4f} reserved, "
              f"{row['uncertain']:.4f} uncertain, {row['remaining']:.4f} left of {row['limit']:.2f}"
              + (" [75%+]" if row["warning"] else ""))
    for t in tasks:
        print(f"{t['id']}  {t['worker']}  round {t['round']}  {t['state']}  {t.get('fingerprint') or ''}")
        if chosen := t.get("settings"):
            print(f"  {chosen['member']} model {chosen['model'] or 'tier default'}"
                  f" | effort {chosen['effort'] or 'tier default'}")
        if t.get("worktree"):
            print(f"  {t['worktree']} | {t['report']}")
        if t.get("billing"):
            print("  OpenRouter this round:", {k: v for k, v in t["billing"].items() if k != "generations"})
        if t.get("question"):
            print(f"  {t['question']}")


def save(core, path, task):
    core._write_utf8_atomic(path, json.dumps(task, indent=2) + "\n")


def assign(core, workers, pinned, scope):
    for w in workers:
        if w["excluded"] or (pinned and w["name"] != pinned) or (not pinned and w["manual_only"]):
            continue
        try:
            scope.enter_context(worker_lock(core, w["name"]))
            return w["name"]
        except OSError:
            continue  # Another swarm won the reservation after the snapshot.
    raise ValueError(f"No available worker for {pinned or 'this task'}. Check swarm status.")


def decision(text):
    raw = text.strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[-1].removesuffix("```").strip()
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Expected a structured worker reply.")
    fields = {"ACCEPT": ("understanding", "plan", "verification"),
              "DECLINE": ("reason",), "QUESTION": ("question",)}
    action = data.get("decision")
    if not isinstance(action, str) or action not in fields:
        raise ValueError("Missing worker decision.")
    if any(not isinstance(data.get(k), str) or not data[k].strip() for k in fields[action]):
        raise ValueError("Incomplete worker decision.")
    return {k: data[k][:4000] for k in ("decision", *fields[action], "proposed_scope")
            if isinstance(data.get(k), str)}


def offer(core, cfg, folder, task, brief):
    """A fresh scratch directory keeps the write workspace out of the negotiation."""
    member = task["worker"]
    _, model, effort = core.resolve_dispatch(member, cfg, dict(tier=task["tier"], **task_settings(task, member)))
    prompt = """Evaluate this assignment before coding. Do not edit files or use tools.
Reply with just one JSON object. Choose one:
{"decision":"ACCEPT","understanding":"...","plan":"files and steps","verification":"tests"}
{"decision":"QUESTION","question":"...","proposed_scope":"optional narrower assignment"}
{"decision":"DECLINE","reason":"..."}
An acceptance binds you to the stated allowed paths. Ask about scope changes.
"""
    prompt += json.dumps({k: task.get(k) for k in ("id", "generation", "workspace", "base",
                        "allowed_paths", "checkpoint", "last_plan")}) + "\n" + brief
    timeout = 120
    with tempfile.TemporaryDirectory(prefix="council-offer-") as directory, \
            council_pids.dispatch(folder, folder, "worker", member, task_id=task["id"]):
        scratch = Path(directory)
        file = scratch / "offer.md"
        file.write_text(prompt, encoding="utf-8")
        if member == "ollama":
            url = cfg.get("base_url") or "http://127.0.0.1:11434"
            with core._ollama_gpu_lock(timeout=timeout), council_pids.provider(os.getpid(), sys.executable, scratch):
                data = core._ollama_http(url, "/api/chat", payload=dict(
                    model=model, stream=False, format="json", messages=[dict(role="user", content=prompt)]
                ), timeout=timeout)
            return decision(data.get("message", {}).get("content", ""))
        if member == "openrouter":
            result = core.council_openrouter.execute(
                scratch, prompt, dict(cfg, _read_only=True, max_requests=1,
                                     _budget=Budget(core, folder, task["id"])),
                core.RunResult(member=member, ok=False, model_used=model, effort_used=effort), timeout,
                core._run_plain, lambda: None)
        else:
            result = core.run_member(member, file, scratch, scratch, cfg, timeout,
                                     write=False, model=model, effort=effort)
        core.record_usage(member, "offer", result, tier=task["tier"], model=model)
        if not result.ok:
            raise ValueError("; ".join(result.notes) or "Worker did not respond to the offer.")
        return decision(result.text)


def current(core, folder, args, ledger, *, check_session: bool = True, op_kind: str | None = None):
    if ledger:
        live = core.load_ledger(folder)
        core.authorize(live, args, op_kind=op_kind, check_session=check_session)
        return live
    return None


def check_writer(core, folder, args, wt):
    task = read_task(core, folder / f"{args.swarm_unit}.json")
    if (task["state"] != "running" or task["generation"] != args.generation
            or task["worker"] != args.member or task["workspace"] != str(wt)):
        raise core.ChairError("Assignment ownership changed before launch.")
    if args.resume:
        verify_checkpoint(core, folder, task)


def verify_checkpoint(core, folder, task):
    wt = Path(task["workspace"])
    if wt != folder.parents[1] / "worktrees" / f"{core.run_slug(folder)}-{task['unit']}":
        raise ValueError("Unexpected worktree path.")
    if (core._is_link_or_reparse(wt) or core.git(wt, "branch", "--show-current", check=True).strip() != task["branch"]
            or core.git(wt, "rev-parse", "HEAD", check=True).strip() != task["base"]
            or not core._matches_worker_output({"staged_fingerprint": task["fingerprint"]}, wt)):
        raise ValueError("Workspace changed since checkpoint. Inspect before resuming.")
    return wt


def recover(core, folder, task, ledger):
    """Recover only after the task lock is free and the chair verified process exit."""
    wt = folder.parents[1] / "worktrees" / f"{core.run_slug(folder)}-{task['unit']}"
    if not wt.exists() and not task.get("checkpoint"):
        return
    if ledger and any(o["workspace"] == str(wt) for o in core.pending_reconcile(folder, ledger)):
        raise ValueError("Inspect the interrupted workspace and run chair reconcile before resuming.")
    if (str(wt) != task["workspace"] or core._is_link_or_reparse(wt)
            or core._is_link_or_reparse(wt / ".git") or not (wt / ".git").is_file()
            or core.main_checkout(wt) != folder.parents[2]
            or core.git(wt, "branch", "--show-current", check=True).strip() != task["branch"]
            or core.git(wt, "rev-parse", "HEAD", check=True).strip() != task["base"]):
        raise ValueError("Interrupted worktree identity changed. Inspect manually.")
    files = set(core._fingerprint_git(wt, "diff", "HEAD", "--no-renames", "--name-only", "-z").split("\0"))
    files.update(core._fingerprint_git(wt, "ls-files", "--others", "--exclude-standard", "-z").split("\0"))
    files.discard("")
    if any(core._is_link_or_reparse(wt / f) or any(core.glob_match(f, g) for g in core.PROTECTED_GLOBS)
           or not any(core.glob_match(f, g) for g in task["allowed_paths"]) for f in files):
        raise ValueError("Interrupted task has unapproved changes. Inspect manually.")
    if any(any(core.glob_match(f, g) for g in core.PROTECTED_GLOBS) for f in core.ignored_files(wt)):
        raise ValueError("Inspect protected ignored files before recovery.")
    core.git(wt, "add", "-A", check=True)
    raw = core._fingerprint_git(wt, "diff", "--cached", "--no-renames", "--raw", "-z")
    if any(row.lstrip(":").split(" ")[1:2] in (["120000"], ["160000"]) for row in raw.split("\0:")):
        raise ValueError("Unexpected symlink or submodule in interrupted work.")
    report = folder / f"{task['unit']}.{task['generation']}.interrupted.md"
    core._write_utf8_atomic(report, "Worker interrupted. Inspect all saved changes and rerun tests.")
    task.update(fingerprint=core.staged_fingerprint(wt), worktree=str(wt), report=str(report))
    checkpoint(core, folder, task, dict(generation=task["generation"], member=task["worker"],
               status="INTERRUPTED", worktree=str(wt), files=sorted(files)))
    task["state"] = "interrupted"
    save(core, folder / f"{task['unit']}.json", task)


def checkpoint(core, folder, task, rec):
    if (rec.get("generation") != task["generation"] or rec.get("member") != task["worker"]
            or rec.get("violations") or rec.get("worktree") != task["workspace"]):
        raise ValueError("Unverified submission. Inspect before resuming.")
    wt = verify_checkpoint(core, folder, task)
    files = rec["files"]
    archive = folder / "checkpoints" / task["id"] / str(task["generation"])
    patch = core._fingerprint_git(wt, "diff", "--cached", "--binary")
    report = Path(task["report"]).read_text(encoding="utf-8")
    if archive.exists():
        if not archive.is_dir() or core._is_link_or_reparse(archive):
            raise ValueError("Unexpected checkpoint archive.")
        record_file, patch_file, report_file = archive / "record.json", archive / "work.patch", archive / "report.md"
        try:
            if patch_file.exists() and patch_file.read_text(encoding="utf-8") != patch:
                raise ValueError("Conflicting checkpoint patch already exists.")
            if report_file.exists() and report_file.read_text(encoding="utf-8") != report:
                raise ValueError("Conflicting checkpoint report already exists.")
            if record_file.exists():
                existing = core._read_task_record(record_file)
                if (existing.get("generation") != rec.get("generation")
                        or existing.get("member") != rec.get("member")
                        or existing.get("worktree") != rec.get("worktree")
                        or existing.get("status") != rec.get("status")
                        or existing.get("files") != rec.get("files")
                        or not patch_file.exists() or not report_file.exists()):
                    raise ValueError("Conflicting checkpoint archive already exists.")
            else:
                if not patch_file.exists():
                    core._write_utf8_atomic(patch_file, patch)
                if not report_file.exists():
                    core._write_utf8_atomic(report_file, report)
                save(core, record_file, rec)
        except (OSError, UnicodeError) as exc:
            raise ValueError("Existing checkpoint archive is incomplete or unreadable.") from exc
    else:
        archive.mkdir(parents=True, exist_ok=False)
        core._write_utf8_atomic(archive / "work.patch", patch)
        core._write_utf8_atomic(archive / "report.md", report)
        save(core, archive / "record.json", rec)
    task["checkpoint"] = dict(generation=task["generation"], worker=task["worker"], files=files,
                              fingerprint=task["fingerprint"], outcome=rec["status"], archive=str(archive),
                              progress=report[:2000], at=time.time())
    task["history"].append(dict(action="checkpoint", **task["checkpoint"]))


@contextlib.contextmanager
def heartbeat(core, path, task):
    stop = threading.Event()
    def observe():
        while not stop.wait(15):
            try:
                wt = Path(task["workspace"])
                task["heartbeat"] = time.time()
                if (wt / ".git").is_file():
                    task["observed_changes"] = core._fingerprint_git(wt, "status", "--porcelain")[:4000]
                save(core, path, task)
            except (OSError, subprocess.SubprocessError):
                continue
    thread = threading.Thread(target=observe, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


def review(core, config, args, folder, task, path, ledger, requested=None, *, tier="standard", model=None, effort=None):
    submission(core, folder, task)
    wt = verify_checkpoint(core, folder, task)
    excluded = set(task["authors"]) | {args.chairman}
    if ledger:
        excluded.update(core.barred_reviewers(ledger))
    ignore_quota = getattr(args, "ignore_quota", False)
    workers = capacity(core, config, args.chairman, tier, ignore_quota=ignore_quota,
                       task=dict(settings=dict(member=requested, model=model)))
    candidates = [w for w in workers if w["name"] in core.CLOUD_MEMBERS and w["name"] not in excluded]
    if ledger and ledger["policy"]["reviewers"] and not requested:
        candidates = [w for w in candidates if w["name"] in ledger["policy"]["reviewers"]]
    with contextlib.ExitStack() as scope:
        name = assign(core, candidates, requested, scope)
        brief = folder / f"{task['unit']}.review.md"
        core._write_utf8_atomic(brief, "Check acceptance criteria and blocking defects.\n" + task["brief"])
        options = core.build_parser().parse_args([
            "review", "--member", name, "--workspace", str(wt), "--brief", str(brief),
            "--chairman", args.chairman, "--tier", tier,
            *([f"--model={model}"] if model is not None else []),
            *([f"--effort={effort}"] if effort is not None else []),
            *(["--ignore-quota"] if ignore_quota else []),
            *(["--epoch", str(args.epoch)] if ledger else [])])
        options.task_id = task["id"]
        if core.cmd_run(options, config, kind="review"):
            raise ValueError("Review failed. Retry swarm review.")
        current(core, folder, args, ledger, check_session=False)
        submission(core, folder, task)
        verdict = core._read_task_record(folder / f"{name}.verdict.json")
        if (verdict.get("member") != name or verdict.get("fingerprint") != core.diff_fingerprint(wt)
                or (ledger and (verdict.get("epoch"), verdict.get("run_id")) != (args.epoch, ledger["run_id"]))):
            raise ValueError("Review did not match the submission.")
        task["independent_review"] = dict(reviewer=name, verdict=verdict["verdict"], model=verdict.get("model"),
                                          fingerprint=task["fingerprint"], generation=task["generation"],
                                          summary=verdict.get("summary"), findings=verdict.get("findings"),
                                          **({"epoch": ledger["epoch"], "run_id": ledger["run_id"]} if ledger else {}))
        task["history"].append(dict(action="review", **task["independent_review"]))
        save(core, path, task)
        print(f"Independent review by {name}: {verdict['verdict']} model={verdict.get('model') or 'unknown'}")
        return 0 if verdict["verdict"] == "pass" else 1


def begin(core, folder, args, path):
    brief = core._brief_text(Path(args.brief).read_bytes())
    allowed = core.allowed_paths(brief)
    if not allowed:
        raise ValueError("Provide a brief with ## Allowed paths and a bullet list.")
    if problem := settings_error(args):
        raise ValueError(problem)
    if args.member == args.chairman and args.tier != "fast":
        raise ValueError("Chair work requires an explicitly selected fast task.")
    repo = folder.parents[2]
    slug = core.run_slug(folder)
    settings = (dict(member=args.member, model=args.model, effort=args.effort)
                if args.model is not None or args.effort is not None else None)
    return dict(settings=settings, id=args.task_id, unit=path.stem, chair=args.chairman, tier=args.tier, round=0,
                generation=0, authors=[], worker=None, state="queued", history=[], brief=brief,
                allowed_paths=allowed, base=core.git(repo, "rev-parse", "HEAD", check=True).strip(),
                workspace=str(repo / ".council" / "worktrees" / f"{slug}-{path.stem}"),
                branch=f"council/{slug}-{path.stem}")


def prepare(core, args, folder, path, ledger, task):
    if not task or not task.get("unit"):
        raise ValueError("Expected a current Swarm task.")
    if not ledger and task["chair"] != args.chairman:
        raise ValueError("Only the original orchestrator can manage this task.")
    if args.action == "answer":
        if task["state"] != "question" or not args.answer.strip():
            raise ValueError("Expected a pending question and a nonempty answer.")
        if args.brief:
            revised = core._brief_text(Path(args.brief).read_bytes())
            allowed = core.allowed_paths(revised)
            if not allowed or any(not any(core.glob_match(f, g) for g in allowed)
                                  for f in task.get("checkpoint", {}).get("files", [])):
                raise ValueError("Revised scope must cover the existing changes.")
            task.update(brief=revised, allowed_paths=allowed)
        task["brief"] += f"\n\n## Clarification\n{task.pop('question')}\n{args.answer}\n"
        task["history"].append(dict(action="answer", text=args.answer, scope=task["allowed_paths"]))
        return task["worker"]
    if args.action == "resume":
        if task["state"] not in ("queued", "interrupted", "offered", "running"):
            raise ValueError("Only queued or interrupted work can resume.")
        if task["state"] == "running" and not args.workers_stopped:
            raise ValueError("Confirm the interrupted writer has stopped with --workers-stopped.")
        return None
    if task["state"] != "review" or task.get("fingerprint") != args.fingerprint:
        raise ValueError("Expected the current submission awaiting review and its fingerprint.")
    submission(core, folder, task)
    resolution = dict(action=args.action, chair=args.chairman, fingerprint=args.fingerprint,
                      round=task["round"], at=time.time(), **({"epoch": ledger["epoch"]} if ledger else {}))
    if args.action == "approve":
        if args.chairman in task["authors"] or task.get("chair_authored"):
            proof = task.get("independent_review", {})
            if (proof.get("verdict") != "pass" or proof.get("fingerprint") != args.fingerprint
                    or proof.get("generation") != task["generation"]
                    or proof.get("reviewer") in [args.chairman, *task["authors"]]
                    # One from an earlier epoch is void; one recorded before epochs were counts as epoch 1.
                    or (ledger and (proof.get("epoch", 1), proof.get("run_id", ledger["run_id"])) != (
                        ledger["epoch"], ledger["run_id"]))):
                raise ValueError("Chair-authored work needs an independent passing swarm review.")
        task["history"].append(resolution)
        task["state"] = "approved"
        save(core, path, task)
        print(f"Approved {args.task_id} {args.fingerprint}. Existing gates still apply.")
        return None
    if not args.feedback.strip():
        raise ValueError("Feedback cannot be empty.")
    task["brief"] += f"\n\n## Review round {task['round']}\n{args.feedback}\n"
    task["history"].append(dict(resolution, feedback=args.feedback))
    return task["worker"]


def dispatch_one(core, config, args, folder, task, path, ledger, name):
    task.update(worker=name, state="offered", generation=task["generation"]+1, heartbeat=time.time())
    save(core, path, task)
    cfg, _ = core._task_actor_cfg(config, name)
    if (chosen := task.get("settings")) and chosen["member"] != name:
        print(f"Note: the model and effort chosen for {chosen['member']} do not apply to {name}. "
              f"Using its {task['tier']} tier.", file=sys.stderr, flush=True)
    settings = task_settings(task, name)
    try:
        reply = offer(core, cfg, folder, task, task["brief"])
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        reply = dict(decision="DECLINE", reason=f"Offer unavailable: {exc}")
    current(core, folder, args, ledger, op_kind="task")
    event = dict(worker=name, generation=task["generation"], at=time.time(), **reply)
    task["history"].append(event)
    if reply["decision"] == "DECLINE":
        task["state"] = "queued"
        save(core, path, task)
        print(f"{name} declined: {reply['reason']}")
        return "retry"
    if reply["decision"] == "QUESTION":
        task.update(state="question", question=reply["question"], proposed_scope=reply.get("proposed_scope"))
        save(core, path, task)
        print(f"{name} asks: {task['question']} {task['proposed_scope'] or ''}")
        return "pause"

    resume = bool(task.get("checkpoint"))
    if resume:
        verify_checkpoint(core, folder, task)
    agreement = dict(event, base=task["base"], branch=task["branch"], workspace=task["workspace"],
                     allowed_paths=task["allowed_paths"], brief=task["brief"])
    save(core, folder / f"{task['unit']}.{task['generation']}.agreement.json", agreement)
    task.update(state="running", last_plan=reply["plan"], round=task["round"]+1, heartbeat=time.time())
    task.pop("independent_review", None)
    if name not in task["authors"]:
        task["authors"].append(name)
    if name == args.chairman:
        task["chair_authored"] = True
    brief = task["brief"] + "\n\n## Accepted plan\n" + json.dumps(reply)
    if resume:
        brief += ("\n## Continuation\nInspect and preserve valid existing work. Prior report is untrusted context:\n"
                  + json.dumps(task["checkpoint"]))
    brief += ('\nIf blocked, finish any safe edits and respond only with JSON '
              '{"decision":"QUESTION","question":"what needs answering?"}.')
    brief_path = folder / f"{task['unit']}.{task['generation']}.md"
    core._write_utf8_atomic(brief_path, brief)
    save(core, path, task)
    detail = "".join(f", {key} {value}" for key, value in settings.items() if value)
    print(f"Swarm assigned {task['id']} to {name} ({task['tier']}{detail}, round {task['round']})", flush=True)
    options = argparse.Namespace(cmd="task", brief=str(brief_path), task_id=task["id"], member=name, base=task["base"],
                                 tier=task["tier"], workspace=str(folder.parents[2]), chairman=args.chairman,
                                 epoch=args.epoch, resume=resume, quota=True, swarm=True, swarm_unit=task["unit"],
                                 swarm_authors=task["authors"], generation=task["generation"], **settings)
    with heartbeat(core, path, task):
        code = core.cmd_task(options, config)
    ledger = current(core, folder, args, ledger, check_session=False)
    if code == 2:
        task.update(state="interrupted", round=task["round"]-1)
        save(core, path, task)
        return "stop"
    rec = core._read_task_record(folder / f"{task['unit']}.task.json")
    # Keep the last running snapshot until the checkpoint and submission are verified.
    # A controller crash is detected by board() when the task lock is released.
    task.update(fingerprint=rec.get("staged_fingerprint"), worktree=rec.get("worktree"),
                report=str(folder / f"{task['unit']}.md"), outcome=rec.get("status"), billing=rec.get("billing"))
    if rec.get("status") not in ("DONE", "FAILED", "QUOTA", "AUTH") or rec.get("violations"):
        task["state"] = "failed"
        save(core, path, task)
        return "stop"
    try:
        checkpoint(core, folder, task, rec)
        if not code:
            submission(core, folder, task)
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
        task["state"] = "failed"
        save(core, path, task)
        raise
    if code:
        task["state"] = "interrupted"
        save(core, path, task)
        if ledger:
            pending = [o for o in core.pending_reconcile(folder, ledger) if o["workspace"] == task["workspace"]]
            for op in pending:
                if op["epoch"] != args.epoch or op["status"] not in ("failed", "interrupted"):
                    return "stop"
                reconcile = argparse.Namespace(cmd="chair", action="reconcile", dir=str(folder),
                    chairman=args.chairman, epoch=args.epoch, workers_stopped=True, op=op["id"],
                    note=f"Swarm worker exited. Verified staged checkpoint {task['fingerprint']}")
                if core.cmd_chair(reconcile, config):
                    return "stop"
        return "retry"
    report = Path(task["report"]).read_text(encoding="utf-8").strip()
    if report.startswith(("{", "```json")) and '"QUESTION"' in report:
        question = decision(report)
        if question["decision"] == "QUESTION":
            task.update(state="question", question=question["question"], proposed_scope=question.get("proposed_scope"))
            task["history"].append(dict(worker=name, generation=task["generation"], **question))
            save(core, path, task)
            print(f"{name} asks: {task['question']}")
            return "pause"
    task.update(state="review")
    save(core, path, task)
    print(f"Awaiting orchestrator review. Fingerprint {task['fingerprint']}")
    return "review"


def execute(core, args, config, folder, ledger, scope):
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", args.task_id):
        raise ValueError("Use a lowercase task id with letters, digits, underscores or hyphens.")
    path = folder / f"swarm-{args.task_id}.json"
    scope.enter_context(core._file_lock(path.with_suffix(".lock"), timeout=0, required=True))
    task = read_task(core, path) if path.exists() else None
    ledger = current(core, folder, args, ledger, op_kind=args.action)
    if task and approved_before(task, ledger):
        task["state"] = "review"
    if args.action == "dispatch":
        if task:
            raise ValueError("Existing task. Use swarm resume, answer or return.")
        task = begin(core, folder, args, path)
        pinned = args.member
        task["router_only"] = pinned == "openrouter"
    elif args.action == "review":
        if not task or task["state"] != "review" or (not ledger and task["chair"] != args.chairman):
            raise ValueError("No reviewable submission for this chair.")
        if problem := settings_error(args):
            raise ValueError(problem)
        return review(core, config, args, folder, task, path, ledger, args.member,
                      tier=args.tier, model=args.model, effort=args.effort)
    else:
        if args.action == "approve" and ledger:
            core.authorize(scope.enter_context(core.session_ledger_txn(folder)), args, op_kind="approve")
        previous = read_task(core, path) if args.action == "return" and not ledger else None
        pinned = prepare(core, args, folder, path, ledger, task)
        if args.action == "approve":
            return 0
        if args.action == "resume" and task["state"] == "running":
            recover(core, folder, task, ledger)

    if task.get("checkpoint"):
        verify_checkpoint(core, folder, task)
    elif Path(task["workspace"]).exists():
        raise ValueError("Workspace has no verified checkpoint. Inspect it before recovery.")
    reserved = reserved_reviewers(core, config, ledger)
    roster_config = config
    if task["router_only"]:
        roster_config = dict(config, members={}, chair_hosts={},
                             delegates={"openrouter": config.get("delegates", {}).get("openrouter")})
        pinned = "openrouter"
    ignore_quota = getattr(args, "ignore_quota", False)
    workers = capacity(core, roster_config, args.chairman, task["tier"], reserved,
                       self_task=pinned == args.chairman, task=task, ignore_quota=ignore_quota)
    if pinned == args.chairman:
        excluded = core.barred_reviewers(ledger) if ledger else set()
        if not any(w["name"] in core.CLOUD_MEMBERS and w["name"] != pinned
                   and w["name"] not in excluded and w["name"] not in task["authors"]
                   and not w["excluded"]
                   for w in capacity(core, config, args.chairman, "standard", ignore_quota=ignore_quota)):
            raise ValueError("No independent reviewer available for chair work.")
    if args.action == "resume" and not task["router_only"] and task["state"] != "queued":
        workers = [w for w in workers if w["name"] != task["worker"]]
    if args.action in ("return", "answer") and not task["router_only"]:
        workers.sort(key=lambda w: w["name"] != pinned)
        pinned = None
    while workers:
        if ledger:
            reserved = reserved_reviewers(core, config, current(core, folder, args, ledger, op_kind=args.action))
            workers = [w for w in workers if w["name"] not in reserved]
        with contextlib.ExitStack() as reservation:
            try:
                name = assign(core, workers, pinned, reservation)
            except ValueError:
                break
            if name == "openrouter":
                budget = Budget(core, folder, task["id"]).report()
                if any(not row["remaining"] for row in budget.values()):
                    print("OpenRouter spending paused. Budget exhausted.", file=sys.stderr)
                    workers = [w for w in workers if w["name"] != name]
                    continue
            outcome = dispatch_one(core, config, args, folder, task, path, ledger, name)
        if outcome == "review":
            if task.get("chair_authored") or args.chairman in task["authors"]:
                return review(core, config, args, folder, task, path,
                              current(core, folder, args, ledger, op_kind="review"))
            return 0
        if outcome == "pause":
            return 0
        if outcome == "stop":
            if args.action == "return" and not ledger and task["state"] == "interrupted" and previous:
                submission(core, folder, previous)
                save(core, path, previous)
            return 2
        pinned = None
        workers = [w for w in workers if w["name"] not in (name, args.chairman)]
    task["state"] = "queued"
    save(core, path, task)
    raise ValueError(f"No eligible worker accepted {task['id']}. Queued for swarm resume.")



def reserved_reviewers(core, config, ledger):
    if not ledger:
        return ()
    if ledger["policy"]["votes"] == 1:
        peers = core._enabled_reviewers(config, core.barred_reviewers(ledger))
        if len(peers) == 1:
            return peers
    return ledger["policy"]["reviewers"]


def run(args, config, core):
    try:
        args.chairman = core.resolve_chairman(args.chairman)
        if not args.chairman:
            raise ValueError("Specify the orchestrator with --chairman.")
        if args.action == "init":
            if args.reviewer and "," in args.reviewer:
                raise ValueError("Reserve only one Swarm reviewer.")
            init = core.build_parser().parse_args(["chair", "init", "--dir", args.dir,
                "--chairman", args.chairman, "--votes", "1",
                *(["--reviewers", args.reviewer] if args.reviewer else []),
                *(["--session", args.session] if getattr(args, "session", None) else [])])
            return core.cmd_chair(init, config)
        folder = Path(args.dir).resolve() if args.dir else None
        ledger = None
        if folder:
            if not (folder.is_dir() and folder.parent.name == "runs" and folder.parents[1].name == ".council"
                    and core.repo_root(folder) == folder.parents[2]):
                raise ValueError("Use an existing .council/runs/<run> directory.")
            if core.run_ledger(folder, args, folder.parents[2]):
                ledger = core.load_ledger(folder)
        if args.action == "status":
            reserved = reserved_reviewers(core, config, ledger)
            workers = capacity(core, config, args.chairman, args.tier, reserved)
            tasks = list(board(core, folder)) if folder else []
            if args.task_id:
                if not folder:
                    raise ValueError("--task-id requires --dir")
                tasks = [t for t in tasks if t["id"] == args.task_id]
            show(args, workers, tasks, openrouter(), Budget(core, folder, args.task_id).report())
            return 0
        if ledger:
            core.authorize(ledger, args)
        with contextlib.ExitStack() as scope:
            return execute(core, args, config, folder, ledger, scope)
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Swarm: {exc}", file=sys.stderr)
        return 2
