"""Determine which unissued actions can still serve a promised delivery."""

from graphlib import TopologicalSorter

from app.domain.method_contract.model import Binding, Method

from .delivery import Series
from .flow import Values, check_guard


def _sources(binding: Binding, values: Values) -> set[str]:
    sources: set[str] = set()
    for route in binding.routes:
        if route.when:
            if route.when.fact.step:
                sources.add(route.when.fact.step)
            if check_guard(values, route.when).decision.state != "met":
                # Only the decision's prerequisites have a reason to run yet.
                continue
        if route.source.step:
            sources.add(route.source.step)
    return sources


def still_needed(
    method: Method, values: Values, failed: set[str], pieces: dict[str, Series]
) -> set[str]:
    """A terminal dependency cancels the bundle. Preserve independent exports."""
    deps: dict[str, set[str]] = {}
    for c in method.calls:
        upstream = set(c.after)
        if c.when and c.when.fact.step:
            upstream.add(c.when.fact.step)
        for binding in c.inputs:
            upstream.update(_sources(binding, values))
        deps[c.key] = upstream
    checks = {c.output: c for c in method.checks}
    ports = {p.key: p for p in method.outputs}
    chains: dict[str, set[str]] = {}
    for export in method.exports:
        chain = _sources(export, values)
        todo = list(chain)
        while todo:
            new = deps[todo.pop()] - chain
            todo.extend(new)
            chain.update(new)
        chains[export.target] = chain

    # An exception for one list is local to that export. A consumer requiring
    # the full collection, an ordering barrier or a joint criterion still waits.
    possible: set[str] = set()
    single: set[str] = set()
    for key in TopologicalSorter(
        {k: c.requires for k, c in checks.items()}
    ).static_order():
        c = checks[key]
        if not possible.issuperset(c.requires):
            continue
        blocked = failed.intersection(chains[key])
        for other in c.requires:
            chains[key].update(chains[other])
        if not blocked:
            possible.add(key)
            continue
        group = pieces.get(key)
        batch = ports[key].batch
        if (
            not group
            or not group.failed
            or not batch
            or not c.members
            or len(blocked) != 1
        ):
            continue
        remaining = set(group.expected) - group.failed.keys()
        if c.members.early and remaining:
            single.add(key)
        floor = c.members.minimum_accepted
        if (
            floor
            and len(remaining) >= floor
            and remaining.issuperset(batch.required_ids)
        ):
            possible.add(key)

    live: set[str] = set()
    for key in possible | single:
        others = checks.keys() - {key}
        if checks[key].independent or possible.issuperset(others):
            live.update(chains[key])
            if key in single and not checks[key].independent:
                for other in others:
                    live.update(chains[other])
    return live
