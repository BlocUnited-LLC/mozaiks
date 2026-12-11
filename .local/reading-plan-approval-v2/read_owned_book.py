"""Read from the authenticated workflow session's owner-scoped Books store."""

from mozaiksai.core.workflow.module_tools import dispatch_workflow_module_action


async def read_owned_book(book_id: str, context_variables):
    if book_id != context_variables.get("book_id"):
        raise PermissionError("selected book does not match the workflow run")
    result = await dispatch_workflow_module_action("books", "read_owned_book", {"book_id": book_id})
    data = result.data
    if not result.success or not isinstance(data, dict) or data.get("book_id") != book_id or not data.get("marker"):
        raise PermissionError("selected book is unavailable")
    return {"book_id": book_id, "marker": data["marker"]}
