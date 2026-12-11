"""Materialize the new page and Books read contract from the immutable control archive."""

from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile

import yaml

from fixture_v2 import BOOKS, SOURCE_ARCHIVE_SHA256

PREFIX = "ReadingList/"
BOOK_ID_SCHEMA = {"type": "string", "minLength": 1}
BOOK_ROW_SCHEMA = {
    "type": "object",
    "properties": {"book_id": BOOK_ID_SCHEMA, "marker": {"type": ["string", "null"]}},
    "required": ["book_id", "marker"],
}
BOOK_LIST_ROW_SCHEMA = {
    **BOOK_ROW_SCHEMA,
    "properties": {**BOOK_ROW_SCHEMA["properties"], "reading_plan": {"type": ["string", "null"]}},
    "required": [*BOOK_ROW_SCHEMA["required"], "reading_plan"],
}
HANDLER_ADDITIONS = """\
    async def list_owned_books(self, ctx):
        rows = await ctx.persistence.collection("books", "books").find_many({}, limit=8)
        return {"items": [
            {"book_id": row["book_id"], "marker": row["marker"], "reading_plan": row.get("reading_plan")}
            for row in rows
        ]}

    async def read_owned_book(self, ctx, *, book_id):
        row = await ctx.persistence.collection("books", "books").find_one({"book_id": book_id})
        return {"book_id": book_id, "marker": row["marker"] if row else None}
"""


def materialize_selected_book_surface(archive_bytes):
    if sha256(archive_bytes).hexdigest() != SOURCE_ARCHIVE_SHA256:
        raise ValueError("Reading Plan control archive digest mismatch")
    with ZipFile(BytesIO(archive_bytes)) as archive:
        page = yaml.safe_load(archive.read(PREFIX + "ui/pages/books.yaml"))
        module = yaml.safe_load(archive.read(PREFIX + "modules/books/module.yaml"))
        handler = archive.read(PREFIX + "modules/books/backend/handler.py").decode()

    require_insert = 'await ctx.persistence.collection("books", "books").insert_one({"book_id": book_id})'
    require_update = '{"$set": {"reading_plan": reading_plan}}'
    if handler.count(require_insert) != 1 or handler.count(require_update) != 1:
        raise ValueError("Reading Plan control save contract changed")
    handler = handler.replace(require_insert, (
        f"marker = {BOOKS!r}.get(book_id)\n"
        "        if marker is None:\n"
        '            raise ValueError("unknown synthetic book")\n'
        '        await ctx.persistence.collection("books", "books").insert_one('
        '{"book_id": book_id, "marker": marker, "committed_plan_writes": 0})'
    )).replace(require_update, (
        '{"$set": {"reading_plan": reading_plan}, "$inc": {"committed_plan_writes": 1}}'
    ))

    header, = page["sections"]
    del header["config"]["actions"]
    page["sections"].append({
        "id": "owned-books", "primitive": "DataTable", "title": "My Books",
        "config": {
            "api_endpoint": "/api/modules/books/list_owned_books",
            "data_key": "items", "selection": "single",
            "columns": [
                {"key": "marker", "label": "Book", "type": "text"},
                {"key": "reading_plan", "label": "Saved plan", "type": "text"},
            ],
            "actions": [{
                "id": "make-reading-plan", "label": "Make a reading plan", "action_type": "workflow",
                "workflow_id": "ReadingPlan", "requires_selection": True,
                "context_variables": {"book_id": "{selected_row.book_id}"},
            }],
        },
    })
    for action_id, properties, output in (
        ("list_owned_books", {}, {"type": "object", "required": ["items"],
            "properties": {"items": {"type": "array", "items": BOOK_LIST_ROW_SCHEMA}}}),
        ("read_owned_book", {"book_id": BOOK_ID_SCHEMA}, BOOK_ROW_SCHEMA),
    ):
        module["actions"].append({
            "id": action_id, "description": action_id, "handler_method": action_id,
            "api_surface": "public_readonly", "permissions": ["books.list_books"],
            "input_schema": {"type": "object", "properties": properties, "required": list(properties)},
            "output_schema": output,
        })
    return {
        "ui/pages/books.yaml": yaml.safe_dump(page, sort_keys=False),
        "modules/books/module.yaml": yaml.safe_dump(module, sort_keys=False),
        "modules/books/backend/handler.py": handler.rstrip() + "\n\n" + HANDLER_ADDITIONS,
    }
