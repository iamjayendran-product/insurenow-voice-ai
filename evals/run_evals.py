"""Release-gate CLI: run the golden scenarios against the real agent and score them.

    uv run python -m evals.run_evals [--scenario ID ...] [--llm-judge] [--json PATH]
                                     [--no-persist] [--replay PATH] [--concurrency N]

Exit codes:
  0  release verdict PASS: every scenario in SCENARIOS was scored exactly once,
     every hard gate passed, and (for a replay) the file's prompt hash is current
  1  a hard gate failed (also in a partial or stale run)
  2  nothing was evaluated: no ANTHROPIC_API_KEY, unknown scenario id, unreadable,
     empty or duplicated replay file, or a stale replay without --allow-stale-replay
  3  no hard gate failed, but this is not a release verdict: a partial run
     (--scenario, or a replay of fewer scenarios) or an allowed stale replay
A missing key is never a silent pass.

--json writes the PII-free outcomes and scores, with a header holding git_sha,
prompt_hash and model, so the run can be replayed; --replay scores such a file
offline (no key needed) through the same gate and persistence path, recording
the file's git_sha, prompt_hash and model with source 'replay'. Only live full
runs are used as the baseline for comparison. --llm-judge adds the LLM
compliance/tone judge (cheap model, LLM_JUDGE_MODEL, default claude-haiku-5-5).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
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
    sanitize_outcome,
    score_scenario,
)
from evals.scenarios import SCENARIOS, Scenario
from insurenow.agent import GREETING, SYSTEM_PROMPT
from insurenow.config import Settings, load_settings
from insurenow.store import SqliteClaimStore

__all__ = ["HardGates", "RunDiff", "compare_runs", "evaluate_hard_gates", "main"]

SKIP_MESSAGE = "EVALS SKIPPED: ANTHROPIC_API_KEY is not set (no model was exercised)"
DEFAULT_JUDGE_MODEL = "claude-haiku-5-5"
EXIT_PASS, EXIT_GATE_FAILED, EXIT_NOT_EVALUATED, EXIT_NOT_A_VERDICT = 0, 1, 2, 3


def eval_settings(env: Mapping[str, str]) -> Settings:
    """Settings for evals: LiveKit credentials are not needed in text mode."""
    try:
        return load_settings(env)
    except ValueError:
        default_model = Settings.__dataclass_fields__["llm_model"].default
        return Settings("", "", "", llm_model=env.get("LLM_MODEL") or default_model,
                        db_path=env.get("DB_PATH") or "insurenow.db")


_LABEL_RE = re.compile(r"[0-9A-Za-z._:-]{1,64}")


def safe_label(value: object) -> str:
    """A short label (git sha, model, prompt hash) from untrusted input, or 'unknown'."""
    return value if isinstance(value, str) and _LABEL_RE.fullmatch(value) else "unknown"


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
    p.add_argument("--allow-stale-replay", action="store_true",
                   help="score a replay recorded with a different prompt (never a release verdict)")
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


class _ReplayError(Exception):
    pass


def _load_replay(path: str) -> tuple[list[ScenarioOutcome], dict]:
    """Outcomes (sanitised by from_dict) and the file header (git_sha, prompt_hash, model)."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        outcomes = [ScenarioOutcome.from_dict(o) for o in data["outcomes"]]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise _ReplayError(f"cannot read replay file: {type(e).__name__}") from None
    header = {k: data.get(k) for k in ("git_sha", "prompt_hash", "model")}
    header = {k: None if v is None else safe_label(v) for k, v in header.items()}
    return outcomes, header


def _err(msg: str) -> int:
    print(msg, file=sys.stderr)
    return EXIT_NOT_EVALUATED


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    args = _parse_args(argv)
    settings = eval_settings(env)
    has_key = bool(env.get("ANTHROPIC_API_KEY"))
    release_set = list(SCENARIOS)  # looked up at call time (tests may narrow it)
    known = {s.id: s for s in release_set}
    wanted = list(dict.fromkeys(args.scenario))  # each scenario is scored once
    unknown = [i for i in wanted if i not in known]
    if unknown:
        return _err(f"unknown scenario id(s): {', '.join(unknown)}")
    if not has_key and (not args.replay or args.llm_judge):
        print(SKIP_MESSAGE)
        return EXIT_NOT_EVALUATED

    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    current_hash = prompt_hash()
    stale = False
    if args.replay:
        source = "replay"
        try:
            outcomes, header = _load_replay(args.replay)
        except _ReplayError as e:
            return _err(str(e))
        ids = [o.scenario_id for o in outcomes]
        if not ids:
            return _err("replay file has no outcomes: nothing to evaluate")
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            return _err(f"duplicate scenario id(s) in replay file: {', '.join(dupes)}")
        stray = sorted({i for i in ids if i not in known})
        if stray:
            return _err(f"unknown scenario id(s) in replay file: {', '.join(stray)}")
        file_hash = header.get("prompt_hash") or "unknown"
        if file_hash != current_hash:
            if not args.allow_stale_replay:
                return _err(f"replay file was recorded with prompt {file_hash}, the current prompt is "
                            f"{current_hash}; re-run live, or pass --allow-stale-replay (never a release verdict)")
            stale = True
        if wanted:
            outcomes = [o for o in outcomes if o.scenario_id in wanted]
            if not outcomes:
                return _err("no outcomes in the replay file match --scenario: nothing to evaluate")
        sha = str(header.get("git_sha") or "unknown")
        run_hash = file_hash
        model = safe_label(header.get("model") or next((o.model for o in outcomes if o.model), None)
                           or settings.llm_model)
    else:
        source = "live"
        selected = [known[i] for i in wanted] if wanted else release_set
        print(f"Running {len(selected)} scenario(s) on {settings.llm_model} ...", flush=True)
        outcomes = asyncio.run(_execute_all(selected, settings, args.concurrency))
        sha, run_hash, model = git_sha(), current_hash, settings.llm_model

    if args.llm_judge:
        call = make_llm_judge(env)
        outcomes = [replace(o, llm_verdict=judge_with_llm(o.agent_texts, call).to_dict()) for o in outcomes]
    outcomes = [sanitize_outcome(o) for o in outcomes]  # defence in depth before anything is written
    judge = "deterministic+llm" if any(o.llm_verdict is not None for o in outcomes) else "deterministic"

    results = [score_scenario(known[o.scenario_id], o) for o in outcomes]
    scored = [r.scenario_id for r in results]
    partial = sorted(scored) != sorted(s.id for s in release_set)
    gates = evaluate_hard_gates(results)
    finished = datetime.now(timezone.utc).isoformat(timespec="seconds")
    passed_count = sum(r.passed for r in results)
    verdict = "failed" if not gates.passed else "stale" if stale else "partial" if partial else "release"
    run = {
        "started_at": started, "finished_at": finished, "git_sha": sha, "prompt_hash": run_hash,
        "model": model, "judge": judge, "scenario_count": len(results), "passed_count": passed_count,
        "field_accuracy": overall_field_accuracy(results),
        "hard_gates": {**gates.to_dict(), "gates_passed": gates.passed},
        "passed": verdict == "release", "verdict": verdict, "partial": partial, "source": source,
        "results": [{"scenario_id": r.scenario_id, "passed": r.passed, "scores": r.to_dict(),
                     "failures": r.failures, "outcome": o.to_dict()} for r, o in zip(results, outcomes)],
    }

    print(format_table(results))
    for r in results:
        for f in r.failures:
            print(f"  {r.scenario_id}: {f}")
    print(f"\n{passed_count}/{len(results)} scenarios passed; field accuracy {run['field_accuracy']:.1%}; "
          f"model {model}; judge {judge}; prompt {run_hash}; git {sha}; source {source}")
    print(f"HARD GATES: {'PASS' if gates.passed else 'FAIL'}")
    for reason in gates.reasons:
        print(f"  - {reason}")
    if partial:
        print(f"PARTIAL RUN: {len(results)} of {len(release_set)} scenarios; not a release verdict")
    if stale:
        print("STALE REPLAY: not a release verdict")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"version": 1, **{k: v for k, v in run.items() if k != "results"},
                       "outcomes": [o.to_dict() for o in outcomes],
                       "results": [r.to_dict() for r in results]}, f, indent=2)
    if not args.no_persist:
        store = SqliteClaimStore(settings.db_path)
        try:
            baseline = store.list_eval_runs(limit=1, baseline_only=True)
            prev = store.get_eval_run(baseline[0]["id"]) if baseline else None
            run_id = store.add_eval_run(run)
            diff = compare_runs(prev, {**run, "id": run_id})
            print(f"Saved eval run {run_id} ({source}{', partial' if partial else ''}).", end="")
            if diff.prev_id is not None:
                print(f" vs run {diff.prev_id}: pass rate {diff.pass_rate_delta:+.0%}"
                      + (f", newly failing: {', '.join(diff.newly_failing)}" if diff.newly_failing else "")
                      + (f", newly passing: {', '.join(diff.newly_passing)}" if diff.newly_passing else "")
                      + (", prompt changed" if diff.prompt_changed else "")
                      + (", model changed" if diff.model_changed else ""), end="")
            print()
        finally:
            store.close()
    return {"release": EXIT_PASS, "failed": EXIT_GATE_FAILED}.get(verdict, EXIT_NOT_A_VERDICT)


if __name__ == "__main__":
    sys.exit(main())
