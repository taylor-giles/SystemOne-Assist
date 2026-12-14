"""The step-by-step record of one request, as readable text (no Home Assistant imports).

conversation.py builds the record (a dict) for every request, fires it as the event
`systemone_assist_request` (watch it live under Developer tools > Events) and logs format_record()
at DEBUG ("Enable debug logging" on the integration's page).
"""

from __future__ import annotations

import json
from typing import Any

EVENT = "systemone_assist_request"
MAX_OPTIONS = 8   # answer options shown per decision-model question in the text form (all are in the event)


def _short(value: Any, limit: int = 300) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "..."


def _answer(answer: dict) -> str:
    items = list(answer.items())
    shown = " | ".join(f"{k} {v:.3f}" if isinstance(v, (int, float)) and not isinstance(v, bool) else f"{k} {v}"
                       for k, v in items[:MAX_OPTIONS])
    return shown + (f" | (+{len(items) - MAX_OPTIONS} more)" if len(items) > MAX_OPTIONS else "")


def format_step(n: int, e: dict) -> list[str]:
    ms = f"  ({e['ms']} ms)" if "ms" in e else ""
    kind = e.get("kind")
    if kind == "decision":
        lines = [f"{n:>2}. Model  {e['question']}{ms}"]
        if e.get("options"):
            lines.append(f"           options: {_short(e['options'], 400)}")
        if "answer" in e:
            lines.append(f"           answer:  {_answer(e['answer'])}")
        if "picked" in e:
            lines.append(f"           picked:  {e['picked']}")
        return lines
    if kind == "llm_value":
        lines = [f"{n:>2}. LLM    work out a value{ms}",
                 f"           asked:   {_short(e['instruction'])}",
                 f"           schema:  {_short(e['schema'], 200)}"]
    elif kind == "llm_reply":
        lines = [f"{n:>2}. LLM    write the reply{ms}" + (f" ({e['history']} earlier messages)" if e.get("history") else ""),
                 f"           prompt:  {_short(e['prompt'], 600)}"]
    elif kind == "service":
        return [f"{n:>2}. HA     {e['service']} {e['entity_id']} {_short(e['data']) if e['data'] else ''}{ms}",
                f"           for:     {', '.join(e['for'])}",
                f"           result:  {e.get('result', '?')}"]
    elif kind == "state":
        return [f"{n:>2}. HA     read {e['entity_id']}", f"           fact:    {_short(e['fact'])}"]
    elif kind == "rewrite":
        lines = [f"{n:>2}. HA     aliases{ms}", f"           request: {_short(e['request'])}",
                 f"           sent:    {_short(e['rewritten'])}"]
        lines += [f"           alias:   {a['alias']} -> " + (a.get("name") or f"skipped ({a['skipped']})") for a in e["notes"]]
        return lines
    elif kind == "skipped":
        return [f"{n:>2}. --     skipped '{e['action']}' on {e['entity_id']}: {e['reason']}"]
    else:
        return [f"{n:>2}. {kind}: {_short(e)}"]
    if "error" in e:
        lines.append(f"           error:   {e['error']}")
    elif "output" in e:
        lines.append(f"           output:  {_short(e['output'], 600)}")
    return lines


def format_record(r: dict) -> str:
    where = f"satellite in the {r['satellite_area']}" if r.get("satellite_area") else "no satellite room"
    lines = [f"System One Assist request {r['request']!r} ({where})",
             f"    state: {_short(r['state'])}"]
    for n, e in enumerate(r["steps"], 1):
        lines += ["    " + line for line in format_step(n, e)]
    lines.append(f"    plan: {r['plan']}; {r['decision_calls']} decision-model calls"
                 + (f" via {r['decision_server']}" if r.get("decision_server") else "") + f"; {r['ms']} ms total")
    if r.get("error"):
        lines.append(f"    error: {r['error']}")
    lines.append(f"    reply: {_short(r['reply'], 600)}")
    return "\n".join(lines)
