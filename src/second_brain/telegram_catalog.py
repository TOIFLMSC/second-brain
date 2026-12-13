"""Owner API for browsing candidate Telegram sources and topics."""

from collections.abc import Callable
from typing import Protocol, runtime_checkable

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import ValidationError

from second_brain.auth import MutationIdentity
from second_brain.telegram.catalog import (
    CatalogError,
    CatalogPage,
    CatalogRequest,
    TopicsPage,
    TopicsRequest,
)

router = APIRouter(prefix="/sources/catalog", tags=["sources"])


@runtime_checkable
class CatalogDirectory(Protocol):
    def catalog_page(self, body: CatalogRequest) -> CatalogPage: ...

    def catalog_topics(self, body: TopicsRequest) -> TopicsPage: ...


def directory(request: Request) -> CatalogDirectory:
    adapter = request.app.state.source_directory
    if not isinstance(adapter, CatalogDirectory):
        raise HTTPException(503, {"code": "telegram_session_unavailable"}, headers={"Cache-Control": "no-store"})
    return adapter


def catalog_result[Page: (CatalogPage, TopicsPage)](fetch: Callable[[], Page], response: Response) -> Page:
    response.headers["Cache-Control"] = "no-store"
    try:
        return fetch()
    except CatalogError as exc:
        headers = {"Cache-Control": "no-store"}
        if exc.retry_after is not None:
            headers["Retry-After"] = str(exc.retry_after)
        raise HTTPException(exc.status, exc.detail(), headers=headers) from None
    except ValidationError:
        raise HTTPException(503, {"code": "telegram_catalog_unavailable"},
                            headers={"Cache-Control": "no-store"}) from None


@router.post("")
def list_catalog(body: CatalogRequest, _: MutationIdentity, request: Request, response: Response) -> CatalogPage:
    return catalog_result(lambda: directory(request).catalog_page(body), response)


@router.post("/topics")
def list_topics(body: TopicsRequest, _: MutationIdentity, request: Request, response: Response) -> TopicsPage:
    return catalog_result(lambda: directory(request).catalog_topics(body), response)
