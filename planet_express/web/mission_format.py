"""Pure presentation formatters for Missions, Mission Detail, and Memory (5.3).

Every function here is pure (no I/O, no Core calls) and defensive: unexpected shapes
degrade to a compact scalar summary rather than raising, and raw JSON stays available
behind a collapsed toggle.
"""
from __future__ import annotations

import json
from pathlib import PurePosixPath
from typing import Any


def raw_json(value: Any) -> str:
    """Pretty-printed JSON for the collapsed Raw JSON toggle."""
    try:
        return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001
        return str(value)


def format_bytes(n: Any) -> str:
    if not isinstance(n, (int, float)) or isinstance(n, bool) or n < 0:
        return ""
    if n < 1024:
        return f"{int(n)} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def _human_word(value: Any) -> str:
    return str(value or "").replace("_", " ").strip()


def _short_path(path: Any) -> str:
    text = str(path or "").strip()
    if not text:
        return ""
    if "/" in text:
        p = PurePosixPath(text)
        return p.name or text
    return text


def _short_model(model: Any) -> str:
    text = str(model or "").strip()
    if "/" in text:
        text = text.rsplit("/", 1)[-1]
    return text.lstrip("~")


def _compact_scalars(body: dict[str, Any], *, skip: set[str] | None = None, limit: int = 4) -> str:
    skip = skip or set()
    parts: list[str] = []
    for k, v in body.items():
        if k in skip or v is None or v == "" or v == [] or v == {}:
            continue
        if isinstance(v, (str, int, float, bool)):
            val = str(v)
            if len(val) > 80:
                val = val[:77] + "…"
            parts.append(f"{_human_word(k)}: {val}")
        elif isinstance(v, list):
            parts.append(f"{_human_word(k)}: {len(v)} items")
        elif isinstance(v, dict):
            parts.append(f"{_human_word(k)}: {len(v)} fields")
        if len(parts) >= limit:
            break
    return " · ".join(parts)


_SCOPE_LABELS = {
    "paths": "Paths",
    "services": "Services",
    "stacks": "Stacks",
    "containers": "Containers",
    "hosts": "Hosts",
    "compose_files": "Compose files",
    "units": "Units",
    "networks": "Networks",
}


def format_scope(scope: Any) -> list[tuple[str, str]]:
    """Turn an approval card's scope dict into labelled human-readable rows."""
    if not isinstance(scope, dict):
        return [("Scope", str(scope))] if scope else []
    rows: list[tuple[str, str]] = []
    for key, val in scope.items():
        if val is None or val == [] or val == "" or val == {}:
            continue
        label = _SCOPE_LABELS.get(key, _human_word(key).capitalize())
        if isinstance(val, list):
            text = ", ".join(str(x) for x in val)
        elif isinstance(val, dict):
            text = _compact_scalars(val, limit=6) or raw_json(val)
        else:
            text = str(val)
        rows.append((label, text))
    return rows


def format_check_spec(check: Any) -> str:
    """Turn one verification check specification into a plain-language line."""
    if not isinstance(check, dict):
        return str(check)
    cid = str(check.get("id") or "check")
    kind = _human_word(check.get("check") or check.get("kind") or "")
    params = check.get("params")
    detail = ""
    if isinstance(params, dict):
        for primary in ("container", "service", "url", "path", "unit", "command"):
            if params.get(primary):
                detail = str(params[primary])
                break
        if not detail:
            detail = _compact_scalars(params, limit=3)
    elif params:
        detail = str(params)
    head = f"{cid} — {kind}" if kind else cid
    return f"{head} ({detail})" if detail else head


def format_verification_result(verification: Any) -> dict[str, Any]:
    """Turn a mission's result.verification dict into a structured summary."""
    if not isinstance(verification, dict):
        return {"status": "", "checks": [], "reason": str(verification or ""), "new_in_scope": None, "raw_json": raw_json(verification)}
    status = str(verification.get("status") or verification.get("result") or "")
    checks: list[dict[str, Any]] = []
    raw_checks = verification.get("checks")
    if isinstance(raw_checks, list):
        for item in raw_checks:
            if isinstance(item, dict):
                checks.append({
                    "id": str(item.get("id") or item.get("check") or "check"),
                    "ok": bool(item.get("ok")) if "ok" in item else item.get("status") == "passed",
                    "detail": str(item.get("detail") or item.get("error") or item.get("reason") or ""),
                })
    scan = verification.get("scan")
    new_in_scope = scan.get("new_in_scope_count") if isinstance(scan, dict) else None
    if not isinstance(new_in_scope, int):
        new_in_scope = verification.get("new_in_scope")
    return {
        "status": status,
        "checks": checks,
        "reason": str(verification.get("reason") or ""),
        "new_in_scope": new_in_scope if isinstance(new_in_scope, int) and not isinstance(new_in_scope, bool) else None,
        "raw_json": raw_json(verification),
    }


def format_artifact(artifact: Any) -> dict[str, Any]:
    """Turn a mission artifact record into a scannable row with raw JSON behind a toggle."""
    if not isinstance(artifact, dict):
        return {"seq": "", "actor": "", "name": str(artifact), "size": "", "sha_short": "", "summary": "", "raw_json": raw_json(artifact)}
    body = artifact.get("body")
    body_dict = body if isinstance(body, dict) else {}
    name = str(body_dict.get("name") or body_dict.get("artifact") or "artifact")
    size = format_bytes(body_dict.get("bytes"))
    sha = str(body_dict.get("sha256") or "")
    sha_short = sha[:12] if sha else ""
    summary = ""
    if not body_dict.get("name"):
        summary = _compact_scalars(body_dict, limit=3)
    return {
        "seq": artifact.get("seq", ""),
        "actor": str(artifact.get("actor") or ""),
        "name": name,
        "size": size,
        "sha_short": sha_short,
        "summary": summary,
        "raw_json": raw_json(body),
    }


def _fmt_tokens(n: Any) -> str:
    if not isinstance(n, (int, float)) or isinstance(n, bool):
        return "?"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(int(n))


def _format_event_body(kind: str, body: dict[str, Any]) -> tuple[str, str, str]:
    """Return (summary, detail, level) where level is '', 'ok', 'warn', or 'crit'."""
    ev = str(body.get("event") or "")

    if kind == "state":
        frm = _human_word(body.get("from"))
        to = _human_word(body.get("to"))
        level = "ok" if body.get("to") == "completed" else ("crit" if body.get("to") in ("failed", "rolled_back") else "")
        if frm and to:
            return f"{frm} → {to}", str(body.get("reason") or ""), level
        return _compact_scalars(body) or "state change", "", level

    if kind == "artifact":
        name = str(body.get("name") or body.get("artifact") or "artifact")
        size = format_bytes(body.get("bytes"))
        return f"Saved {name}" + (f" ({size})" if size else ""), "", ""

    if kind == "decision":
        if ev == "approval.recorded":
            phase = _human_word(body.get("phase") or "grant")
            elev = " · elevated" if body.get("elevated") else ""
            return f"Approved ({phase}){elev}", "", "ok"
        if ev == "approval.denied":
            return "Denied approval", "", "warn"
        if "verification_result" in body:
            vr = str(body.get("verification_result"))
            n = body.get("checks")
            suffix = f" ({n} check{'' if n == 1 else 's'})" if isinstance(n, int) else ""
            return f"Verification {_human_word(vr)}{suffix}", "", ("ok" if vr == "passed" else "crit")
        if "terminal_release" in body:
            rel = body.get("terminal_release")
            if isinstance(rel, list):
                detail = ", ".join(str(x) for x in rel[:6]) + (f" +{len(rel) - 6}" if len(rel) > 6 else "")
                return f"Released {len(rel)} lease{'' if len(rel) == 1 else 's'}", detail, ""
        if "outcome" in body:
            out = _human_word(body.get("outcome"))
            flags = _human_word(body.get("flags")) if body.get("flags") else ""
            level = "ok" if body.get("outcome") == "completed" else ("crit" if body.get("outcome") in ("failed", "rolled_back") else "warn")
            return f"Outcome: {out}" + (f" ({flags})" if flags else ""), "", level
        return _compact_scalars(body) or "decision", "", ""

    if kind == "tool":
        if ev == "model.request":
            parts = [f"Model call · {_short_model(body.get('model') or 'model')}"]
            if body.get("input_tokens") is not None or body.get("output_tokens") is not None:
                parts.append(f"{_fmt_tokens(body.get('input_tokens'))} in / {_fmt_tokens(body.get('output_tokens'))} out")
            if isinstance(body.get("ms"), (int, float)):
                parts.append(f"{body['ms'] / 1000:.1f}s")
            if isinstance(body.get("cost_usd"), (int, float)):
                parts.append(f"${body['cost_usd']:.3f}" if body["cost_usd"] < 0.01 else f"${body['cost_usd']:.2f}")
            status = body.get("status")
            level = "warn" if status and status != 200 else ""
            if status and status != 200:
                parts.append(f"HTTP {status}")
            return " · ".join(parts), "", level
        if ev == "model.summary":
            reqs = body.get("requests", 0)
            toks = _fmt_tokens(body.get("tokens", 0))
            refused = body.get("refused", 0)
            extra = f" · {refused} refused" if refused else ""
            return f"Model summary · {reqs} call{'' if reqs == 1 else 's'} · {toks} tokens{extra}", "", ("warn" if refused else "")
        if body.get("via") == "hook":
            tool_name = str(body.get("tool") or "tool")
            verdict = str(body.get("verdict") or "checked")
            inp = body.get("input")
            short_inp = _short_path(inp) if isinstance(inp, str) and inp.startswith("/") else str(inp or "")
            if len(short_inp) > 80:
                short_inp = short_inp[:77] + "…"
            reason = str(body.get("reason") or "")
            level = "warn" if verdict not in ("allow", "allowed", "ok") else ""
            summary = f"{tool_name} {verdict}" + (f" · {short_inp}" if short_inp else "")
            return summary, reason, level
        tool_name = str(body.get("tool") or body.get("name") or ev or "tool")
        detail = _compact_scalars(body, skip={"tool", "name", "event"}, limit=3)
        return f"Tool {tool_name}" + (f" · {detail}" if detail else ""), "", ""

    if kind == "note":
        if ev == "verify.result":
            st = _human_word(body.get("status") or "")
            checks = body.get("checks")
            detail = str(body.get("reason") or "")
            if isinstance(checks, list):
                passed = sum(1 for c in checks if isinstance(c, dict) and c.get("ok"))
                failed = [str(c.get("id") or "?") for c in checks if isinstance(c, dict) and not c.get("ok")]
                if failed and not detail:
                    detail = "Failed: " + ", ".join(failed)
                return f"Verification {st} ({passed}/{len(checks)} checks)", detail, ("ok" if st == "passed" else "crit")
            return f"Verification {st}", detail, ("ok" if st == "passed" else "crit")
        if ev == "verify.closed":
            st = _human_word(body.get("status") or "")
            return f"Verification closed · {st}", str(body.get("reason") or ""), ("ok" if st == "passed" else "warn")
        if ev in ("intent", "intent.done"):
            phase = _human_word(body.get("phase") or body.get("effect") or "")
            iid = str(body.get("id") or "")
            verb = "Intent done" if ev == "intent.done" else "Intent"
            return f"{verb} · {phase}" + (f" ({iid})" if iid else ""), "", ""
        if ev.startswith("checkpoint"):
            detail = _compact_scalars(body, skip={"event"}, limit=3)
            return _human_word(ev.replace(".", " ")).capitalize() + (f" · {detail}" if detail else ""), "", ""
        if "uid_reservation_released" in body:
            return f"Released session uid {body['uid_reservation_released']}", "", ""
        if "external_import" in body:
            return "Imported external session", "", ""
        if ev:
            detail = _compact_scalars(body, skip={"event"}, limit=3)
            return _human_word(ev.replace(".", " ")) + (f" · {detail}" if detail else ""), "", ""
        return _compact_scalars(body) or "note", "", ""

    if kind == "tripwire":
        changes = body.get("changes")
        if isinstance(changes, list) and changes:
            first = changes[0] if isinstance(changes[0], dict) else {}
            what = str(first.get("detail") or first.get("kind") or "change")
            more = f" (+{len(changes) - 1} more)" if len(changes) > 1 else ""
            return f"Unexpected change: {what}{more}", "", "warn"
        blind = body.get("blind")
        if isinstance(blind, list):
            return f"Tripwire blind spots: {len(blind)} paths", "", ""
        return _compact_scalars(body) or "tripwire", "", "warn"

    return _compact_scalars(body) or _human_word(kind), "", ""


def format_event(event: Any) -> dict[str, Any]:
    """Turn a mission event record into a scannable row with raw JSON behind a toggle."""
    if not isinstance(event, dict):
        return {"seq": "", "kind": "event", "actor": "", "level": "", "summary": str(event), "detail": "", "raw_json": raw_json(event)}
    kind = str(event.get("kind") or "note")
    body = event.get("body")
    if isinstance(body, dict):
        summary, detail, level = _format_event_body(kind, body)
    else:
        summary, detail, level = str(body or ""), "", ""
    return {
        "seq": event.get("seq", ""),
        "kind": kind,
        "actor": str(event.get("actor") or ""),
        "level": level,
        "summary": summary,
        "detail": detail,
        "raw_json": raw_json(body),
    }


def format_memory_card(card: Any) -> dict[str, Any]:
    """Deduplicate title and statement on Ship's Memory cards (5.3).

    Runtime-learned cards (`rt-*`) store `title = statement[:200]`, often cut mid-word.
    When `statement` equals `title` or starts with `title`, render `statement` once with
    no duplicate truncated heading.
    """
    if not isinstance(card, dict):
        return {"headline": None, "body": str(card or "")}
    title = str(card.get("title") or "").strip()
    statement = str(card.get("statement") or "").strip()
    if not statement:
        return {"headline": None, "body": title}
    if not title:
        return {"headline": None, "body": statement}
    norm_t = " ".join(title.split()).casefold()
    norm_s = " ".join(statement.split()).casefold()
    if norm_s == norm_t or norm_s.startswith(norm_t):
        return {"headline": None, "body": statement}
    return {"headline": title, "body": statement}
