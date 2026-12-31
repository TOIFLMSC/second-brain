"""Small isolated trials. No model-supplied code, workload, paths or requests."""

import ast
import re
from statistics import median
from textwrap import dedent
from time import perf_counter_ns
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

Label = Annotated[str, Field(min_length=1, max_length=72)]


class Row(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    before: Label
    after: Label
    hint: Label | None


class Trial(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    kind: Literal["screen", "concept", "membership", "lookup", "deduplicate"]
    ref: int
    evidence: Annotated[str, Field(min_length=10, max_length=150)]
    scenario: Label
    rows: list[Row] = Field(max_length=4)


def lookup_by_key(node: ast.Call) -> bool:
    # next((value for key, value in pairs if key == query), None)
    if (not isinstance(node.func, ast.Name) or node.func.id != "next" or node.keywords
            or len(node.args) != 2 or not isinstance(node.args[1], ast.Constant) or node.args[1].value is not None):
        return False
    stream = node.args[0]
    if not isinstance(stream, ast.GeneratorExp) or len(stream.generators) != 1:
        return False
    loop = stream.generators[0]
    if (not isinstance(loop.target, ast.Tuple) or len(loop.target.elts) != 2 or len(loop.ifs) != 1
            or loop.is_async or not isinstance(loop.iter, (ast.Name, ast.Attribute, ast.List, ast.Tuple))):
        return False
    key, value = loop.target.elts
    match = loop.ifs[0]
    if not (isinstance(key, ast.Name) and isinstance(value, ast.Name) and isinstance(stream.elt, ast.Name)
            and stream.elt.id == value.id and value.id != key.id and isinstance(match, ast.Compare)
            and len(match.ops) == 1 and isinstance(match.ops[0], ast.Eq)):
        return False
    left, right = match.left, match.comparators[0]
    return (isinstance(left, ast.Name) and isinstance(right, ast.Name)
            and key.id in {left.id, right.id} and left.id != right.id and value.id not in {left.id, right.id})


def supports(trial: Trial) -> bool:
    """Match a cited baseline, without evaluating it or claiming runtime types."""
    example = trial.evidence.strip()
    if trial.kind == "screen":
        return bool(re.search(r"<[a-zA-Z][\w.:_-]*(?:\s|/?>)", example)
                    or any(len(r.before.strip()) >= 3 and any(
                        quote + r.before + quote in example for quote in ("'", '"', "\x60")
                    ) for r in trial.rows))
    try:
        tree = ast.parse(dedent(trial.evidence).strip())
    except (SyntaxError, ValueError, RecursionError):
        return False
    for node in ast.walk(tree):
        if trial.kind == "membership":
            if (isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.In)
                    and isinstance(node.comparators[0], (ast.Name, ast.Attribute, ast.List, ast.Tuple))):
                return True
        elif trial.kind == "lookup" and isinstance(node, ast.Call) and lookup_by_key(node):
            return True
        elif trial.kind == "deduplicate" and isinstance(node, ast.If):
            cond = node.test
            if (not isinstance(cond, ast.Compare) or len(cond.ops) != 1
                    or not isinstance(cond.ops[0], ast.NotIn) or len(node.body) != 1):
                continue
            stmt = node.body[0]
            if (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)
                    and isinstance(stmt.value.func, ast.Attribute) and stmt.value.func.attr == "append"
                    and ast.dump(stmt.value.func.value) == ast.dump(cond.comparators[0])
                    and len(stmt.value.args) == 1 and ast.dump(stmt.value.args[0]) == ast.dump(cond.left)):
                return True
    return False


def benchmark(kind: str) -> dict:
    """Measure complete batches, including creation of any auxiliary structure."""
    size, count, runs = 1024, 256, 9
    keys = [f"item-{i}" for i in range(size)]
    records = list(zip(keys, range(size), strict=True))
    queries = [f"item-{(i * 37) % (size + 128)}" for i in range(count)]
    stream = keys + queries
    if kind not in {"lookup", "membership", "deduplicate"}:
        raise ValueError("Unknown experiment")

    def baseline() -> list:
        if kind == "lookup":
            return [next((v for k, v in records if k == q), None) for q in queries]
        if kind == "membership":
            return [q in keys for q in queries]
        unique: list[str] = []
        for value in stream:
            if value not in unique:
                unique.append(value)
        return unique

    def variant() -> list:
        if kind == "lookup":
            index = dict(records)
            return [index.get(q) for q in queries]
        if kind == "membership":
            members = set(keys)
            return [q in members for q in queries]
        return list(dict.fromkeys(stream))

    expected = baseline()
    if variant() != expected:
        raise ValueError("Trial mismatch")
    observations: list[list[int]] = [[], []]
    for n in range(runs):
        for i in ((0, 1) if n % 2 == 0 else (1, 0)):
            operation = (baseline, variant)[i]
            start = perf_counter_ns()
            output = operation()
            elapsed = perf_counter_ns() - start
            if output != expected:
                raise ValueError("Trial mismatch")
            observations[i].append(elapsed)
    return {"size": size, "queries": count, "runs": runs,
            "before_us": median(observations[0]) / 1000, "after_us": median(observations[1]) / 1000}
