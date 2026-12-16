"""The web owner confirms exactly the displayed commission control version."""

from uuid import uuid4


async def cancel_body(http, task_id):
    response = await http.get(f"/api/workbench/tasks/{task_id}/steps")
    assert response.status_code == 200
    view = response.json()
    assert view["task"]["task_id"] == task_id
    control = view["control"]
    return {
        "action": "cancel",
        "operation_id": str(uuid4()),
        "snapshot": control["snapshot"],
        "revision": control["revision"],
    }


async def cancel_commission(http, task_id):
    body = await cancel_body(http, task_id)
    return await http.post(f"/api/workbench/tasks/{task_id}/control", json=body)
