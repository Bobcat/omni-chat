import asyncio
from pathlib import PurePosixPath
import unicodedata
from typing import BinaryIO

from app.tools.contract import ToolError
from app.upstreams.runner.client import PythonRunnerClient


MAX_CSV_BYTES = 1024 * 1024
MAX_FILES_PER_OWNER = 10
MAX_FILES_TOTAL = 128


class InvalidCSV(ValueError):
    pass


def csv_name(provided: str) -> str:
    name = PurePosixPath(provided.replace("\\", "/")).name
    if (not name or len(name) > 128 or not name.lower().endswith(".csv")
            or any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in name)):
        raise InvalidCSV("Choose a CSV with a valid file name.")
    return name


async def inspect_csv(runner: PythonRunnerClient, source: BinaryIO, size: int, deadline: float | None = None) -> dict:
    if not 0 < size <= MAX_CSV_BYTES:
        raise InvalidCSV("The CSV must contain data and fit within 1 MiB.")
    await runner.refresh()
    if deadline is None:
        deadline = asyncio.get_running_loop().time() + 14
    result = await runner.inspect_csv(deadline, source, size)
    if result == "invalid\n":
        raise InvalidCSV("Expected a UTF-8 comma-separated CSV with consistent columns.")
    fields = result.split()
    if (len(fields) != 2 or not all(field.isascii() and field.isdecimal() and len(field) <= 5 for field in fields)):
        raise ToolError("The CSV inspector returned an invalid result.")
    rows, columns = map(int, fields)
    if not 0 < rows <= 10000 or not 0 < columns <= 128:
        raise ToolError("The CSV inspector returned an invalid result.")
    return {"records": rows, "columns": columns}
