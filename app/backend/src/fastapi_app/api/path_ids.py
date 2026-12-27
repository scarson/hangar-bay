# ABOUTME: The path-parameter type for the id of a row whose primary key is an INTEGER column.
# ABOUTME: An id beyond that width cannot exist, and unrefused it fails in the driver as a 500.
from typing import Annotated

from fastapi import Path

from ..schemas.contracts import INTEGER_MAX

RowId = Annotated[int, Path(ge=1, le=INTEGER_MAX)]
