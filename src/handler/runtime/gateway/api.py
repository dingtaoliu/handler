"""Approvals, questions and audit HTTP API."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
from enum import Enum
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..auth import Authenticator, Principal, can_see_thread
from ..types import ApprovalStatus, QuestionStatus
from .gateway import Gateway
from .questions import InvalidAnswer, QuestionNotPending, QuestionService


class DecideBody(BaseModel):
    # Accepted for compatibility; the authenticated principal is what's recorded.
    decided_by: str | None = None


class DenyBody(DecideBody):
    reason: str = ""


class AnswerBody(BaseModel):
    option_id: str | None = None
    text: str | None = None


def _json(record: Any) -> dict[str, Any]:
    def convert(value: Any) -> Any:
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, Enum):
            return value.value
        if isinstance(value, dict):
            return {k: convert(v) for k, v in value.items()}
        if isinstance(value, list):
            return [convert(v) for v in value]
        return value

    return convert(asdict(record))


class DecisionRefused(Exception):
    """A decision the web API answers with `status` (404, 409 or 422)."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


async def _http(decision):
    try:
        return await decision
    except DecisionRefused as exc:
        raise HTTPException(exc.status, exc.detail) from None


async def decide_approval(gateway: Gateway, store: Any, approval_id: str, principal: Principal,
                          *, approve: bool, reason: str = "") -> Any:
    """Approve or deny as `principal`: the web API's path, and any other client's
    (e.g. Telegram buttons). Who may decide: whoever can see the approval's thread."""
    approval = await store.get_approval(approval_id)
    if approval is not None and not can_see_thread(principal, approval.thread_key):
        raise DecisionRefused(404, "approval not found")
    decided = (await gateway.approve(approval_id, principal.identity) if approve
               else await gateway.deny(approval_id, principal.identity, reason))
    if decided is not None:
        return decided
    if await store.get_approval(approval_id) is None:
        raise DecisionRefused(404, "approval not found")
    raise DecisionRefused(409, "approval is not pending")


async def answer_question(service: QuestionService, store: Any, question_id: str,
                          principal: Principal, *, option_id: str | None = None,
                          text: str | None = None) -> Any:
    """Answer as `principal` (the web API's path and other clients'): anyone who
    can see the question's thread; the first answer wins."""
    question = await store.get_question(question_id)
    if question is None or not can_see_thread(principal, question.thread_key):
        raise DecisionRefused(404, "question not found")
    try:
        answered = await service.answer(question_id, principal.identity,
                                        option_id=option_id, text=text)
    except QuestionNotPending as exc:
        raise DecisionRefused(409, f"question is not pending ({exc})") from None
    except InvalidAnswer as exc:
        raise DecisionRefused(422, str(exc)) from None
    if answered is None:
        raise DecisionRefused(404, "question not found")
    return answered


def approvals_router(gateway: Gateway, store: Any, auth: Authenticator) -> APIRouter:
    router = APIRouter()
    user = Depends(auth.require_principal)

    @router.get("/api/approvals")
    async def list_approvals(
        status: str | None = None,
        limit: int = 100,
        thread_key: str | None = None,
        principal: Principal = user,
    ):
        try:
            wanted = ApprovalStatus(status) if status else None
        except ValueError:
            raise HTTPException(422, f"unknown status: {status}")
        approvals = await store.list_approvals(wanted, limit, thread_key)
        return [_json(a) for a in approvals if can_see_thread(principal, a.thread_key)]

    @router.get("/api/approvals/{approval_id}")
    async def get_approval(approval_id: str, principal: Principal = user):
        approval = await store.get_approval(approval_id)
        if approval is None or not can_see_thread(principal, approval.thread_key):
            raise HTTPException(404, "approval not found")
        return _json(approval)

    @router.post("/api/approvals/{approval_id}/approve")
    async def approve(approval_id: str, body: DecideBody, principal: Principal = user):
        return _json(await _http(decide_approval(gateway, store, approval_id, principal,
                                                 approve=True)))

    @router.post("/api/approvals/{approval_id}/deny")
    async def deny(approval_id: str, body: DenyBody, principal: Principal = user):
        return _json(await _http(decide_approval(gateway, store, approval_id, principal,
                                                 approve=False, reason=body.reason)))

    @router.get("/api/audit")
    async def audit(
        run_id: str | None = None, limit: int = 200,
        _: Principal = Depends(auth.require_admin),
    ):
        return [_json(e) for e in await store.list_audit(run_id, limit)]

    return router


def questions_router(service: QuestionService, store: Any, auth: Authenticator) -> APIRouter:
    """Anyone who can see a question's thread can answer it; the first answer wins."""
    router = APIRouter()
    user = Depends(auth.require_principal)

    async def _visible(question_id: str, principal: Principal) -> Any:
        question = await store.get_question(question_id)
        if question is None or not can_see_thread(principal, question.thread_key):
            raise HTTPException(404, "question not found")
        return question

    @router.get("/api/questions")
    async def list_questions(
        status: str | None = None,
        limit: int = 100,
        thread_key: str | None = None,
        principal: Principal = user,
    ):
        try:
            wanted = QuestionStatus(status) if status else None
        except ValueError:
            raise HTTPException(422, f"unknown status: {status}")
        limit = max(1, min(int(limit), 500))
        questions = await store.list_questions(wanted, limit, thread_key)
        return [_json(q) for q in questions if can_see_thread(principal, q.thread_key)]

    @router.get("/api/questions/{question_id}")
    async def get_question(question_id: str, principal: Principal = user):
        return _json(await _visible(question_id, principal))

    @router.post("/api/questions/{question_id}/answer")
    async def answer(question_id: str, body: AnswerBody, principal: Principal = user):
        return _json(await _http(answer_question(service, store, question_id, principal,
                                                 option_id=body.option_id, text=body.text)))

    @router.post("/api/questions/{question_id}/cancel")
    async def cancel(question_id: str, principal: Principal = Depends(auth.require_admin)):
        await _visible(question_id, principal)
        try:
            canceled = await service.cancel(question_id, principal.identity)
        except QuestionNotPending as exc:
            raise HTTPException(409, f"question is not pending ({exc})")
        if canceled is None:
            raise HTTPException(404, "question not found")
        return _json(canceled)

    return router
