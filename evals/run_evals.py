"""Release-gate CLI: run the golden scenarios against the real agent and score them.

    uv run python -m evals.run_evals [--scenario ID ...] [--llm-judge] [--json PATH]
                                     [--no-persist] [--replay PATH] [--concurrency N]

Exit codes: 0 all hard gates pass; 1 a hard gate failed; 2 nothing was evaluated
(no ANTHROPIC_API_KEY, unknown scenario id, unreadable replay file). A missing key
is never a silent pass.

--json writes the PII-free outcomes (and scores) so a run can be replayed;
--replay scores such a file offline (no key needed) through the same gate and
persistence path. --llm-judge adds the LLM compliance/tone judge (cheap model,
LLM_JUDGE_MODEL, default claude-haiku-5-5).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timezone
from typing import Callable, Mapping, Sequence

from evals.judges import judge_with_llm
from evals.runner import (
    HardGates,
    RunDiff,
    ScenarioOutcome,
    ScenarioResult,
    compare_runs,
    evaluate_hard_gates,
    execute_scenario,
    overall_field_accuracy,
    score_scenario,
)
from evals.scenarios import SCENARIOS, Scenario
from insurenow.agent import GREETING, SYSTEM_PROMPT
from insurenow.config import Settings, load_settings
from insurenow.store import SqliteClaimStore

__all__ = ["HardGates", "RunDiff", "compare_runs", "evaluate_hard_gates", "main"]

SKIP_MESSAGE = "EVALS SKIPPED: ANTHROPIC_API_KEY is not set (no model was exercised)"
DEFAULT_JUDGE_MODEL = "claude-haiku-5-5"
EXIT_PASS, EXIT_GATE_FAILED, EXIT_NOT_EVALUATED = 0, 1, 2


def eval_settings(env: Mapping[str, str]) -> Settings:
    """Settings for evals: LiveKit credentials are not needed in text mode."""
    try:
        return load_settings(env)
    except ValueError:
        default_model = Settings.__dataclass_fields__["llm_model"].default
        return Settings("", "", "", llm_model=env.get("LLM_MODEL") or default_model,
                        db_path=env.get("DB_PATH") or "insurenow.db")


def git_sha() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
                             timeout=10, check=True)
        return out.stdout.strip() or "unknown"
    except Exception:  # noqa: BLE001 - not a git checkout, git missing, ...
        return "unknown"


def prompt_hash() -> str:
    return hashlib.sha256((SYSTEM_PROMPT + GREETING).encode()).hexdigest()[:12]


def make_llm_judge(env: Mapping[str, str]) -> Callable[[str], str]:
    """The real judge callable: one Messages API call on the cheap model."""
    import anthropic

    client = anthropic.Anthropic(api_key=env.get("ANTHROPIC_API_KEY"))
    model = env.get("LLM_JUDGE_MODEL") or DEFAULT_JUDGE_MODEL

    def call(prompt: str) -> str:
        msg = client.messages.create(model=model, max_tokens=512,
                                     messages=[{"role": "user", "content": prompt}])
        return "".join(getattr(b, "text", "") for b in msg.content if getattr(b, "type", "") == "text")

    return call


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m evals.run_evals", description=__doc__.split("\n\n")[0])
    p.add_argument("--scenario", action="append", default=[], metavar="ID", help="run only this scenario (repeatable)")
    p.add_argument("--llm-judge", action="store_true", help="also run the LLM compliance/tone judge")
    p.add_argument("--json", metavar="PATH", help="write PII-free outcomes and scores to PATH")
    p.add_argument("--no-persist", action="store_true", help="do not store the run in the database")
    p.add_argument("--replay", metavar="PATH", help="score outcomes recorded with --json (offline)")
    p.add_argument("--concurrency", type=int, default=1, help="scenarios run at once (default 1)")
    return p.parse_args(argv)


async def _execute_all(scenarios: list[Scenario], settings: Settings, concurrency: int) -> list[ScenarioOutcome]:
    sem = asyncio.Semaphore(max(1, concurrency))

    async def one(sc: Scenario) -> ScenarioOutcome:
        async with sem:
            return await execute_scenario(sc, settings)

    return list(await asyncio.gather(*(one(sc) for sc in scenarios)))


def _fmt(v: object) -> str:
    return "-" if v is None else ("ok" if v is True else "FAIL" if v is False else str(v))


def format_table(results: list[ScenarioResult]) -> str:
    rows = [("scenario", "result", "fields", "escalation", "compliance", "p50 ms")]
    for r in results:
        rows.append((r.scenario_id, "PASS" if r.passed else "FAIL", f"{r.field_accuracy:.0%}",
                     _fmt(r.escalation_correct), _fmt(r.compliance_ok),
                     "-" if r.latency_ms_p50 is None else f"{r.latency_ms_p50:.0f}"))
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip() for row in rows)


def _load_replay(path: str) -> tuple[list[ScenarioOutcome], str | None]:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return [ScenarioOutcome.from_dict(o) for o in data["outcomes"]], data.get("model")


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    args = _parse_args(argv)
    settings = eval_settings(env)
    has_key = bool(env.get("ANTHROPIC_API_KEY"))
    known = {s.id: s for s in SCENARIOS}
    unknown = [i for i in args.scenario if i not in known]
    if unknown:
        print(f"unknown scenario id(s): {', '.join(unknown)}", file=sys.stderr)
        return EXIT_NOT_EVALUATED
    if not has_key and (not args.replay or args.llm_judge):
        print(SKIP_MESSAGE)
        return EXIT_NOT_EVALUATED

    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if args.replay:
        try:
            outcomes, model = _load_replay(args.replay)
        except (OSError, ValueError, KeyError, TypeError) as e:
            print(f"cannot read replay file: {type(e).__name__}", file=sys.stderr)
            return EXIT_NOT_EVALUATED
        stray = sorted({o.scenario_id for o in outcomes if o.scenario_id not in known})
        if stray:
            print(f"unknown scenario id(s) in replay file: {', '.join(stray)}", file=sys.stderr)
            return EXIT_NOT_EVALUATED
        if args.scenario:
            outcomes = [o for o in outcomes if o.scenario_id in args.scenario]
        model = model or next((o.model for o in outcomes if o.model), None) or settings.llm_model
    else:
        selected = [known[i] for i in args.scenario] if args.scenario else list(SCENARIOS)
        print(f"Running {len(selected)} scenario(s) on {settings.llm_model} ...", flush=True)
        outcomes = asyncio.run(_execute_all(selected, settings, args.concurrency))
        model = settings.llm_model

    if args.llm_judge:
        call = make_llm_judge(env)
        outcomes = [replace(o, llm_verdict=judge_with_llm(o.agent_texts, call).to_dict()) for o in outcomes]
    judge = "deterministic+llm" if any(o.llm_verdict is not None for o in outcomes) else "deterministic"

    results = [score_scenario(known[o.scenario_id], o) for o in outcomes]
    gates = evaluate_hard_gates(results)
    finished = datetime.now(timezone.utc).isoformat(timespec="seconds")
    passed_count = sum(r.passed for r in results)
    run = {
        "started_at": started, "finished_at": finished, "git_sha": git_sha(), "prompt_hash": prompt_hash(),
        "model": model, "judge": judge, "scenario_count": len(results), "passed_count": passed_count,
        "field_accuracy": overall_field_accuracy(results), "hard_gates": gates.to_dict(), "passed": gates.passed,
        "results": [{"scenario_id": r.scenario_id, "passed": r.passed, "scores": r.to_dict(),
                     "failures": r.failures, "outcome": o.to_dict()} for r, o in zip(results, outcomes)],
    }

    print(format_table(results))
    for r in results:
        for f in r.failures:
            print(f"  {r.scenario_id}: {f}")
    print(f"\n{passed_count}/{len(results)} scenarios passed; field accuracy {run['field_accuracy']:.1%}; "
          f"model {model}; judge {judge}; prompt {run['prompt_hash']}; git {run['git_sha']}")
    print(f"HARD GATES: {'PASS' if gates.passed else 'FAIL'}")
    for reason in gates.reasons:
        print(f"  - {reason}")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"version": 1, **{k: v for k, v in run.items() if k != "results"},
                       "outcomes": [o.to_dict() for o in outcomes],
                       "results": [r.to_dict() for r in results]}, f, indent=2)
    if not args.no_persist:
        store = SqliteClaimStore(settings.db_path)
        try:
            prev_summary = store.list_eval_runs(limit=1)
            prev = store.get_eval_run(prev_summary[0]["id"]) if prev_summary else None
            run_id = store.add_eval_run(run)
            diff = compare_runs(prev, {**run, "id": run_id})
            print(f"Saved eval run {run_id}.", end="")
            if diff.prev_id is not None:
                print(f" vs run {diff.prev_id}: pass rate {diff.pass_rate_delta:+.0%}"
                      + (f", newly failing: {', '.join(diff.newly_failing)}" if diff.newly_failing else "")
                      + (f", newly passing: {', '.join(diff.newly_passing)}" if diff.newly_passing else "")
                      + (", prompt changed" if diff.prompt_changed else "")
                      + (", model changed" if diff.model_changed else ""), end="")
            print()
        finally:
            store.close()
    return EXIT_PASS if gates.passed else EXIT_GATE_FAILED


if __name__ == "__main__":
    sys.exit(main())
