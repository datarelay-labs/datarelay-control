"""Opt-in pagination on existing catalog GET paths.

Unpaged callers keep their current list response. Paged callers also receive
X-Total-Count. The count and page are current reads, not a multi-page snapshot.
"""
from dataclasses import dataclass
from typing import Annotated
from fastapi import HTTPException, Query, Response

MAX_CATALOG_PAGE_SIZE = 100
MAX_CATALOG_OFFSET = 1_000_000
TOTAL_HEADER = "X-Total-Count"

@dataclass(frozen=True)
class CatalogPage:
    offset: int = 0
    limit: int | None = None

    def __post_init__(self):
        if type(self.offset) is not int or not 0 <= self.offset <= MAX_CATALOG_OFFSET:
            raise ValueError("invalid catalog offset")
        if self.limit is None:
            if self.offset:
                raise ValueError("offset requires a limit")
        elif type(self.limit) is not int or not 1 <= self.limit <= MAX_CATALOG_PAGE_SIZE:
            raise ValueError("invalid catalog limit")

    def load(self, query, response: Response):
        if self.limit is None:
            return query.all()
        total = query.order_by(None).count()
        rows = query.offset(self.offset).limit(self.limit).all()
        response.headers[TOTAL_HEADER] = str(total)
        return rows

    def slice(self, rows, response: Response):
        if self.limit is None:
            return rows
        response.headers[TOTAL_HEADER] = str(len(rows))
        return rows[self.offset:self.offset + self.limit]


def catalog_page(
    page_offset: Annotated[int, Query(ge=0, le=MAX_CATALOG_OFFSET)] = 0,
    page_limit: Annotated[int | None, Query(ge=1, le=MAX_CATALOG_PAGE_SIZE)] = None,
) -> CatalogPage:
    try:
        return CatalogPage(page_offset, page_limit)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
