"""Run the real agent against the small route-selection evaluation set.

This command calls the configured OpenAI model and can incur API charges.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from discord_ai_bot.agent import Agent
from discord_ai_bot.config import load_settings
from discord_ai_bot.rag import RAG


async def run(cases_path: Path) -> list[dict[str, object]]:
    settings = load_settings()
    settings.validate_runtime()
    agent = Agent(settings, RAG(settings))
    cases = [
        json.loads(line)
        for line in cases_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    results = []
    for case in cases:
        result = await agent.run(case["question"])
        expected = set(case["expected_tools"])
        actual = set(result.tool_calls)
        matches = actual == expected
        results.append(
            {
                "id": case["id"],
                "expected_tools": sorted(expected),
                "actual_tools": sorted(actual),
                "matches": matches,
                "answer": result.text,
            }
        )
        print(
            f"{'PASS' if matches else 'FAIL'} {case['id']}: "
            f"expected={sorted(expected)} actual={sorted(actual)}"
        )
    return results


def main() -> int:
    default_cases = Path(__file__).with_name("agent_cases.jsonl")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=default_cases)
    parser.add_argument("--output", type=Path, help="Optional path to write JSON results")
    args = parser.parse_args()

    results = asyncio.run(run(args.cases))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    passed = sum(bool(result["matches"]) for result in results)
    print(f"\nRoute match: {passed}/{len(results)}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
