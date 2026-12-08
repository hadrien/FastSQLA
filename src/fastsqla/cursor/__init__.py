from collections.abc import Awaitable, Callable
from typing import Annotated, Any, TypedDict

import pydantic
import sqlalchemy as sa
from fastapi import Query
from sqlalchemy import Select

import fastsqla

from . import _core, bidirectional
from ._core import _decode, _encode, _order, encode  # noqa: F401

__all__ = [
    "Meta", "Page", "Paginate", "PaginateType", "PaginationParameters",
    "ParametersDependency", "bidirectional", "encode", "new_pagination",
]


class Meta(pydantic.RootModel[dict[str, str | None]]):
    root: dict[str, str | None] = pydantic.Field(
        min_length=1, max_length=1, description="One named cursor, or null at the end."
    )

    @property
    def next_cursor(self) -> str | None:
        return next(iter(self.root.values()))


class Page[T](fastsqla.Collection[T]):
    """Forward page with a continuation cursor or null at the end."""

    meta: Meta


type PaginateType[T] = Callable[[Select], Awaitable[Page[T]]]
type ParametersDependency = Callable[..., Awaitable[PaginationParameters]]


class PaginationParameters(TypedDict):
    cursor_name: str
    cursor: str | None
    limit: int | None


def new_pagination[T](
    default_page_size: int = 10, max_page_size: int = 1000, *,
    parameters_dependency: ParametersDependency | None = None,
    row_mapper: Callable[[sa.Row], T] = lambda row: row[0],
) -> Any:
    """Create a generic forward cursor pagination dependency (`Paginate[T]`)."""
    _core._validate_factory_args(default_page_size, max_page_size, parameters_dependency)

    class Parameters(pydantic.BaseModel):
        model_config = pydantic.ConfigDict(strict=True, extra="forbid")
        cursor_name: str = pydantic.Field(min_length=1)
        cursor: str | None = pydantic.Field(min_length=1)
        limit: int | None = pydantic.Field(ge=1, le=max_page_size)
        valid_name = pydantic.field_validator("cursor_name")(_core._validate_cursor_name)

    async def query_parameters(
        cursor: str | None = Query(None, min_length=1, alias="next_cursor"),
        limit: int = Query(default_page_size, ge=1, le=max_page_size),
    ) -> PaginationParameters:
        return {"cursor_name": "next_cursor", "cursor": cursor, "limit": limit}

    params_dep = parameters_dependency or query_parameters

    async def dependency(
        session: fastsqla.Session,
        parameters: Annotated[PaginationParameters, fastsqla.Depends(params_dep)],
    ) -> PaginateType[T]:
        validated = _core._validate_parameters(Parameters, parameters)
        limit = validated.limit if validated.limit is not None else default_page_size

        async def paginate(stmt: Select) -> Page[T]:
            data, _, next_out = await _core._execute(
                session, stmt, limit, row_mapper, next_cursor=validated.cursor
            )
            return Page(data=data, meta=Meta({validated.cursor_name: next_out}))

        return paginate

    return Annotated[PaginateType[T], fastsqla.Depends(dependency)]


Paginate = new_pagination()
"""Inject a forward paginator accepting next_cursor and limit query parameters."""
