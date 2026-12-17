"""Sandbox entry scripts for Python jobs and the fixed execution probe."""

from ..ipc import MAX_PYTHON_DIAGNOSTIC_BYTES


DIAGNOSTIC_PREFIX = b"OMNICHAT_PYTHON_ERROR "

_CHECK_GUEST = """\
import os

with open('/proc/gvisor/kernel_is_gvisor', 'rb'):
    pass
assert os.geteuid() == os.getegid() == 65534
assert not os.path.exists('/home') and not os.path.exists('/dev/nvidiactl')
with open('/proc/self/status') as status:
    assert int(next(line for line in status if line.startswith('CapEff:')).split()[1], 16) == 0
"""
FIXED_PROBE_GUEST = _CHECK_GUEST + """\
import time

print('ready', flush=True)
time.sleep(5)
print(sum(i * i for i in range(1, 11)))
"""
GUEST = _CHECK_GUEST + f"""\
import sys

sys.path.append('/usr/lib/python3.12/site-packages')
program = 'run_python'
try:
    with open('/code.py', encoding='utf-8') as script:
        exec(compile(script.read(), program, 'exec'), {{'__name__': '__main__'}})
except Exception as error:
    line = None
    trace = error.__traceback__
    while trace is not None:
        if trace.tb_frame.f_code.co_filename == program:
            line = trace.tb_lineno
        trace = trace.tb_next
    if isinstance(error, SyntaxError) and error.filename == program:
        line = error.lineno
    location = f' on line {{line}}' if line is not None else ''
    message = str(error.msg) if isinstance(error, SyntaxError) else str(error)
    detail = f'{{type(error).__name__}}{{location}}: {{message[:{MAX_PYTHON_DIAGNOSTIC_BYTES}]}}'
    detail = ''.join(char if char.isprintable() else ' ' for char in detail)
    detail = detail.encode('utf-8', errors='replace')[:{MAX_PYTHON_DIAGNOSTIC_BYTES}]
    detail = detail.decode('utf-8', errors='ignore').encode('utf-8')
    os.write(2, b'\\n' + {DIAGNOSTIC_PREFIX!r} + detail + b'\\n')
    raise SystemExit(1) from None
"""
