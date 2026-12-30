"""Stable identities for genuine nested formal calls; no authority or dispatch."""

from app.domain.workbench.capabilities import digest
from app.domain.workbench.formal_execution import (
    expanded_plan,
    plan_slot,
    recursive_plan,
)

TREE_ADAPTER = "knowbench/formal-orchestration-tree-host/v1"


def node_key(task_id, path):
    return "formal-method-node:" + str(task_id) + ":" + digest(list(path))


def node_slot(path):
    return "node:" + digest(list(path))


def node_artifact(path, *, exports=False):
    return ("formal-exports:" if exports else "formal-node:") + digest(list(path))


def dependency_identity(task, step, index):
    return {
        "identity_basis": "formal_dependency",
        "task_id": str(task["id"]),
        "snapshot_digest": task["pack_digest"],
        "slot": step.id,
        "step_index": index,
        "reference": step.candidates[0].model_dump(mode="json"),
    }


class PlanIndex:
    """One local expansion of the selected plan. Never reuse across task revisions."""

    def __init__(self, snapshot):
        self.root = snapshot.draft.definition
        self.nested = recursive_plan(snapshot)
        self.plan = expanded_plan(snapshot)
        self.leaves = self.plan.leaf_nodes
        self.nodes = {node.path: node for node in self.plan.nodes}
        self.leaf_index = {node.path: index for index, node in enumerate(self.leaves)}

    def slot(self, index: int) -> str:
        return plan_slot(self.leaves[index].path, nested=self.nested)

    def step_identity(self, task, index: int):
        node = self.leaves[index]
        if self.nested:
            return self.node_identity(task, node)
        return dependency_identity(task, node.step, index)

    def node_identity(self, task, node):
        parent_definition = (
            self.nodes[node.parent_path].definition if node.parent_path else self.root
        )
        return {
            "identity_basis": "formal_recursive",
            "task_id": str(task["id"]),
            "snapshot_digest": task["pack_digest"],
            "path": list(node.path),
            "parent_path": list(node.parent_path),
            "reference": node.reference.model_dump(mode="json"),
            "step_digest": digest(node.step.model_dump(mode="json", by_alias=True)),
            "parent_definition_digest": parent_definition.digest(),
        }
