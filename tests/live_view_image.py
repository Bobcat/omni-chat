"""Run with python -m tests.live_view_image after installing the pinned Sandbox Pool image."""

import asyncio

from app.config import LIMITS
from app.upstreams.sandbox.client import SandboxPool
from app.upstreams.sandbox.image import _png, decode_image


FIXTURES = """python3 <<'PY'
from PIL import Image

main = Image.new("RGB", (4, 3), "white")
extra = Image.new("RGB", (4, 3), "black")
main.save("/output/phone.jpg", format="MPO", save_all=True, append_images=[extra])
gray = Image.frombytes("I;16", (4, 1), bytes.fromhex("0000 8000 0080 ffff"))
gray.save("/output/gray.png")
for ext in ("png", "webp"):
    main.save("/output/animated." + ext, save_all=True, append_images=[extra], duration=100)
PY"""


async def check():
    pool = SandboxPool.configured()
    if not pool or not pool.available:
        raise RuntimeError("Sandbox Pool is unavailable")
    owner = "image-check"
    result = await pool.run(asyncio.get_running_loop().time() + LIMITS.code_timeout_s,
                            code=FIXTURES, fairness_key=owner)
    samples = {f.path: f.data for f in result.output or ()}
    for path, raw in (("output/phone.jpg", b"\0\4\0\3" + b"\xff" * 36),
                      ("output/gray.png", b"\0\4\0\1" + b"\0" * 6 + b"\x80" * 3 + b"\xff" * 3)):
        if await decode_image(pool, owner, samples[path]) != _png(raw):
            raise AssertionError(path)
    for ext in ("png", "webp"):
        try:
            await decode_image(pool, owner, samples["output/animated." + ext])
        except ValueError:
            continue
        raise AssertionError(f"Accepted animated {ext}")
    print("PASS primary JPEG, 16-bit grayscale PNG and animation rejection")


if __name__ == "__main__":
    asyncio.run(check())
