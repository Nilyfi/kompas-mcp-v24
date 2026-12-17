"""Ownership of short editing groups and one explicit UI step in a shared KOMPAS."""
from .common import digest


class DrawingTurn:
    """An edit grant lasts for this call's group. A UI ticket owns a separate grant."""

    def __init__(self, control, state, key):
        self.control = control
        self.state = state
        self.run = state["runs"][key]
        self.document = state["descriptor"]["path"]
        self.owner = digest([state["id"], self.run["plan_id"], key])
        self.edit_fence = None
        self.uncertain = False

    def __enter__(self):
        self.control.check()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release_edit()

    def release_edit(self):
        if self.edit_fence is not None:
            self.control.finish(self.edit_fence, uncertain=self.uncertain or bool(self.state.get("intent")))
            self.edit_fence = None

    def publish(self, operation, stage):
        self.control.publish(document=self.document, operation=operation, state=stage, owner=self.owner)

    def acquire(self, kind, operation, ready=None):
        scope = dict(document=self.document, operation=operation, revision=self.state["revision"],
                     kind=kind, owner=self.owner)
        if kind == "edit":
            scope["document_id"] = self.state["id"]
        request = self.control.request(**scope)
        if ready is not None and request["state"] == "granted":
            ready(self.state["descriptor"])
        return self.control.take(request["id"], **scope)

    def before_api(self, op, ready=None):
        if self.state["descriptor"].get("shared_document"):
            if ready is not None:
                ready(self.state["descriptor"])
            if self.edit_fence is None:
                self.edit_fence = self.acquire("edit", f'{self.run["group"]} · {op["view"]} · {op["id"]}')
        self.control.check(self.edit_fence)
        self.publish(f'{op["view"]} · {op["id"]}', "Запись через API")

    def observed(self, op, result):
        self.uncertain = result["write_status"] == "unknown"
        self.publish(f'{op["view"]} · {op["id"]}', result["status"])

    def acquire_window(self, op, action, ready):
        self.release_edit()
        return self.acquire("ui", f'{self.run["group"]} · {op["view"]} · {op["id"]} · {action}', ready)
