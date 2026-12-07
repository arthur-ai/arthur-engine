"""Try the three-step onboarding analysis on one agent, outside the job.

Reads the agent's recent traces from a GenAI Engine as the job does, builds what the
Understand prompt takes, and prints the seconds each step took, the bytes read from
each address, the traces picked and why each was, and the characters of each blank. Nothing is sent to a
model unless `--call-model` is given: then Understand, its follow-up when the answer is
not sure, and the recommendation run through the engine's saved-prompt completions
route, all under one session id, and the three answers are written to `--out`.

    GENAI_BASE_URL=http://localhost:3041 GENAI_KEY=... \\
        uv run --frozen python scripts/onboarding_three_step_harness.py <task_id> \\
        --out results --scenario <scenario_id> [--call-model]

    uv run --frozen python scripts/onboarding_three_step_harness.py \\
        --out results --score tests/unit/fixtures/onboarding_scenarios_v3_keys.json

`--score` compares every result in `--out` that names a scenario with that scenario's
answer key: of the checks the key expects, how many were recommended; of the checks it
expects not, how many were not; of the checks it lists as already in place, how many
were recommended again, each a miss. For each agent it prints the checks wanted and
recommended, wanted but not, unwanted but given, and already in place but given again.
A policy template is not scored. Agents are printed by id and every list and mapping in
sorted order, so two runs' outputs can be diffed.

`--compare <results.csv>` prints, for every result in `--out`, an earlier run's values
(a CSV with one row per agent, by `task_id`) next to the new ones: input characters,
model calls, whether the follow-up ran, whether the answer was sure, cost, and with
`--score` the scores.

    uv run --frozen python scripts/onboarding_three_step_harness.py \\
        --out results --compare earlier/results.csv --score keys.json

`--disputed scenario:check,...` (with `--score`) names answer-key items in dispute.
The keys are not changed: the ALL line still counts every item as the key says, and a
"key disputed" section then lists each item with what the key says and what was given,
followed by the totals with those items left out.

Standard library and the analysis's own reading and outlining modules only. The key is
read from the environment and never printed.
"""

import argparse
import csv
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "ml_engine"))

from job_executors import onboarding_outline as outline  # noqa: E402
from job_executors import onboarding_read as read  # noqa: E402

BASE_URL_ENV = "GENAI_BASE_URL"
KEY_ENV = "GENAI_KEY"
DEFAULT_BASE_URL = "http://localhost:3041"
# The Arthur system task, which holds the saved prompts.
SYSTEM_TASK_ID = "fcba8383-55ce-42ec-a5c3-528f3492ea8a"
SESSION_HEADER = "X-Arthur-Session-Id"
UNDERSTAND_PROMPT = "onboarding_understand"
UNDERSTAND_MORE_PROMPT = "onboarding_understand_more"
RECOMMENDATION_PROMPT = "onboarding_recommendation"
CATALOG_KEYS = (
    "guardrail.prompt_injection",
    "guardrail.pii",
    "guardrail.sensitive_data",
    "guardrail.hallucination",
    "guardrail.toxicity",
    "guardrail.keyword_regex",
    "eval.goal_accuracy",
    "eval.tool_selection",
    "eval.groundedness",
    "eval.response_relevance",
)
# The answer keys' codes for the catalog items; any other code (a policy template) is
# not scored.
CODE_KEYS = {
    **{key.split(".", 1)[1]: key for key in CATALOG_KEYS},
    "keyword": "guardrail.keyword_regex",
    "regex": "guardrail.keyword_regex",
}


class Engine:
    """One GenAI Engine, called over plain HTTP; counts what it reads."""

    def __init__(self, base_url: str, key: str, session_id: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.key = key
        self.session_id = session_id
        self.bytes_read = 0
        # Bytes read from each address, a whole trace's address as one.
        self.bytes_by_address: dict[str, int] = {}

    def _send(
        self, request: urllib.request.Request, timeout: float, address: str = ""
    ) -> Any:
        request.add_header("Authorization", f"Bearer {self.key}")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read()
        except urllib.error.HTTPError as e:
            raise SystemExit(f"The engine answered {e.code} for {request.selector}")
        self.bytes_read += len(body)
        if address:
            self.bytes_by_address[address] = (
                self.bytes_by_address.get(address, 0) + len(body)
            )
        return json.loads(body) if body else None

    def get(self, path: str, params: Mapping[str, Any]) -> Any:
        query = urllib.parse.urlencode(params, doseq=True)
        url = f"{self.base_url}{path}" + (f"?{query}" if query else "")
        address = path
        if path.startswith("/api/v1/traces/") and path != "/api/v1/traces/spans":
            address = "/api/v1/traces/{trace_id}"
        return self._send(urllib.request.Request(url), timeout=300, address=address)

    def run_prompt(self, name: str, variables: Mapping[str, str]) -> dict[str, Any]:
        """Run the `production` version of a saved prompt; its answer and its cost."""
        body = {
            "variables": [{"name": k, "value": v} for k, v in variables.items()],
            "stream": False,
        }
        request = urllib.request.Request(
            f"{self.base_url}/api/v1/tasks/{SYSTEM_TASK_ID}/prompts/{name}"
            "/versions/production/completions",
            data=json.dumps(body).encode(),
            headers={
                "Content-Type": "application/json",
                SESSION_HEADER: self.session_id,
            },
            method="POST",
        )
        reply = self._send(request, timeout=600) or {}
        content = reply.get("content")
        return {
            "answer": json.loads(content) if isinstance(content, str) else content,
            "input_tokens": reply.get("input_tokens"),
            "output_tokens": reply.get("output_tokens"),
            "cost": reply.get("cost"),
        }


def _size(text: str) -> str:
    return f"{len(text)} chars, about {len(text) // 4} tokens"


class Timer:
    def __init__(self) -> None:
        self.rows: list[tuple[str, float, str]] = []

    def timed(self, name: str, started: float, note: str = "") -> None:
        self.rows.append((name, time.time() - started, note))

    def print(self) -> None:
        print(f"{'step':28} {'seconds':>8}  note")
        for name, seconds, note in self.rows:
            print(f"{name:28} {seconds:>8.2f}  {note}")
        print(f"{'TOTAL':28} {sum(r[1] for r in self.rows):>8.2f}")


def task_rules(engine: Any, task_id: str) -> list[dict[str, Any]]:
    """The task's own rules, as the job reads them; none when the engine cannot say."""
    try:
        body = engine.get(f"/api/v2/tasks/{task_id}", {})
    except (SystemExit, Exception):  # noqa: BLE001  (the run goes on without them)
        return []
    rules = body.get("rules") if isinstance(body, dict) else None
    return [r for r in rules if isinstance(r, dict)] if isinstance(rules, list) else []


def budget_line(whole: list[Any], reasons: list[str]) -> dict[str, int]:
    """How the input budget fell: the traces picked and shown, the longest outline,
    and the limits."""
    texts = outline.fit_outlines(whole, reasons=reasons)
    return {
        "picked": len(whole),
        "shown": len(texts),
        "longest_outline_chars": max((len(t) for t in texts), default=0),
        "trace_limit": outline.TRACE_CHARS,
        "traces_limit": outline.TRACES_CHARS,
        "tools_limit": outline.TOOLS_CHARS,
    }


def _print_sizes(title: str, blanks: Mapping[str, str]) -> None:
    print(f"{title}:")
    for name, text in blanks.items():
        print(f"  {name:14} {_size(text)}")
    print(f"  {'all':14} {_size(''.join(blanks.values()))}")


def run(args: argparse.Namespace) -> None:
    key = os.environ.get(KEY_ENV)
    if not key:
        raise SystemExit(f"Set {KEY_ENV} to an API key of the GenAI Engine.")
    session_id = str(uuid.uuid4())
    engine = Engine(os.environ.get(BASE_URL_ENV) or DEFAULT_BASE_URL, key, session_id)
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=args.days)
    timer = Timer()

    began = time.time()
    asked = start
    window, count, start = read.read_widening_window(
        engine.get, args.task_id, start, end
    )
    traces = window[: args.traces]
    guardrail_traces = (
        read.count_traces(engine.get, args.task_id, start, end, span_types="GUARDRAIL")
        if count
        else 0
    )
    timer.timed("read: trace list", began, f"{len(traces)} of {count} traces")
    if not traces:
        raise SystemExit("No traces in the window for this task.")
    began = time.time()
    spans = read.read_span_rows(engine.get, args.task_id, traces, end)
    timer.timed("read: span rows", began, f"{len(spans)} spans")
    began = time.time()
    tallies = outline.tally(traces, spans)
    tallies.window = read.window_line(asked, start, end)
    chosen = outline.choose(tallies, args.picked)
    picked = [trace_id for trace_id, _ in chosen]
    timer.timed("count and pick", began, f"{len(tallies.tool_sets)} tool sets")
    began = time.time()
    whole = list(read.read_whole_traces(engine.get, picked).values())
    timer.timed("read: whole traces", began, f"{len(whole)} traces")
    began = time.time()
    declared = outline.read_declared(whole)
    blanks = outline.understand_blanks(
        tallies,
        declared,
        whole,
        [why for _, why in chosen],
    )
    timer.timed("outline", began)
    # As the job does: no model is asked about traces that record nothing.
    empty = outline.nothing_to_show(tallies, declared, whole)

    result: dict[str, Any] = {
        "task_id": args.task_id,
        "scenario": args.scenario,
        "session_id": session_id,
        "window": tallies.window,
        "picked": [{"trace_id": i, "why": why} for i, why in chosen],
        "sizes": {name: len(text) for name, text in blanks.items()},
        "budget": budget_line(whole, [why for _, why in chosen]),
    }
    sizes: dict[str, Mapping[str, str]] = {"understand input": blanks}
    understanding: dict[str, Any] | None = None
    if empty:
        result["skipped"] = outline.NOT_ENOUGH_ACTIVITY
    if args.call_model and not empty:
        began = time.time()
        first = engine.run_prompt(UNDERSTAND_PROMPT, blanks)
        timer.timed("understand", began, _size("".join(blanks.values())))
        result["understand"] = first
        understanding = outline.parse_understanding(first["answer"])
        shown = result["budget"]["shown"]
        # As the job does: the follow-up runs only when not sure and when traces not
        # shown yet add a tool, an error, an agent path or an entry point.
        chosen_more = (
            outline.more_to_show(tallies, picked[:shown], args.more)
            if understanding is not None and understanding["sure"] is False
            else []
        )
        more_whole: list[Any] = []
        if understanding is not None and not understanding["sure"] and not chosen_more:
            # As the job does: said plainly, not passed over.
            result["follow_up"] = outline.NO_FURTHER_TRACES
        if chosen_more:
            began = time.time()
            more_ids = [trace_id for trace_id, _ in chosen_more]
            result["picked_more"] = [
                {"trace_id": i, "why": why} for i, why in chosen_more
            ]
            more_whole = list(read.read_whole_traces(engine.get, more_ids).values())
            more_blanks = outline.understand_more_blanks(
                tallies,
                shown,
                json.dumps(first["answer"]),
                more_whole,
                reasons=[why for _, why in chosen_more],
            )
            timer.timed("read: more traces", began, f"{len(more_whole)} traces")
            sizes["understand_more input"] = more_blanks
            began = time.time()
            second = engine.run_prompt(UNDERSTAND_MORE_PROMPT, more_blanks)
            timer.timed(
                "understand_more",
                began,
                _size("".join(more_blanks.values())),
            )
            result["understand_more"] = second
            understanding = (
                outline.parse_understanding(second["answer"]) or understanding
            )
        began = time.time()
        recommend_blanks = outline.recommend_blanks(
            understanding or {},
            tallies,
            calls_validate=guardrail_traces > 0,
            policies="",
            rules=task_rules(engine, args.task_id),
            whole_traces=[*whole, *more_whole],
        )
        sizes["recommendation input"] = recommend_blanks
        recommendation = engine.run_prompt(RECOMMENDATION_PROMPT, recommend_blanks)
        timer.timed(
            "recommend",
            began,
            _size("".join(recommend_blanks.values())),
        )
        result["recommendation"] = recommendation
        # As the job does: the items only the organization can set up are not the
        # model's; they are worth considering.
        result["organization_only"] = {
            key: "consider" for key in outline.ORGANIZATION_ONLY
        }
    result["bytes_by_address"] = dict(engine.bytes_by_address)

    timer.print()
    print(f"\n{tallies.window}")
    print(f"read from the engine: {engine.bytes_read / 1e6:.1f} MB")
    for address, size in engine.bytes_by_address.items():
        print(f"  {address:28} {size / 1e6:>8.2f} MB")
    print(f"\ntraces picked ({len(chosen)}):")
    for trace_id, why in chosen:
        print(f"  {trace_id}  {why}")
    for trace in result.get("picked_more") or []:
        print(f"  {trace['trace_id']}  {trace['why']} (follow-up)")
    print(f"\nbudget: {result['budget']}")
    for title, texts in sizes.items():
        _print_sizes(title, texts)
    for step in ("understand", "understand_more", "recommendation"):
        if step in result:
            print(f"\n{step}:")
            print(json.dumps(result[step], indent=2))
    if result.get("follow_up"):
        print(f"\nfollow-up: none. {result['follow_up']}")
    if empty:
        print(f"\n{outline.NOT_ENOUGH_ACTIVITY} No model was called.")
    elif not args.call_model:
        print("\nNo model was called (run with --call-model to call it).")
    if args.out:
        folder = Path(args.out)
        folder.mkdir(parents=True, exist_ok=True)
        name = args.scenario or args.task_id
        (folder / f"{name}.understand_input.txt").write_text(
            outline.understand_input_text(blanks),
        )
        (folder / f"{name}.json").write_text(json.dumps(result, indent=2))
        print(f"\nWritten to {folder / name}.json")


def score_one(result: Mapping[str, Any], key: Mapping[str, Any]) -> dict[str, Any]:
    """One agent's recommendation against its answer key. A check the key says the
    agent already runs counts as a miss when it is recommended again."""
    answer = (result.get("recommendation") or {}).get("answer") or {}
    strengths = {
        item.get("key"): item.get("strength")
        for item in answer.get("items") or []
        if isinstance(item, dict)
    }
    strengths.update(result.get("organization_only") or {})
    already = [c for c in key.get("already_has") or [] if c in CODE_KEYS]

    def scored(codes: list[str]) -> list[str]:
        return [c for c in codes if c in CODE_KEYS and c not in already]

    should = scored(key.get("should") or [])
    should_not = scored(key.get("should_not") or [])
    return {
        "id": key["id"],
        # Every scored check's strength, for the key-disputed section.
        "strengths": {
            c: strengths.get(CODE_KEYS[c]) for c in sorted({*should, *should_not, *already})
        },
        "should_codes": should,
        "should_not_codes": should_not,
        "should": len(should),
        "recommended": sorted(
            c for c in should if strengths.get(CODE_KEYS[c]) == "recommended"
        ),
        "missed": {
            c: strengths.get(CODE_KEYS[c])
            for c in sorted(should)
            if strengths.get(CODE_KEYS[c]) != "recommended"
        },
        "should_not": len(should_not),
        "not_recommended": sorted(
            c for c in should_not if strengths.get(CODE_KEYS[c]) == "not_needed"
        ),
        "wrong": {
            c: strengths.get(CODE_KEYS[c])
            for c in sorted(should_not)
            if strengths.get(CODE_KEYS[c]) != "not_needed"
        },
        "already_in_place": sorted(already),
        "recommended_again": sorted(
            c for c in already if strengths.get(CODE_KEYS[c]) == "recommended"
        ),
    }


def _results(out: str) -> list[tuple[str, dict[str, Any]]]:
    """Every result in `out`, by its file's stem, in name order."""
    return [
        (path.stem, json.loads(path.read_text()))
        for path in sorted(Path(out).glob("*.json"))
    ]


def scores(keys_path: str, out: str) -> dict[str, dict[str, Any]]:
    """The score of every result in `out` that names a scenario of the keys, by task
    id (else the file's stem)."""
    keys = {s["id"]: s for s in json.loads(Path(keys_path).read_text())["scenarios"]}
    found: dict[str, dict[str, Any]] = {}
    for stem, result in _results(out):
        key = keys.get(result.get("scenario") or stem)
        if key and "recommendation" in result:
            found[str(result.get("task_id") or stem)] = score_one(result, key)
    return found


def parse_disputed(text: Optional[str]) -> frozenset[tuple[str, str]]:
    """`--disputed scenario:check,...` as (scenario, check code) pairs; a check code
    must be one the keys use for a catalog item."""
    pairs: set[tuple[str, str]] = set()
    for item in (text or "").split(","):
        if not item.strip():
            continue
        scenario, sep, code = item.strip().rpartition(":")
        if not sep or not scenario or code not in CODE_KEYS:
            raise SystemExit(
                f"--disputed takes scenario:check items; {item.strip()!r} is not one "
                f"(checks: {', '.join(sorted(CODE_KEYS))})",
            )
        pairs.add((scenario, code))
    return frozenset(pairs)


def _is_disputed(
    row: Mapping[str, Any], code: str, disputed: frozenset[tuple[str, str]]
) -> bool:
    return (row["id"], code) in disputed


def totals(
    rows: list[dict[str, Any]], disputed: frozenset[tuple[str, str]] = frozenset()
) -> dict[str, int]:
    """The ALL line's numbers over `rows`, the `disputed` items left out of every one."""

    def kept(row: Mapping[str, Any], codes: Any) -> list[str]:
        return [c for c in codes if not _is_disputed(row, c, disputed)]

    out = {
        "recommended": sum(len(kept(r, r["recommended"])) for r in rows),
        "should": sum(len(kept(r, r["should_codes"])) for r in rows),
        "not_recommended": sum(len(kept(r, r["not_recommended"])) for r in rows),
        "should_not": sum(len(kept(r, r["should_not_codes"])) for r in rows),
        "recommended_again": sum(len(kept(r, r["recommended_again"])) for r in rows),
        "already_in_place": sum(len(kept(r, r["already_in_place"])) for r in rows),
    }
    out["misses"] = sum(
        len(kept(r, r["missed"])) + len(kept(r, r["recommended_again"])) for r in rows
    )
    return out


def _all_line(label: str, t: Mapping[str, int]) -> str:
    return (
        f"{label:40} "
        f"{t['recommended']:>5} of {t['should']:<3} "
        f"{t['not_recommended']:>5} of {t['should_not']:<3} "
        f"{t['recommended_again']:>3} of {t['already_in_place']:<3}"
    )


def disputed_lines(
    rows: list[dict[str, Any]], disputed: frozenset[tuple[str, str]]
) -> list[str]:
    """One line per disputed item, in order: what the key says, the strength given,
    and whether the key's totals count it as a miss."""
    by_id = {r["id"]: r for r in rows}
    lines = []
    for scenario, code in sorted(disputed):
        row = by_id.get(scenario)
        if row is None:
            lines.append(f"    {scenario}:{code}  no result scored for this scenario")
            continue
        given = row["strengths"].get(code)
        if code in row["already_in_place"]:
            says, miss = "already in place", code in row["recommended_again"]
        elif code in row["should_codes"]:
            says, miss = "wanted", code in row["missed"]
        elif code in row["should_not_codes"]:
            says, miss = "unwanted", code in row["wrong"]
        else:
            lines.append(f"    {scenario}:{code}  not in this scenario's key")
            continue
        lines.append(
            f"    {scenario}:{code}  key: {says}; given: {given}; "
            + ("a miss by the key" if miss else "as the key says"),
        )
    return lines


def score(
    keys_path: str, out: str, disputed: frozenset[tuple[str, str]] = frozenset()
) -> None:
    rows = sorted(scores(keys_path, out).values(), key=lambda r: r["id"])
    if not rows:
        raise SystemExit(f"No result in {out} names a scenario of {keys_path}.")
    print(f"\n{'agent':40} {'recommended':>12} {'not needed':>11} {'again':>6}")
    for row in rows:
        print(
            f"{row['id']:40} "
            f"{len(row['recommended']):>5} of {row['should']:<3} "
            f"{len(row['not_recommended']):>5} of {row['should_not']:<3} "
            f"{len(row['recommended_again']):>3} of {len(row['already_in_place']):<3}",
        )
        print(f"    wanted and recommended:     {row['recommended']}")
        print(f"    wanted but not:             {row['missed']}")
        print(f"    unwanted but given:         {row['wrong']}")
        print(f"    already in place, given again: {row['recommended_again']}")
    keyed = totals(rows)
    print(_all_line("ALL", keyed))
    print(
        "misses, a check already in place recommended again counted as one: "
        f"{keyed['misses']}",
    )
    if disputed:
        # Reported apart, and both totals printed: the keys are never changed here.
        print(f"\nkey disputed ({len(disputed)}), each still counted in ALL above:")
        for line in disputed_lines(rows, disputed):
            print(line)
        apart = totals(rows, disputed)
        print(_all_line("ALL, disputed left out", apart))
        print(f"misses, disputed left out: {apart['misses']}")


def summary(result: Mapping[str, Any]) -> dict[str, Any]:
    """The values `--compare` sets beside an earlier run's, from one result."""
    steps = [s for s in ("understand", "understand_more", "recommendation") if s in result]
    understanding = None
    for step in ("understand_more", "understand"):
        if step in result:
            understanding = outline.parse_understanding(result[step].get("answer"))
            if understanding is not None:
                break
    return {
        "in_all_chars": sum((result.get("sizes") or {}).values()),
        "model_calls": len(steps),
        "followup_used": "understand_more" in result,
        "no_further_traces": bool(result.get("follow_up")),
        "sure_final": "" if understanding is None else understanding["sure"],
        "total_cost_usd": round(
            sum(float(result[s].get("cost") or 0) for s in steps), 5
        ),
        "skipped": bool(result.get("skipped")),
    }


COMPARED = ("in_all_chars", "model_calls", "followup_used", "sure_final", "total_cost_usd")


def compare(csv_path: str, out: str, keys_path: Optional[str] = None) -> None:
    """For each result in `out`, the earlier run's values (`csv_path`, a row per agent
    by `task_id`) beside the new ones, a line each, in task id order."""
    with open(csv_path, newline="") as f:
        earlier = {row["task_id"]: row for row in csv.DictReader(f)}
    scored = scores(keys_path, out) if keys_path else {}
    new = {
        str(result.get("task_id") or stem): result for stem, result in _results(out)
    }
    totals = {"earlier": 0.0, "new": 0.0}
    for task_id in sorted(new):
        before = earlier.get(task_id, {})
        now = summary(new[task_id])
        name = before.get("name") or new[task_id].get("scenario") or task_id
        print(f"{task_id}  {name}")
        for field in COMPARED:
            print(f"    {field:16} {before.get(field, '-')!s:>10} -> {now[field]!s}")
        if now["skipped"]:
            print(f"    {'skipped':16} {'':>10}    {outline.NOT_ENOUGH_ACTIVITY}")
        if task_id in scored:
            row = scored[task_id]
            was = (
                f"{before.get('wanted_recommended', '-')}/{before.get('wanted_total', '-')}"
                f" {before.get('unwanted_not_recommended', '-')}/"
                f"{before.get('unwanted_total', '-')}"
            )
            print(
                f"    {'score':16} {was:>10} -> {len(row['recommended'])}/{row['should']}"
                f" {len(row['not_recommended'])}/{row['should_not']}"
                f"  again {len(row['recommended_again'])}/{len(row['already_in_place'])}",
            )
        totals["earlier"] += float(before.get("total_cost_usd") or 0)
        totals["new"] += now["total_cost_usd"]
    print(
        f"cost of these agents: {totals['earlier']:.3f} -> {totals['new']:.3f} dollars",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("task_id", nargs="?", help="the agent's task in the engine")
    parser.add_argument("--call-model", action="store_true")
    parser.add_argument("--out", help="folder the answers are written to")
    parser.add_argument("--scenario", help="the agent's id in the answer keys")
    parser.add_argument("--score", metavar="KEYS_JSON")
    parser.add_argument("--compare", metavar="EARLIER_RESULTS_CSV")
    parser.add_argument(
        "--disputed",
        metavar="SCENARIO:CHECK,...",
        help="with --score: key items reported apart, both totals printed",
    )
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--traces", type=int, default=read.MAX_TRACES)
    parser.add_argument("--picked", type=int, default=outline.PICKED_TRACES)
    parser.add_argument("--more", type=int, default=outline.MORE_TRACES)
    args = parser.parse_args()
    if not args.task_id and not args.score and not args.compare:
        parser.error("give a task id, or --score or --compare with --out")
    if (args.score or args.compare) and not args.out:
        parser.error("--score and --compare read the results in --out")
    if args.disputed and (not args.score or args.compare):
        parser.error("--disputed goes with --score, without --compare")
    if args.task_id:
        run(args)
    if args.compare:
        compare(args.compare, args.out, args.score)
    elif args.score:
        score(args.score, args.out, parse_disputed(args.disputed))


if __name__ == "__main__":
    main()
