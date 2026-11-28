import json
from pathlib import Path


def test_agent_evaluation_cases_are_valid_and_cover_required_routes():
    cases_path = Path(__file__).parents[1] / "evals" / "agent_cases.jsonl"
    cases = [json.loads(line) for line in cases_path.read_text(encoding="utf-8").splitlines()]
    by_id = {case["id"]: case for case in cases}

    assert len(by_id) == len(cases)
    assert {"general-chat", "game-mechanic", "latest-patch", "mechanic-and-patch"} <= set(by_id)
    for case in cases:
        assert case["question"].strip()
        assert set(case["expected_tools"]) <= {"search_local_docs", "web_search"}
        assert case["checks"]

    assert by_id["general-chat"]["expected_tools"] == []
    assert set(by_id["mechanic-and-patch"]["expected_tools"]) == {
        "search_local_docs",
        "web_search",
    }
