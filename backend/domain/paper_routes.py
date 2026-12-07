"""配纸接口：值班员给街口/巷口分一箱办事单、登记领纸与迟到记录重分。

所有写操作要求 operator 或 admin（值班员），读操作任何已登录角色均可。
并发领纸的不超发由 ``paper_service.claim`` 的行锁与余量校验保证；
纯算法层 :class:`domain.paper_allocation.PaperBox` 另有线程锁等价保证。
"""
from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from domain import paper_service
from domain.paper_contracts import (
    AllocateInput,
    BoxCreateInput,
    ClaimInput,
    PaperDispatchInput,
    PickupRecordInput,
    ReallocateInput,
)

router = APIRouter(tags=["办事单配纸：街口与巷口"])


@router.post("/paper-boxes", status_code=201)
def create_box(body: BoxCreateInput, actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return paper_service.create_box(conn, body, actor["username"])


@router.get("/paper-boxes")
def list_boxes(_actor=Depends(allow())):
    with transaction() as conn:
        return {"boxes": paper_service.list_boxes(conn)}


@router.get("/paper-boxes/{code}")
def read_box(code: str, _actor=Depends(allow())):
    with transaction() as conn:
        return paper_service.detail(conn, code)


@router.post("/paper-allocation", status_code=201)
def dispatch(body: PaperDispatchInput, actor=Depends(allow("operator", "admin"))):
    """一站式配纸接口：建档（可选）并按预计翻阅数与往期取单记录分一箱纸。"""
    with transaction() as conn:
        return paper_service.dispatch_once(conn, body, actor["username"])


@router.post("/paper-boxes/{code}/allocate", status_code=201)
def allocate(code: str, body: AllocateInput, actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return paper_service.allocate(conn, code, body, actor["username"])


@router.post("/paper-boxes/{code}/claims", status_code=201)
def claim(code: str, body: ClaimInput, actor=Depends(allow("operator", "admin"))):
    """登记一笔领纸；两个请求并发到达时合计也不会超过箱内张数。"""
    with transaction() as conn:
        return paper_service.claim(conn, code, body, actor["username"])


@router.post("/paper-boxes/{code}/pickup-records", status_code=201)
def add_record(code: str, body: PickupRecordInput, actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return paper_service.register_record(conn, code, body, actor["username"])


@router.post("/paper-boxes/{code}/reallocate", status_code=201)
def reallocate(code: str, body: ReallocateInput, actor=Depends(allow("operator", "admin"))):
    """迟到的取单记录用来重分箱里剩的纸，领走的份额仍归原处。"""
    with transaction() as conn:
        return paper_service.reallocate(conn, code, body, actor["username"])
