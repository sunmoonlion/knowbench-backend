"""Determine which unissued actions can still serve a promised delivery."""

from app.domain.method_contract.model import Binding, Method

from .flow import Values, Wait, test_guard


def _sources(binding: Binding, values: Values) -> set[str]:
    sources: set[str] = set()
    for route in binding.routes:
        if route.when:
            if route.when.fact.step:
                sources.add(route.when.fact.step)
            try:
                if not test_guard(values, route.when)[0]:
                    continue
            except Wait:
                # Unknown decision. Only its prerequisites can be justified yet.
                continue
        if route.source.step:
            sources.add(route.source.step)
    return sources


def still_needed(method: Method, values: Values, failed: set[str]) -> set[str]:
    """A terminal dependency cancels the bundle. Preserve independent exports."""
    deps: dict[str, set[str]] = {}
    for c in method.calls:
        upstream = set(c.after)
        if c.when and c.when.fact.step:
            upstream.add(c.when.fact.step)
        for binding in c.inputs:
            upstream.update(_sources(binding, values))
        deps[c.key] = upstream
    independent = {c.output for c in method.checks if c.independent}
    live: set[str] = set()
    for export in method.exports:
        if export.target not in independent:
            continue
        chain = _sources(export, values)
        todo = list(chain)
        while todo:
            new = deps[todo.pop()] - chain
            todo.extend(new)
            chain.update(new)
        if not failed.intersection(chain):
            live.update(chain)
    return live
