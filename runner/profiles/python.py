"""Sandbox entry scripts for Python jobs and the fixed execution probe."""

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
GUEST = _CHECK_GUEST + """\
with open('/code.py', encoding='utf-8') as script:
    exec(compile(script.read(), 'run_python', 'exec'), {'__name__': '__main__'})
"""
