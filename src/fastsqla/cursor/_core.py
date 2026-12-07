import base64
import inspect
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from sqlalchemy import Select
from sqlalchemy.dialects import mysql
from sqlalchemy.sql import operators, visitors
from sqlalchemy.sql.elements import Label, UnaryExpression
from sqlalchemy.sql.selectable import Join

import fastsqla

type _Value = int | str | UUID | datetime | date | Decimal


@dataclass(frozen=True)
class _OrderTerm:
    column: sa.Column
    descending: bool


type _Order = list[_OrderTerm]


class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    v: int = Field(ge=1, le=1)
    order: list[tuple[str, str, bool, str]]
    values: list[int | str]


def _sources(stmt: Select) -> list[sa.FromClause]:
    if not isinstance(stmt, Select) or any(
        getattr(stmt, name) is not None
        for name in ("_limit_clause", "_offset_clause", "_fetch_clause")
    ):
        raise ValueError("Cursor pagination requires an unlimited Select")
    if stmt._distinct or stmt._group_by_clauses or stmt._having_criteria:
        raise ValueError("Cursor pagination does not support DISTINCT or aggregation")
    if any(
        not isinstance(col.element if isinstance(col, Label) else col, sa.Column)
        for col in stmt.selected_columns
    ):
        raise ValueError("Cursor pagination requires entity or column selections")
    sources = stmt.get_final_froms()
    if any(
        isinstance(node, Join) and (node.isouter or node.full)
        for source in sources
        for node in visitors.iterate(source)
    ):
        raise ValueError("Cursor pagination does not support outer joins")
    return sources


def _order(stmt: Select) -> _Order:
    sources = _sources(stmt)
    order = []
    for expression in stmt._order_by_clauses:
        descending = False
        if isinstance(expression, UnaryExpression) and expression.modifier in (
            operators.asc_op,
            operators.desc_op,
        ):
            descending = expression.modifier is operators.desc_op
            expression = expression.element
        if (
            not isinstance(expression, sa.Column)
            or not isinstance(expression.table, sa.Table)
            or expression.nullable
            or not any(source.is_derived_from(expression.table) for source in sources)
        ):
            raise ValueError("Cursor ordering requires non-null columns from the query")
        if not isinstance(
            expression.type,
            (sa.Integer, sa.String, sa.Uuid, sa.DateTime, sa.Date, sa.Numeric),
        ) or expression.type.python_type not in (int, str, UUID, datetime, date, Decimal):
            raise ValueError("Unsupported cursor column type")
        order.append(_OrderTerm(expression, descending))
    if not order:
        raise ValueError("Cursor pagination requires an explicit unique ordering")
    return order


def _schema(order: _Order) -> list[tuple[str, str, bool, str]]:
    return [
        (
            term.column.table.fullname,
            term.column.name,
            term.descending,
            term.column.type.python_type.__name__,
        )
        for term in order
    ]


def _encode(order: _Order, values: tuple[_Value, ...]) -> str:
    key_types = tuple(term.column.type.python_type for term in order)
    adapter = TypeAdapter(tuple[key_types])
    encoded = adapter.dump_python(adapter.validate_python(values, strict=True), mode="json")
    payload = _Payload(v=1, order=_schema(order), values=encoded)
    return base64.urlsafe_b64encode(payload.model_dump_json().encode()).decode().rstrip("=")


def _decode_payload(cursor: str) -> _Payload:
    padded = cursor + "=" * (-len(cursor) % 4)
    try:
        decoded = base64.b64decode(padded, altchars=b"-_", validate=True)
        return _Payload.model_validate_json(decoded)
    except ValueError as error:
        raise HTTPException(status_code=422, detail="Invalid cursor") from error


def _integer_bounds(column_type: sa.Integer, dialect: str) -> tuple[int, int]:
    if dialect == "sqlite":
        return -(2**63), 2**63
    widths = (
        (mysql.TINYINT, 8),
        (mysql.MEDIUMINT, 24),
        (sa.SmallInteger, 16),
        (sa.BigInteger, 64),
    )
    bits = next((width for kind, width in widths if isinstance(column_type, kind)), 32)
    if getattr(column_type, "unsigned", False):
        return 0, 2**bits
    return -(2 ** (bits - 1)), 2 ** (bits - 1)


def _validate_value(column: sa.Column, value: _Value, dialect: str):
    if isinstance(value, int):
        lower, upper = _integer_bounds(column.type, dialect)
        if not lower <= value < upper:
            raise ValueError("Integer key out of range")
    if isinstance(value, Decimal) and (
        value.as_tuple().exponent < -16383
        or value.adjusted() >= (column.type.precision or 131072) - (column.type.scale or 0)
    ):
        raise ValueError("Decimal key out of range")
    if dialect != "postgresql":
        return
    if isinstance(value, str) and "\0" in value:
        raise ValueError("Text key contains NUL")
    if isinstance(value, datetime):
        aware = value.utcoffset() is not None
        if aware != column.type.timezone:
            raise ValueError("Datetime key timezone does not match the column")


def _decode(cursor: str, order: _Order, dialect: str) -> list[_Value]:
    payload = _decode_payload(cursor)
    if payload.order != _schema(order) or len(payload.values) != len(order):
        raise HTTPException(status_code=422, detail="Invalid cursor")
    values = []
    for term, value in zip(order, payload.values, strict=True):
        value_type = term.column.type.python_type
        encoded_type = int if value_type is int else str
        if type(value) is not encoded_type:
            raise HTTPException(status_code=422, detail="Invalid cursor")
        try:
            parsed = TypeAdapter(value_type).validate_json(json.dumps(value), strict=True)
        except ValidationError as error:
            raise HTTPException(status_code=422, detail="Invalid cursor") from error
        try:
            _validate_value(term.column, parsed, dialect)
        except ValueError as error:
            raise HTTPException(status_code=422, detail="Invalid cursor") from error
        values.append(parsed)
    return values


def _condition(
    order: _Order, values: list[_Value], dialect: str
) -> sa.ColumnElement[bool]:
    first = order[0]
    same_direction = all(term.descending == first.descending for term in order)
    if same_direction and dialect in ("postgresql", "sqlite", "mysql"):
        keys = sa.tuple_(*(term.column for term in order))
        return keys < tuple(values) if first.descending else keys > tuple(values)
    terms, prefix = [], []
    for term, value in zip(order, values, strict=True):
        column = term.column
        comparison = column < value if term.descending else column > value
        terms.append(sa.and_(*prefix, comparison))
        prefix.append(column == value)
    bound = first.column <= values[0] if first.descending else first.column >= values[0]
    return sa.and_(bound, sa.or_(*terms))


async def _execute[T](
    session: fastsqla.Session,
    stmt: Select,
    limit: int,
    row_mapper: Callable[[sa.Row], T],
    *,
    previous_cursor: str | None = None,
    next_cursor: str | None = None,
) -> tuple[list[T], str | None, str | None]:
    order = _order(stmt)
    dialect = session.get_bind(clause=stmt).dialect.name
    if dialect == "sqlite" and any(
        term.column.type.python_type is Decimal for term in order
    ):
        raise ValueError("SQLite decimal ordering cannot preserve cursor precision")
    columns = [term.column for term in order]
    reverse = previous_cursor is not None
    if reverse:
        rev = [_OrderTerm(term.column, not term.descending) for term in order]
        values = _decode(previous_cursor, order, dialect)
        stmt = (
            stmt.where(_condition(rev, values, dialect))
            .order_by(None)
            .order_by(*((sa.desc if t.descending else sa.asc)(t.column) for t in rev))
        )
    elif next_cursor is not None:
        stmt = stmt.where(_condition(order, _decode(next_cursor, order, dialect), dialect))
    stmt = stmt.add_columns(*(col.label(None) for col in columns)).limit(limit + 1)
    result = await session.execute(stmt)
    width = len(result.keys()) - len(columns)
    frozen = result.freeze()
    rows = frozen().all()
    has_more = len(rows) > limit
    keys = [tuple(row[-len(columns) :]) for row in rows[:limit]]
    original = frozen().columns(*range(width)).all()[:limit]
    if reverse:
        keys.reverse()
        original.reverse()
    has_prev = has_more if reverse else bool(keys) and next_cursor is not None
    has_next = bool(keys) if reverse else has_more
    prev_out = _encode(order, keys[0]) if has_prev else None
    next_out = _encode(order, keys[-1]) if has_next else None
    return [row_mapper(row) for row in original], prev_out, next_out


def _validate_factory_args(default_size: int, max_size: int, params_dep: Any):
    if (
        type(default_size) is not int
        or type(max_size) is not int
        or not 1 <= default_size <= max_size
    ):
        raise ValueError("Require 1 <= default_page_size <= max_page_size")
    if params_dep is not None and not (
        callable(params_dep)
        and (
            inspect.iscoroutinefunction(params_dep)
            or inspect.iscoroutinefunction(type(params_dep).__call__)
        )
    ):
        raise TypeError("parameters_dependency must be async")


def _validate_cursor_name(name: str) -> str:
    if name != name.strip():
        raise ValueError("Cursor name cannot have surrounding whitespace")
    return name


def _validate_parameters[M: BaseModel](model: type[M], parameters: Any) -> M:
    try:
        return model.model_validate(parameters)
    except ValidationError as error:
        raise RequestValidationError(
            error.errors(include_url=False, include_input=False)
        ) from error


def encode(stmt: Select, values: Sequence[Any]) -> str:
    """Encode an opaque cursor token for a Select's ordering values."""
    order = _order(stmt)
    if (
        isinstance(values, (str, bytes, bytearray))
        or not isinstance(values, Sequence)
        or len(values) != len(order)
    ):
        raise ValueError("Cursor values must be a sequence matching the query ordering")
    return _encode(order, tuple(values))
