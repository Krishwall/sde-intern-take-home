from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from src.auth import authenticate_caller, fail
from src.store import DataStore
from src.tools import HANDLERS, TOOL_DEFINITIONS

ERROR_STATUS = {
    "invalid_request": 400,
    "needs_clarification": 400,
    "forbidden": 403,
    "not_found": 404,
}


class ToolCallRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "caller_id": "ST001",
                "role": "teen",
                "args": {"student_id": "ST001", "status": "upcoming"},
            }
        }
    )

    caller_id: str = Field(..., description="Authenticated caller ID (e.g. 'ST001', 'P001', 'C01').")
    role: str = Field(..., description="Caller role: 'teen', 'parent', or 'coach'.")
    args: dict[str, Any] = Field(default_factory=dict, description="Tool-specific arguments.")


def create_app(store: DataStore) -> FastAPI:
    app = FastAPI(title="Alcovia Assistant Tool Layer", version="1.0.0")
    lock = threading.Lock()

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content=fail("invalid_request", "Malformed JSON or invalid request body."),
        )

    @app.get("/tools")
    def get_tools() -> JSONResponse:
        return JSONResponse(status_code=200, content={"tools": TOOL_DEFINITIONS})

    @app.post("/reset")
    def reset_store() -> JSONResponse:
        with lock:
            store.reset()
        return JSONResponse(status_code=200, content={"ok": True, "data": {"reset": True}})

    @app.post("/tools/{tool_name}")
    async def call_tool(
        tool_name: str,
        payload: ToolCallRequest = Body(...),
    ) -> JSONResponse:
        handler = HANDLERS.get(tool_name)
        if handler is None:
            return JSONResponse(
                status_code=404,
                content=fail("not_found", f"Unknown tool '{tool_name}'."),
            )

        with lock:
            caller, auth_err = authenticate_caller(store, payload.caller_id, payload.role)
            if auth_err or caller is None:
                code = (auth_err or {}).get("error", {}).get("code", "forbidden")
                return JSONResponse(
                    status_code=ERROR_STATUS.get(code, 403),
                    content=auth_err or fail("forbidden", "Unauthorized."),
                )

            result = handler(store, caller, payload.args)

        if result["ok"]:
            return JSONResponse(status_code=200, content=result)
        code = result["error"]["code"]
        return JSONResponse(status_code=ERROR_STATUS.get(code, 400), content=result)

    return app


_ROOT_DIR = Path(__file__).resolve().parent.parent
app = create_app(DataStore(_ROOT_DIR / "data", _ROOT_DIR / "actions_log.jsonl"))
