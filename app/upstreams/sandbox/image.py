"""Decode one image in an isolated job. Only packed RGB can cross back into a PNG."""

import asyncio
import struct
import zlib

from app.config import LIMITS
from .client import SandboxError
from .files import Entry


MAX_IMAGE_BYTES = 8 << 20
SIDE = 1536
RGB_LIMIT = 4 + 3 * SIDE**2
_DECODER = f"""python3 <<'PY'
import struct
from PIL import Image, ImageOps

# Pillow raises above twice this threshold, including before WebP canvas allocation.
Image.MAX_IMAGE_PIXELS = 8_000_000
with Image.open('/input/image', formats=('JPEG', 'PNG', 'WEBP')) as source:
    # Phone JPEGs can carry an auxiliary image. Read only the primary frame.
    if source.format != 'MPO' and getattr(source, 'n_frames', 1) != 1:
        raise ValueError('Animated image')
    image = ImageOps.exif_transpose(source)
    if image.mode == 'I;16':
        image = image.convert('I').point(lambda value: value * (1 / 256))
    if image.has_transparency_data:
        rgba = image.convert('RGBA')
        image = Image.new('RGB', image.size, 'white')
        image.paste(rgba, mask=rgba.getchannel('A'))
    image = image.convert('RGB')
    image.thumbnail(({SIDE}, {SIDE}))
    with open('/output/rgb', 'wb') as out:
        out.write(struct.pack('!HH', *image.size))
        out.write(image.tobytes())
PY"""


def _chunk(kind, data):
    return struct.pack("!I", len(data)) + kind + data + struct.pack("!I", zlib.crc32(data, zlib.crc32(kind)))


def _png(raw):
    if not raw or len(raw) < 4:
        raise ValueError
    w, h = struct.unpack_from("!HH", raw)
    if not (1 <= w <= SIDE and 1 <= h <= SIDE and len(raw) == 4 + w * h * 3):
        raise ValueError
    header = struct.pack("!IIBBBBB", w, h, 8, 2, 0, 0, 0)
    stride = 3 * w
    rows = b"".join(b"\0" + raw[i:i + stride] for i in range(4, len(raw), stride))
    png = (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", header)
           + _chunk(b"IDAT", zlib.compress(rows, 1)) + _chunk(b"IEND", b""))
    if len(png) > MAX_IMAGE_BYTES:
        raise ValueError
    return w, h, png


async def decode_image(runner, owner, data, admitted=None, *, public=False):
    result = await runner.run(
        asyncio.get_running_loop().time() + LIMITS.code_timeout_s, fairness_key=owner, code=_DECODER,
        files=(Entry("input/image", data, 0),), on_admitted=admitted, output_limit=RGB_LIMIT, public=public,
    )
    if result.stop_reason:
        raise SandboxError(f"Image decoding stopped ({result.stop_reason}).")
    if (result.exit_code != 0 or result.files_error or not result.output
            or len(result.output) != 1 or result.output[0].path != "output/rgb"):
        raise ValueError
    return await asyncio.to_thread(_png, result.output[0].data)


async def decoder_ready(runner):
    if not runner or not runner.available:
        return False
    sample = _png(b"\0\1\0\1abc")
    try:
        return await decode_image(runner, "image-check", sample[2]) == sample
    except (SandboxError, ValueError, TimeoutError):
        return False
