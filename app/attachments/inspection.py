import asyncio
from pathlib import PurePosixPath
import unicodedata
from typing import BinaryIO

from app.upstreams.sandbox_pool.client import MAX_CSV_BYTES, SandboxPool


class InvalidCSV(ValueError):
    pass


def csv_name(provided: str) -> str:
    name = PurePosixPath(provided.replace("\\", "/")).name
    if (not name or len(name) > 128 or not name.lower().endswith(".csv")
            or any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in name)):
        raise InvalidCSV("Choose a CSV with a valid file name.")
    return name


async def inspect_csv(
    pool: SandboxPool, source: BinaryIO, size: int, *, owner: str, deadline: float | None = None,
) -> dict:
    if not 0 < size <= MAX_CSV_BYTES:
        raise InvalidCSV("The CSV must contain data and fit within 1 MiB.")
    if deadline is None:
        deadline = asyncio.get_running_loop().time() + 46
    result = await pool.inspect_csv(deadline, source, size, fairness_key=owner)
    if result is None:
        raise InvalidCSV("Expected a UTF-8 comma-separated CSV with consistent columns.")
    return result
