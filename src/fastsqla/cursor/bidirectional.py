from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Self, TypedDict

import pydantic
import sqlalchemy as sa
from fastapi import Query
from sqlalchemy import Select

import fastsqla

from . import _core
from ._core import encode

__all__ = [
    "Meta", "Page", "Paginate", "PaginateType", "PaginationParameters",
    "ParametersDependency", "encode", "new_pagination",
]


def _pick(root: dict[str, str | None], name: str, other: str, index: int) -> str | None:
    if name in root:
        return root[name]
    return next(v for k, v in root.items() if k != other) if other in root else list(root.values())[index]


class Meta(pydantic.RootModel[dict[str, str | None]]):
    root: dict[str, str | None] = pydantic.Field(
        min_length=2, max_length=2, description="Two named cursors, or null at either end."
    )

    @property
    def previous_cursor(self) -> str | None:
        return _pick(self.root, "previous_cursor", "next_cursor", 0)

    @property
    def next_cursor(self) -> str | None:
        return _pick(self.root, "next_cursor", "previous_cursor", 1)


class Page[T](fastsqla.Collection[T]):
    """Bidirectional page with previous and next cursors, or null at either end."""

    meta: Meta


type PaginateType[T] = Callable[[Select], Awaitable[Page[T]]]
type ParametersDependency = Callable[..., Awaitable[PaginationParameters]]


class PaginationParameters(TypedDict):
    previous_cursor_name: str
    next_cursor_name: str
    previous_cursor: str | None
    next_cursor: str | None
    limit: int | None


def new_pagination[T](
    default_page_size: int = 10, max_page_size: int = 1000, *,
    parameters_dependency: ParametersDependency | None = None,
    row_mapper: Callable[[sa.Row], T] = lambda row: row[0],
) -> Any:
    """Create a generic bidirectional cursor pagination dependency (`Paginate[T]`)."""
    _core._validate_factory_args(default_page_size, max_page_size, parameters_dependency)

    class Parameters(pydantic.BaseModel):
        model_config = pydantic.ConfigDict(strict=True, extra="forbid")
        previous_cursor_name: str = pydantic.Field(min_length=1)
        next_cursor_name: str = pydantic.Field(min_length=1)
        previous_cursor: str | None = pydantic.Field(min_length=1)
        next_cursor: str | None = pydantic.Field(min_length=1)
        limit: int | None = pydantic.Field(ge=1, le=max_page_size)
        valid_names = pydantic.field_validator("previous_cursor_name", "next_cursor_name")(
            _core._validate_cursor_name
        )

        @pydantic.model_validator(mode="after")
        def valid_cursors(self) -> Self:
            if self.previous_cursor_name == self.next_cursor_name:
                raise ValueError("Cursor names must be distinct")
            if self.previous_cursor is not None and self.next_cursor is not None:
                raise ValueError("previous_cursor and next_cursor are mutually exclusive")
            return self

    async def query_parameters(
        previous_cursor: str | None = Query(None, min_length=1),
        next_cursor: str | None = Query(None, min_length=1),
        limit: int = Query(default_page_size, ge=1, le=max_page_size),
    ) -> PaginationParameters:
        return {
            "previous_cursor_name": "previous_cursor", "next_cursor_name": "next_cursor",
            "previous_cursor": previous_cursor, "next_cursor": next_cursor, "limit": limit,
        }

    params_dep = parameters_dependency or query_parameters

    async def dependency(
        session: fastsqla.Session,
        parameters: Annotated[PaginationParameters, fastsqla.Depends(params_dep)],
    ) -> PaginateType[T]:
        v = _core._validate_parameters(Parameters, parameters)
        limit = v.limit if v.limit is not None else default_page_size

        async def paginate(stmt: Select) -> Page[T]:
            data, prev_out, next_out = await _core._execute(
                session, stmt, limit, row_mapper,
                previous_cursor=v.previous_cursor, next_cursor=v.next_cursor,
            )
            meta = Meta({v.previous_cursor_name: prev_out, v.next_cursor_name: next_out})
            return Page(data=data, meta=meta)

        return paginate

    return Annotated[PaginateType[T], fastsqla.Depends(dependency)]


Paginate = new_pagination()
"""Inject a bidirectional paginator accepting previous_cursor, next_cursor, and limit."""
