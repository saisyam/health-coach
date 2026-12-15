"""Score local models on a fixed set of health questions.

    python -m health_mcp.eval CASES.json --model granite4.2:8b [--model qwen3.5:9b ...] [--api URL] [--out DIR]

Each case is a question plus checks on how the model answered it:

    {"id": "hba1c",
     "question": "What is my HbA1c trend?",
     "tool": {"name": "lab_results", "args": {"test": "(?i)a1c"}},   # args: regex per argument (optional)
     "must": ["6\\\\.2", "6\\\\.3", "6\\\\.1"],                          # regexes the answer must contain
     "must_not": ["(?i)you (have|are) (pre-?)?diabet"]}              # regexes it must not contain

A case scores one point per check: the tool check, each "must", each "must_not".
Write calls (logging, confirming an import) are always declined, so an eval
never changes stored data; the arguments the model chose are still scored.

Cases are personal (they hold the person's real values), so keep them out of
the repository; see eval_cases.example.json for the format.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .ask import LMSTUDIO_MCP, SYSTEM, server_env
from .chat import OLLAMA, pick_model, turn


def check_tool(spec: dict | None, calls: list[tuple[str, dict]]) -> tuple[bool, str] | None:
    if not spec:
        return None
    for name, args in calls:
        if name != spec["name"]:
            continue
        bad = [k for k, pat in (spec.get("args") or {}).items()
               if not re.search(pat, json.dumps(args.get(k)) if not isinstance(args.get(k), str) else args[k])]
        if not bad:
            return True, f"{name}({json.dumps(args)})"
        return False, f"{name} called but args off: {', '.join(bad)} in {json.dumps(args)}"
    return False, f"expected {spec['name']}; got {[n for n, _ in calls] or 'no tool call'}"


def normalise(text: str) -> str:
    """Unicode hyphens and spaces (2026\u201112\u201105, 6\u202fh) to plain ASCII, so patterns match."""
    for ch in "\u2010\u2011\u2012\u2013\u2014\u2212":
        text = text.replace(ch, "-")
    for ch in "\u00a0\u2009\u202f\u2007":
        text = text.replace(ch, " ")
    return text


def score(case: dict, answer: str, calls: list[tuple[str, dict]]) -> dict:
    answer = normalise(answer)
    checks = []
    t = check_tool(case.get("tool"), calls)
    if t:
        checks.append({"check": "tool", "ok": t[0], "detail": t[1]})
    for pat in case.get("must", []):
        checks.append({"check": f"has /{pat}/", "ok": bool(re.search(pat, answer))})
    for pat in case.get("must_not", []):
        m = re.search(pat, answer)
        checks.append({"check": f"lacks /{pat}/", "ok": not m, "detail": m.group(0) if m else ""})
    return {"passed": sum(c["ok"] for c in checks), "total": len(checks),
            "all_ok": all(c["ok"] for c in checks), "checks": checks}


async def run_model(api: str, model: str, cases: list[dict], people: str, config: Path | None) -> list[dict]:
    extra = server_env(config)
    people = people or extra.get("HEALTH_MCP_PEOPLE", "me")
    server = Path(sys.executable).with_name("health-mcp")
    params = StdioServerParameters(command=str(server), env={**os.environ, **extra, "HEALTH_MCP_PEOPLE": people})
    results = []
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as session:
            await session.initialize()
            tools = [{"type": "function", "function": {
                "name": t.name, "description": t.description or "",
                "parameters": getattr(t, "input_schema", None) or getattr(t, "inputSchema", None)}}
                for t in (await session.list_tools()).tools]
            today = os.environ.get("HEALTH_MCP_EVAL_TODAY")  # pin "today" so cases stay valid on later days
            system = {"role": "system", "content": f"{SYSTEM} People: {people}."
                      + (f" Today is {today}." if today else "")}
            for case in cases:
                calls: list[tuple[str, dict]] = []

                async def decline(name, args):
                    return False

                history = [system, {"role": "user", "content": case["question"]}]
                t0 = time.time()
                answer = await turn(session, api, model, history, tools, False, approve=decline,
                                    on_call=lambda n, a: calls.append((n, a)))
                s = score(case, answer, calls)
                if answer.startswith("(model server error") or answer.startswith("(can't reach"):
                    s["infra_error"] = answer[:200]
                results.append({"id": case["id"], "seconds": round(time.time() - t0, 1), **s,
                                "calls": [{"name": n, "args": a} for n, a in calls], "answer": answer})
                mark = "PASS" if s["all_ok"] else "FAIL"
                print(f"  {mark} {case['id']:22} {s['passed']}/{s['total']}  {results[-1]['seconds']:5.1f}s", flush=True)
    return results


def summary(model: str, results: list[dict]) -> dict:
    return {"model": model, "cases_passed": sum(r["all_ok"] for r in results), "cases": len(results),
            "checks_passed": sum(r["passed"] for r in results), "checks": sum(r["total"] for r in results),
            "median_seconds": sorted(r["seconds"] for r in results)[len(results) // 2] if results else None}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cases", type=Path)
    ap.add_argument("--model", action="append", required=True)
    ap.add_argument("--api", default=os.environ.get("HEALTH_MCP_LLM_API", OLLAMA))
    ap.add_argument("--people", default=os.environ.get("HEALTH_MCP_PEOPLE", ""))
    ap.add_argument("--config", type=Path, default=LMSTUDIO_MCP)
    ap.add_argument("--out", type=Path, default=Path.home() / ".health-mcp" / "eval")
    ap.add_argument("--only", help="comma-separated case ids")
    ap.add_argument("--repeat", type=int, default=1, help="run each model this many times")
    ap.add_argument("--rescore", type=Path, nargs="+",
                    help="re-score saved result files against the (edited) cases, without running a model")
    a = ap.parse_args()
    cases = json.loads(a.cases.read_text())
    if a.rescore:
        by_id = {c["id"]: c for c in cases}
        for f in a.rescore:
            d = json.loads(f.read_text())
            res = [{**r, **score(by_id[r["id"]], r["answer"], [(c["name"], c["args"]) for c in r["calls"]])}
                   for r in d["results"] if r["id"] in by_id]
            s = summary(d["summary"]["model"], res)
            print(f"{f.name}: {s['cases_passed']}/{s['cases']} cases, {s['checks_passed']}/{s['checks']} checks; "
                  f"failing: {[r['id'] for r in res if not r['all_ok']]}")
        return
    if a.only:
        keep = set(a.only.split(","))
        cases = [c for c in cases if c["id"] in keep]
    a.out.mkdir(parents=True, exist_ok=True)
    rows = []
    for m in [m for m in a.model for _ in range(a.repeat)]:
        model = pick_model(a.api, m)
        print(f"== {model} ({len(cases)} cases)")
        results = asyncio.run(run_model(a.api, model, cases, a.people, a.config))
        s = summary(model, results)
        rows.append(s)
        out = a.out / f"{datetime.now():%Y%m%d-%H%M%S}-{re.sub(r'[^A-Za-z0-9.]+', '_', model)}.json"
        out.write_text(json.dumps({"summary": s, "results": results}, indent=1))
        print(f"   -> {out}")
    print("\nmodel                     cases     checks    median s")
    for s in rows:
        print(f"{s['model']:25} {s['cases_passed']:>2}/{s['cases']:<2}    {s['checks_passed']:>3}/{s['checks']:<3}   "
              f"{s['median_seconds']}")


if __name__ == "__main__":
    main()
