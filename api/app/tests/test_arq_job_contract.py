"""The wire contract between `services/arq_submit.py` and the worker's job table.

A job name is not a label: ARQ looks the function up by it, and a miss is a 202 whose id never
leaves `queued`. A name that resolves is still not enough: ARQ calls `fn(ctx, *args)`, so the api
must hand the worker exactly the positional parameters its signature declares -- a dict where a
uuid or an int is expected fails inside the job, after the 202. Both halves are asserted here by
parsing `api/app/services/arq_submit.py` and `worker/jobs.py` with `ast`, so the contract runs on
a host with none of the api's dependencies installed (the worker half is skipped inside the api
image, which does not ship the worker tree).
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from typing import Any

import pytest

API_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = API_ROOT.parent
ARQ_SUBMIT = API_ROOT / "app" / "services" / "arq_submit.py"
WORKER_JOBS = REPO_ROOT / "worker" / "jobs.py"


def _eval(node: ast.AST, env: dict[str, Any]) -> Any:
    """Literal, or a container of literals and already-defined module names."""
    if isinstance(node, ast.Name):
        return env[node.id]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "frozenset":
        return frozenset(_eval(node.args[0], env))
    if isinstance(node, ast.Dict):
        return {_eval(key, env): _eval(value, env) for key, value in zip(node.keys, node.values)}
    if isinstance(node, (ast.Set, ast.List, ast.Tuple)):
        values = [_eval(elt, env) for elt in node.elts]
        return {ast.Set: set, ast.List: list, ast.Tuple: tuple}[type(node)](values)
    return ast.literal_eval(node)


def _module_constants(path: Path) -> dict[str, Any]:
    """Top-level `NAME = <literal>` assignments, without importing the module."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out: dict[str, Any] = {}
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            target, value = node.target, node.value
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target, value = node.targets[0], node.value
        else:
            continue
        try:
            out[target.id] = _eval(value, out)
        except (KeyError, ValueError):
            continue
    return out


def _worker_job_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        target = node.target if isinstance(node, ast.AnnAssign) else (
            node.targets[0] if isinstance(node, ast.Assign) and len(node.targets) == 1 else None)
        value = getattr(node, "value", None)
        if (isinstance(target, ast.Name) and target.id == "JOB_FUNCTIONS"
                and isinstance(value, ast.Tuple)):
            return {elt.id for elt in value.elts if isinstance(elt, ast.Name)}
    raise AssertionError("worker/jobs.py has no JOB_FUNCTIONS tuple")


def _worker_signatures(path: Path) -> dict[str, list[tuple[str, bool]]]:
    """`name -> [(parameter, has_default)]` after ctx, for every function in the job table."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out: dict[str, list[tuple[str, bool]]] = {}
    for node in tree.body:
        if not isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
            continue
        positional = [arg.arg for arg in (*node.args.posonlyargs, *node.args.args)]
        first_default = len(positional) - len(node.args.defaults)
        out[node.name] = [(name, index >= first_default)
                          for index, name in enumerate(positional) if name != "ctx"]
    return out


def _worker_jobs_path() -> Path:
    if not WORKER_JOBS.exists():
        pytest.skip(f"worker tree not present at {WORKER_JOBS}")
    return WORKER_JOBS


def test_supported_names_are_registered_by_the_worker() -> None:
    constants = _module_constants(ARQ_SUBMIT)
    registered = _worker_job_names(_worker_jobs_path())
    assert set(constants["JOB_SUPPORTED"]) <= registered


def test_unimplemented_names_are_not_registered() -> None:
    """If the worker grows one of them, this fails and the name moves to JOB_SUPPORTED."""
    constants = _module_constants(ARQ_SUBMIT)
    registered = _worker_job_names(_worker_jobs_path())
    assert not (set(constants["JOB_UNIMPLEMENTED"]) & registered)


def test_unqueueable_names_have_a_worker_function_but_no_payload() -> None:
    """A function that exists but needs an argument the api cannot supply is refused, not called."""
    constants = _module_constants(ARQ_SUBMIT)
    registered = _worker_job_names(_worker_jobs_path())
    unqueueable = set(constants["JOB_UNQUEUEABLE"])
    assert unqueueable <= registered
    assert not (unqueueable & set(constants["JOB_POSITIONAL_ARGS"]))


def test_every_named_job_is_classified_once() -> None:
    constants = _module_constants(ARQ_SUBMIT)
    named = {value for key, value in constants.items()
             if key.startswith("JOB_") and isinstance(value, str)}
    groups = [set(constants[key]) for key in ("JOB_SUPPORTED", "JOB_UNIMPLEMENTED", "JOB_UNQUEUEABLE")]
    for index, group in enumerate(groups):
        for other in groups[index + 1:]:
            assert not (group & other)
    assert named == set().union(*groups)


def test_supported_names_all_declare_a_payload() -> None:
    constants = _module_constants(ARQ_SUBMIT)
    assert set(constants["JOB_SUPPORTED"]) == set(constants["JOB_POSITIONAL_ARGS"])


def test_submitted_args_match_the_worker_signature() -> None:
    """The positional list the api expands must equal the worker's parameters after ctx/org8."""
    constants = _module_constants(ARQ_SUBMIT)
    signatures = _worker_signatures(_worker_jobs_path())
    submitted: dict[str, tuple[str, ...]] = constants["JOB_POSITIONAL_ARGS"]
    for job, names in submitted.items():
        params = [name for name, _ in signatures[job]]
        assert params and params[0] == "org8", job
        assert tuple(names) == tuple(params[1:]), job


def _load_arq_submit() -> Any:
    return pytest.importorskip("app.services.arq_submit")


def test_unimplemented_job_is_refused_with_a_stable_code() -> None:
    module = _load_arq_submit()
    queue = module.QueueOnlyArq()
    with pytest.raises(module.ApiError) as raised:
        asyncio.run(queue.submit(module.JOB_TAP_EXECUTE, org8="m30ke1f5", args={}))
    assert raised.value.status == 501
    assert raised.value.code == "job_not_implemented"
    assert queue.submissions == []


def test_enrich_one_is_refused_instead_of_enqueued_without_its_job_id() -> None:
    module = _load_arq_submit()
    queue = module.QueueOnlyArq()
    with pytest.raises(module.ApiError) as raised:
        asyncio.run(queue.submit(module.JOB_ENRICH_ONE, org8="m30ke1f5", args={"entity_id": "ent_1"}))
    assert raised.value.status == 501
    assert raised.value.code == "job_not_implemented"
    assert queue.submissions == []


def test_supported_job_reaches_the_queue() -> None:
    module = _load_arq_submit()
    queue = module.QueueOnlyArq()
    job_id = asyncio.run(queue.submit(module.JOB_POLL_SIGNALS, org8="m30ke1f5", args={}))
    assert job_id.startswith("j_")
    assert queue.submissions == [{"job": "poll_signals", "org8": "m30ke1f5", "args": {},
                                  "payload": (), "job_id": job_id}]


def test_verify_leads_submits_entity_ids_positionally() -> None:
    module = _load_arq_submit()
    queue = module.QueueOnlyArq()
    asyncio.run(queue.submit(module.JOB_VERIFY_LEADS, org8="m30ke1f5",
                             args={"entity_ids": ["ent_1", "ent_2"]}))
    assert queue.submissions[0]["payload"] == (["ent_1", "ent_2"],)


def test_a_missing_worker_argument_is_refused_not_enqueued() -> None:
    module = _load_arq_submit()
    queue = module.QueueOnlyArq()
    with pytest.raises(module.ApiError) as raised:
        asyncio.run(queue.submit(module.JOB_VERIFY_LEADS, org8="m30ke1f5", args={}))
    assert raised.value.status == 422
    assert raised.value.code == "invalid_body"
    assert queue.submissions == []


if __name__ == "__main__":  # lets the deployment host run the static half without pytest
    test_supported_names_are_registered_by_the_worker()
    test_unimplemented_names_are_not_registered()
    test_unqueueable_names_have_a_worker_function_but_no_payload()
    test_every_named_job_is_classified_once()
    test_supported_names_all_declare_a_payload()
    test_submitted_args_match_the_worker_signature()
    print("static job-contract checks passed")

