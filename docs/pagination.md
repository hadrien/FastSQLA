# Pagination

## `fastapi.Page[T]`

::: fastsqla.Page
    options:
        heading_level: false
        show_source: false


## `fastsqla.Paginate`

::: fastsqla.Paginate
    options:
        heading_level: false
        show_source: false

## `SQLAlchemy` example

``` py title="example.py" hl_lines="25 26 27"
from fastapi import FastAPI
from fastsqla import Base, Paginate, Page, lifespan
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Mapped, mapped_column

app = FastAPI(lifespan=lifespan)

class Hero(Base):
    __tablename__ = "hero"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(unique=True)
    secret_identity: Mapped[str]
    age: Mapped[int]


class HeroModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    secret_identity: str
    age: int


@app.get("/heros", response_model=Page[HeroModel]) # (1)!
async def list_heros(paginate: Paginate): # (2)!
    return await paginate(select(Hero)) # (3)!
```

1.  The endpoint returns a `Page` model of `HeroModel`.
2.  Just define an argument with type `Paginate` to get an async `paginate` function
    injected in your endpoint function.
3.  Await the `paginate` function with the `SQLAlchemy` select statement to get the
    paginated result.

To add filtering, just add whatever query parameters you need to the endpoint:

```python
@app.get("/heros", response_model=Page[HeroModel])
async def list_heros(paginate: Paginate, age:int | None = None):
    stmt = select(Hero)
    if age:
        stmt = stmt.where(Hero.age == age)
    return await paginate(stmt)
```

## Forward-only cursor pagination

Use cursor pagination to load the next batch of results, such as a "Load more" list.
Each response includes a cursor pointing after the last returned item.

Import `Page` and `Paginate` from `fastsqla.cursor`. The top-level imports use offset/limit
pagination. Using `Hero` and `HeroModel` from the example above:

```python { .annotate }
from fastsqla.cursor import Page, Paginate

@app.get("/heroes")
async def list_heroes(paginate: Paginate[Hero]) -> Page[HeroModel]: # (1)!
    return await paginate(select(Hero).order_by(Hero.id)) # (2)!
```

1.  `Paginate` adds optional `next_cursor` and `limit` query parameters. The default page
    size is 10, with a maximum of 1000.
2.  Order by a unique, non-null column so each item has a definite position.

Request `/heroes` for the first page. The response contains `data` and
`meta.next_cursor`. Pass that cursor as the next request's `next_cursor` query parameter.
When `next_cursor` is `null`, there are no more results.

### Filters in a JSON body

Query pagination also works on POST endpoints. Keep filters in the request model and
use `new_pagination()` to configure the injectable `Paginate` type:

```python { .annotate }
from typing import Literal
from fastsqla.cursor import Page, new_pagination
from pydantic import BaseModel, ConfigDict, Field

Paginate = new_pagination(default_page_size=5, max_page_size=50)

class HeroSearch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    min_age: int | None = Field(None, ge=0)
    order_by: Literal["age", "name"] = "age"

@app.post("/heroes/search")
async def search_heroes(body: HeroSearch, paginate: Paginate[Hero]) -> Page[HeroModel]:
    column = {"age": Hero.age, "name": Hero.name}[body.order_by]
    stmt = select(Hero).order_by(column, Hero.id) # (1)!
    if body.min_age is not None:
        stmt = stmt.where(Hero.age >= body.min_age)
    return await paginate(stmt)
```

1.  `Hero.id` breaks ties when several heroes have the same age or name.

Send this body to `POST /heroes/search?limit=10`:

```json
{"min_age": 18, "order_by": "name"}
```

To continue, add the returned cursor to the query string. Keep the filters and ordering
unchanged; omit the cursor to start a different search. Invalid cursors return
`HTTP 422 Unprocessable Content`.

### Custom parameter dependency

Supply a FastAPI dependency to choose where pagination parameters come from. For example,
use `after` and `size` as query parameter names:

```python
from fastapi import Query
from fastsqla.cursor import PaginationParameters, new_pagination

async def get_parameters(
    after: str | None = Query(None),
    size: int | None = Query(None),
) -> PaginationParameters:
    return {"cursor_name": "after", "cursor": after, "limit": size}

Paginate = new_pagination(
    default_page_size=5,
    max_page_size=50,
    parameters_dependency=get_parameters,
)
```

Use this `Paginate[Hero]` in the endpoint signature. The dependency must be async and
return a cursor name, cursor value, and limit. A `None` limit uses the configured default;
limits outside `1..max_page_size` return `HTTP 422 Unprocessable Content`. The cursor
name becomes the response metadata key: pass `meta.after` as `?after=...` to continue.
The final page contains `"meta": {"after": null}`.

### Choosing a query

Order by non-null columns with a unique tie-breaker for the whole result set. Ascending,
descending, and mixed directions are supported. Prefer immutable keys: changing a sort
value during traversal can skip or repeat an item.

!!! note "Supported queries"

    Use entity or column selections without outer joins, grouping, `DISTINCT`, unions,
    or existing limits/offsets. Ordering expressions, nullable keys, and SQLite decimal
    ordering are unsupported. SQLite can round decimal values when reading them, which
    loses the exact cursor position.

For column selections, set `row_mapper=lambda row: row._mapping` on
`new_pagination()`. The default mapper returns the first selected entity or value.
Each SQL row must produce one response item; filtering or deduplicating rows in the
mapper breaks pagination.

Cursors contain readable ordering values. Apply authorization on every request and keep
sensitive fields out of the ordering keys.

## Bidirectional cursor pagination

Use `fastsqla.cursor.bidirectional` for previous/next traversal in a single SQL query
while preserving canonical `ORDER BY` ordering on both forward and backward pages:

```python { .annotate }
from fastsqla.cursor import bidirectional

@app.get("/heroes")
async def list_heroes(
    paginate: bidirectional.Paginate[Hero], # (1)!
) -> bidirectional.Page[HeroModel]:
    return await paginate(select(Hero).order_by(Hero.id)) # (2)!
```

1.  `bidirectional.Paginate` adds optional `previous_cursor`, `next_cursor`, and `limit`
    query parameters. The default page size is 10, with a maximum of 1000.
2.  Order by non-null columns with a unique tie-breaker. The same query rules from
    [Choosing a query](#choosing-a-query) apply.

### Query parameters

| Parameter         | Type      | Default | Constraints / Description                                                                    |
|-------------------|-----------|---------|----------------------------------------------------------------------------------------------|
| `previous_cursor` | `string`  | omitted | Non-empty opaque cursor. Returns up to `limit` items strictly before it, in canonical order. |
| `next_cursor`     | `string`  | omitted | Non-empty opaque cursor. Returns up to `limit` items strictly after it, in canonical order.  |
| `limit`           | `integer` | `10`    | Page size between `1` and `max_page_size` (`1000` by default).                               |

All invalid parameter combinations return `HTTP 422 Unprocessable Content`:

- `previous_cursor` and `next_cursor` are mutually exclusive; passing both returns
  `HTTP 422`.
- Empty cursor strings, malformed cursors, or cursors whose ordering or key types do not
  match the query return `HTTP 422`.
- A `limit` outside `1..max_page_size` returns `HTTP 422`.

### Response body

`bidirectional.Page[T]` serializes to a JSON object with `data` and `meta`:

```json
{
  "data": [
    {
      "id": 3,
      "name": "Superman",
      "secret_identity": "Clark Kent",
      "age": 30
    },
    {
      "id": 4,
      "name": "Batman",
      "secret_identity": "Bruce Wayne",
      "age": 35
    }
  ],
  "meta": {
    "previous_cursor": "eyJ2IjoxLCJvcmRlciI6W1siaGVybyIsImlkIixmYWxzZSwiaW50Il1dLCJ2YWx1ZXMiOlszXX0",
    "next_cursor": "eyJ2IjoxLCJvcmRlciI6W1siaGVybyIsImlkIixmYWxzZSwiaW50Il1dLCJ2YWx1ZXMiOls0XX0"
  }
}
```

| Field                  | Type               | Description                                                                                                                   |
|------------------------|--------------------|-------------------------------------------------------------------------------------------------------------------------------|
| `data`                 | `array`            | Page items in the query's canonical `ORDER BY` order, even when fetched with `previous_cursor`.                               |
| `meta`                 | `object`           | Object containing exactly two keys (`previous_cursor` and `next_cursor` by default).                                          |
| `meta.previous_cursor` | `string` or `null` | Cursor pointing at the first returned item, or `null` on an uncursored first page, an empty page, or when reaching the start. |
| `meta.next_cursor`     | `string` or `null` | Cursor pointing at the last returned item, or `null` on an empty page or when an initial or forward request reaches the end.  |

In Python, `page.meta` (`fastsqla.cursor.bidirectional.Meta`) exposes `.previous_cursor`
and `.next_cursor` properties even when custom cursor names are configured.

### Custom parameter dependency

Use `bidirectional.new_pagination()` to configure `default_page_size`, `max_page_size`,
`row_mapper`, or an async `parameters_dependency` returning
`bidirectional.PaginationParameters`:

```python
from fastapi import Query
from fastsqla.cursor import bidirectional

async def get_parameters(
    before: str | None = Query(None, min_length=1),
    after: str | None = Query(None, min_length=1),
    size: int | None = Query(None),
) -> bidirectional.PaginationParameters:
    return {
        "previous_cursor_name": "before",
        "next_cursor_name": "after",
        "previous_cursor": before,
        "next_cursor": after,
        "limit": size,
    }

Paginate = bidirectional.new_pagination(
    default_page_size=5,
    max_page_size=50,
    parameters_dependency=get_parameters,
)
```

`previous_cursor_name` and `next_cursor_name` become the two keys in `meta` (for example,
`"meta": {"before": ..., "after": ...}`). Both names must be distinct, non-empty strings
without surrounding whitespace; invalid values return `HTTP 422 Unprocessable Content`.

### Encoding a cursor for detail endpoints

Use `fastsqla.cursor.encode(stmt, values)` (also exported as `bidirectional.encode`) to
emit an opaque cursor matching a list endpoint's `ORDER BY` without running an extra
query, for example on a detail endpoint so clients can open a window around that item:

```python
from fastsqla.cursor import encode

stmt = select(Hero).order_by(Hero.id)
cursor = encode(stmt, [hero.id])
```

## `SQLModel` example

```python
from fastapi import FastAPI
from fastsqla import Page, Paginate, Session
from sqlmodel import Field, SQLModel
from sqlalchemy import select


class Hero(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    name: str
    secret_identity: str
    age: int


@app.get("/heroes", response_model=Page[Hero])
async def get_heroes(paginate: Paginate):
    return await paginate(select(Hero))
```
