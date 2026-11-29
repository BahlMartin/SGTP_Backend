"""
Validación estricta de imágenes DataURL y binarios en memoria (anti-ReDoS,
verificación de magic bytes y prevención de bombas de descompresión antes de OpenCV).
"""
import base64
import binascii
import re
import struct
from typing import Tuple


class ImageValidationError(ValueError):
    """Error de validación de formato, firma o dimensiones de imagen."""


_DATA_URL_STRICT_RE = re.compile(
    r'^data:(image/(?:png|jpeg|webp))(?:;vhash=[0-9a-fA-F]{16,32})?;base64,([A-Za-z0-9+/=]+)$',
    re.IGNORECASE,
)

_PNG_MAGIC = b'\x89PNG\r\n\x1a\n'
_JPEG_MAGIC = b'\xff\xd8\xff'
_JPEG_SOF_MARKERS = frozenset({
    0xC0, 0xC1, 0xC2, 0xC3,
    0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB,
    0xCD, 0xCE, 0xCF,
})


def _extraer_dimensiones_png(raw: bytes) -> Tuple[int, int]:
    if len(raw) < 24 or not raw.startswith(_PNG_MAGIC) or raw[12:16] != b'IHDR':
        raise ImageValidationError("Cabecera PNG IHDR inválida o truncada.")
    width, height = struct.unpack('>II', raw[16:24])
    return int(width), int(height)


def _extraer_dimensiones_jpeg(raw: bytes) -> Tuple[int, int]:
    if len(raw) < 4 or not raw.startswith(_JPEG_MAGIC):
        raise ImageValidationError("Cabecera JPEG inválida.")
    pos = 2
    n = len(raw)
    while pos < n:
        while pos < n and raw[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = raw[pos]
        pos += 1
        if marker in (0x00, 0x01) or (0xD0 <= marker <= 0xD7) or marker == 0xD8:
            continue
        if marker in (0xD9, 0xDA):  # EOI o SOS
            break
        if pos + 2 > n:
            break
        seg_len = struct.unpack('>H', raw[pos:pos + 2])[0]
        if seg_len < 2 or pos + seg_len > n:
            raise ImageValidationError("Segmento JPEG inválido o truncado.")
        if marker in _JPEG_SOF_MARKERS:
            if seg_len < 7 or pos + 7 > n:
                raise ImageValidationError("Segmento SOF JPEG truncado.")
            height, width = struct.unpack('>HH', raw[pos + 3:pos + 7])
            return int(width), int(height)
        pos += seg_len
    raise ImageValidationError("No se encontró marcador SOF con dimensiones en JPEG.")


def _extraer_dimensiones_webp(raw: bytes) -> Tuple[int, int]:
    if len(raw) < 30 or raw[:4] != b'RIFF' or raw[8:12] != b'WEBP':
        raise ImageValidationError("Cabecera WebP RIFF/WEBP inválida o truncada.")
    chunk = raw[12:16]
    if chunk == b'VP8 ':
        if raw[23:26] != b'\x9d\x01\x2a':
            raise ImageValidationError("Cabecera WebP VP8 inválida.")
        width = struct.unpack('<H', raw[26:28])[0] & 0x3FFF
        height = struct.unpack('<H', raw[28:30])[0] & 0x3FFF
        return int(width), int(height)
    if chunk == b'VP8L':
        if raw[20] != 0x2F:
            raise ImageValidationError("Cabecera WebP VP8L inválida.")
        b0, b1, b2, b3 = raw[21], raw[22], raw[23], raw[24]
        width = 1 + (((b1 & 0x3F) << 8) | b0)
        height = 1 + (((b3 & 0x0F) << 10) | (b2 << 2) | ((b1 & 0xC0) >> 6))
        return int(width), int(height)
    if chunk == b'VP8X':
        width = 1 + int.from_bytes(raw[24:27], 'little')
        height = 1 + int.from_bytes(raw[27:30], 'little')
        return int(width), int(height)
    raise ImageValidationError("Chunk WebP no soportado o corrupto.")


def validar_bytes_imagen(
    raw: bytes,
    max_bytes: int = 8 * 1024 * 1024,
    max_width: int = 4096,
    max_height: int = 4096,
    max_pixels: int = 16_777_216,
    expected_mime: str = '',
) -> Tuple[str, int, int]:
    """
    Valida magic bytes y dimensiones reales desde cabeceras binarias antes de decodificar.
    Retorna (mime_detectado, width, height) o lanza ImageValidationError.
    """
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        raise ImageValidationError("Contenido binario de imagen vacío o inválido.")
    raw_bytes = bytes(raw)
    if len(raw_bytes) > max_bytes:
        raise ImageValidationError("La imagen supera el tamaño máximo permitido en bytes.")

    if raw_bytes.startswith(_PNG_MAGIC):
        detected_mime = 'image/png'
        width, height = _extraer_dimensiones_png(raw_bytes)
    elif raw_bytes.startswith(_JPEG_MAGIC):
        detected_mime = 'image/jpeg'
        width, height = _extraer_dimensiones_jpeg(raw_bytes)
    elif len(raw_bytes) >= 12 and raw_bytes[:4] == b'RIFF' and raw_bytes[8:12] == b'WEBP':
        detected_mime = 'image/webp'
        width, height = _extraer_dimensiones_webp(raw_bytes)
    else:
        raise ImageValidationError("Firma binaria (magic bytes) no corresponde a PNG, JPEG o WebP.")

    if expected_mime and detected_mime != expected_mime.lower():
        raise ImageValidationError(
            f"El MIME declarado ({expected_mime}) no coincide con la firma binaria ({detected_mime})."
        )

    if width <= 0 or height <= 0:
        raise ImageValidationError("Dimensiones de imagen inválidas (<= 0).")
    if width > max_width or height > max_height or (width * height) > max_pixels:
        raise ImageValidationError(
            f"Dimensiones de imagen ({width}x{height}) superan el límite permitido ({max_width}x{max_height})."
        )
    return detected_mime, width, height


def validar_data_url(
    data_url: str,
    max_len: int = 100_000,
    max_width: int = 2000,
    max_height: int = 1000,
    max_pixels: int = 1_000_000,
) -> Tuple[str, bytes, int, int]:
    """
    Valida un DataURL de imagen (PNG/JPEG/WebP) con protección anti-ReDoS,
    Base64 estricto, magic bytes y límites de dimensiones/píxeles.
    Retorna (mime_type, raw_bytes, width, height).
    """
    if not isinstance(data_url, str):
        raise ImageValidationError("El DataURL debe ser una cadena de texto.")
    cleaned = data_url.strip()
    if not cleaned:
        raise ImageValidationError("El DataURL está vacío.")
    # Verificar longitud ANTES del regex (anti-ReDoS)
    if len(cleaned) > max_len:
        raise ImageValidationError("El DataURL supera la longitud máxima permitida.")

    match = _DATA_URL_STRICT_RE.fullmatch(cleaned)
    if not match:
        raise ImageValidationError(
            "Formato DataURL inválido. Solo se admiten PNG, JPEG o WebP en base64."
        )

    mime_type = match.group(1).lower()
    b64_part = match.group(2)
    try:
        raw_bytes = base64.b64decode(b64_part, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ImageValidationError("Payload Base64 inválido.") from exc

    detected_mime, width, height = validar_bytes_imagen(
        raw_bytes,
        max_bytes=max_len,
        max_width=max_width,
        max_height=max_height,
        max_pixels=max_pixels,
        expected_mime=mime_type,
    )
    return detected_mime, raw_bytes, width, height


__all__ = [
    'ImageValidationError',
    'validar_bytes_imagen',
    'validar_data_url',
]
