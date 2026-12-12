"""Fixed inspection program for the offline Python guest."""

MAX_BYTES = 1024 * 1024
PROGRAM = b"""\
import _csv

_csv.field_size_limit(16384)
try:
    with open('/input.csv', encoding='utf-8', newline='') as source:
        reader = _csv.reader(source, strict=True)
        columns = 0
        rows = 0
        for row in reader:
            if not rows:
                columns = len(row)
            rows += 1
            if not 0 < columns <= 128 or len(row) != columns or rows > 10000:
                raise ValueError
        if not rows:
            raise ValueError
    print(rows, columns)
except (UnicodeError, ValueError, _csv.Error):
    print('invalid')
"""
