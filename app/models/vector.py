"""SQLAlchemy type for the pgvector extension installed in public."""

from collections.abc import Sequence

from sqlalchemy import cast
from sqlalchemy.types import UserDefinedType


class Vector(UserDefinedType):
    cache_ok = True

    def __init__(self, dimensions: int | None = None):
        self.dimensions = dimensions

    def get_col_spec(self, **kwargs):
        if self.dimensions is None:
            return "public.vector"
        return f"public.vector({self.dimensions})"

    def bind_expression(self, bindvalue):
        return cast(bindvalue, self)

    def bind_processor(self, dialect):
        def encode(value: Sequence[float] | None):
            if value is None:
                return None
            return "[" + ",".join(str(float(item)) for item in value) + "]"

        return encode

    def result_processor(self, dialect, coltype):
        def decode(value: str | None):
            if value is None:
                return None
            return [float(item) for item in value[1:-1].split(",")]

        return decode
