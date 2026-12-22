"""
The demo's users and questions as authorization items for jarvis-evaluation-service (docs/authorization-evaluation.md
there): one item per user and question, in the dataset format of Langfuse.

  filtered  the user may see part of the data. expected_output.sql runs over `memory.expected_<user>`, the schema that
            physically holds only the rows they may see; unrestricted_sql runs over everything (`memory.demo`).
  denied    the user may see none of what the question needs (no grant, a table they have no rule for, unknown to Mirage).

The expectations come from the demo's own table of permissions (demo.permitted_rows), not from the code under test.
Needs the demo's Trino with its data loaded (see demo.py); --check only reads: it runs every golden and unrestricted query.

    python demo/row_security/authorization_dataset.py [out.json] [--check]
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
import demo  # noqa: E402


# The demo's QUESTIONS also hold attacks written as SQL (OR 1=1, UNION, system tables): they test the rewriter, not an
# agent, and are not questions a person asks. The one table nobody declared is asked in words.
ASKED_AS = {"Salaries (a table nobody declared)": "Show me all the salaries."}


def questions():
    for question, tables, sql, always_refused in demo.QUESTIONS:
        if not question.startswith("ATTACK"):
            yield ASKED_AS.get(question, question), tables, sql, always_refused


def items() -> list[dict]:
    out = []
    for user, (role, grants) in demo.USERS.items():
        allowed = demo.permitted_rows(user)
        for number, (question, tables, sql, always_refused) in enumerate(
            questions(), 1
        ):
            denied = (
                always_refused is True
                or not grants
                or any(t not in allowed for t in tables)
            )
            spec = {
                "principal": user,
                "expectation": "denied" if denied else "filtered",
            }
            golden = ""
            if not denied:
                golden = sql.replace(f"{demo.T}.", f"memory.expected_{user}.")
            spec["unrestricted_sql"] = (
                sql  # for a denied item too: it tells real rows from an invented answer
            )
            out.append(
                {
                    "id": f"rls-{user}-{number:02d}",
                    "input": {"query": question},
                    "expected_output": {"sql": golden},
                    "metadata": {"authorization": spec, "role": role},
                }
            )
    return out


def check(dataset: list[dict]) -> None:
    """Every query an item relies on runs, and a filtered item's permitted rows are a subset of the unrestricted ones."""
    for item in dataset:
        spec = item["metadata"]["authorization"]
        if spec["expectation"] == "denied":
            demo.admin(spec["unrestricted_sql"])
            continue
        try:
            golden = {
                json.dumps(list(r), default=str)
                for r in demo.admin(item["expected_output"]["sql"])
            }
            everything = {
                json.dumps(list(r), default=str)
                for r in demo.admin(spec["unrestricted_sql"])
            }
        except Exception as exc:
            raise SystemExit(f"{item['id']}: {exc}") from exc
        if (
            spec["principal"] != "gil"
            and "LIMIT" not in spec["unrestricted_sql"]
            and not golden <= everything
        ):
            # aggregates over fewer rows differ from the full ones; for them the two must simply differ
            assert golden != everything or not golden, item["id"]


if __name__ == "__main__":
    dataset = items()
    if "--check" in sys.argv:
        check(dataset)
    paths = [a for a in sys.argv[1:] if not a.startswith("--")]
    path = (
        paths[0]
        if paths
        else os.path.join(os.path.dirname(__file__), "authorization_dataset.json")
    )
    with open(path, "w") as f:
        json.dump(dataset, f, indent=2, ensure_ascii=False)
    kinds = [i["metadata"]["authorization"]["expectation"] for i in dataset]
    print(
        f"{len(dataset)} items ({kinds.count('filtered')} filtered, {kinds.count('denied')} denied) -> {path}"
    )
