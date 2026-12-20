import asyncio
from pathlib import PurePosixPath
import unicodedata
from typing import BinaryIO

from app.config import LIMITS
from app.upstreams.sandbox.client import MAX_CSV_BYTES, SandboxPool


class InvalidCSV(ValueError):
    pass


def csv_name(provided: str) -> str:
    name = PurePosixPath(provided.replace("\\", "/")).name
    if (not name or len(name) > LIMITS.csv_name_chars or not name.lower().endswith(".csv")
            or any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in name)):
        raise InvalidCSV("Choose a CSV with a valid file name.")
    return name


async def inspect_csv(
    pool: SandboxPool, source: BinaryIO, size: int, *, owner: str, deadline: float | None = None,
) -> dict:
    if not 0 < size <= MAX_CSV_BYTES:
        raise InvalidCSV(f"The CSV must contain data and fit within {MAX_CSV_BYTES:,} bytes.")
    if deadline is None:
        deadline = asyncio.get_running_loop().time() + LIMITS.csv_inspection_timeout_s
    result = await pool.inspect_csv(deadline, source, size, fairness_key=owner)
    if result is None:
        raise InvalidCSV("Expected a UTF-8 comma-separated CSV with consistent columns.")
    if result["records"] > LIMITS.csv_upload_rows or result["columns"] > LIMITS.csv_upload_columns:
        raise InvalidCSV(f"CSV files can have up to {LIMITS.csv_upload_rows:,} rows and "
                         f"{LIMITS.csv_upload_columns:,} columns.")
    return result
