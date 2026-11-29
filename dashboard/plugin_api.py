"""Secret Request dashboard routes, mounted by Hermes at /api/plugins/secret-request.

GET  /pending   open requests (names and reasons only) and saved names; also records that a
                Desktop window is listening, so request_secret can fail fast when none is.
POST /answer    {id, value}  save the value for that request (the only route that receives one)
POST /decline   {id}
POST /forget    {name?}      forget one saved secret, or all when name is omitted
No route ever returns a secret value.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

_spec = importlib.util.spec_from_file_location("_secret_request_store", Path(__file__).resolve().parents[1] / "store.py")
store = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(store)

router = APIRouter()


class Answer(BaseModel):
    id: str
    value: str


class Decline(BaseModel):
    id: str


class Forget(BaseModel):
    name: str | None = None


@router.get("/pending")
def get_pending():
    store.touch_heartbeat()
    return {"requests": store.pending(), "saved": store.names()}


@router.post("/answer")
def post_answer(body: Answer):
    try:
        name = store.answer(body.id, body.value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"ok": True, "name": name}


@router.post("/decline")
def post_decline(body: Decline):
    try:
        store.decline(body.id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"ok": True}


@router.post("/forget")
def post_forget(body: Forget):
    if body.name is not None:
        try:
            store.check_name(body.name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"ok": True, "forgotten": store.forget(body.name)}
