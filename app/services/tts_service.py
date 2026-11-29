"""
Servicio de síntesis de voz (TTS) con edge-tts y caché LRU acotada en memoria RAM.
"""
import asyncio
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import logging
import re
import threading
from typing import Any, Dict, List, Tuple

from django.core.exceptions import ValidationError
import edge_tts

logger = logging.getLogger('app.services.tts')

PREFIJO_HABLADO_MAP = {
    'ext': 'Extracción',
    'g': 'Guardia',
    'med': 'Médicos',
    'csl': 'Consulta',
}


class TTSService:
    """
    Genera audio MP3 en español para los monitores de Admisión y Box
    usando edge-tts con timeout estricto de 4s y caché LRU acotada (~4 MB RAM).

    ADVERTENCIA DE PRIVACIDAD / PHI (Decisión Q2):
    Actualmente `generar_audio_box` / `construir_texto_box` envía el nombre completo
    del paciente (`paciente_display`, PHI) al servicio externo de Microsoft vía `edge-tts`.
    Mejora futura obligatoria al disponer de >= 1 GB RAM o servidor local dedicado:
    migrar la síntesis de voz a Piper TTS local (modelo `es_AR-daniela-high`) para
    eliminar por completo la transmisión de PHI a terceros.
    """

    ALLOWED_VOICES: List[str] = [
        'es-AR-ElenaNeural',
        'es-AR-TomasNeural',
        'es-MX-DaliaNeural',
        'es-MX-JorgeNeural',
        'es-ES-ElviraNeural',
        'es-ES-AlvaroNeural',
    ]

    VOCES_DISPONIBLES: List[Dict[str, str]] = [
        {'id': 'es-AR-ElenaNeural', 'label': 'Elena · Argentina (Femenina)', 'pais': 'AR', 'genero': 'F'},
        {'id': 'es-AR-TomasNeural', 'label': 'Tomás · Argentina (Masculina)', 'pais': 'AR', 'genero': 'M'},
        {'id': 'es-MX-DaliaNeural', 'label': 'Dalia · México (Femenina)', 'pais': 'MX', 'genero': 'F'},
        {'id': 'es-MX-JorgeNeural', 'label': 'Jorge · México (Masculina)', 'pais': 'MX', 'genero': 'M'},
        {'id': 'es-ES-ElviraNeural', 'label': 'Elvira · España (Femenina)', 'pais': 'ES', 'genero': 'F'},
        {'id': 'es-ES-AlvaroNeural', 'label': 'Álvaro · España (Masculina)', 'pais': 'ES', 'genero': 'M'},
    ]

    DEFAULT_VOZ_ADMISION = 'es-AR-ElenaNeural'
    DEFAULT_VOZ_BOX = 'es-AR-TomasNeural'
    MIN_SPEED = 0.85
    MAX_SPEED = 1.15
    TIMEOUT_SECONDS = 4.0
    MAX_CACHE_ITEMS = 60
    MAX_CACHE_BYTES = 4 * 1024 * 1024  # ~4 MB

    _cache: OrderedDict[Tuple[str, str, str], bytes] = OrderedDict()
    _cache_bytes: int = 0
    _cache_lock = threading.Lock()

    @classmethod
    def validar_voz(cls, voz: Any, default: str = DEFAULT_VOZ_ADMISION) -> str:
        voz_str = str(voz or '').strip()
        if not voz_str:
            return default
        if voz_str not in cls.ALLOWED_VOICES:
            raise ValidationError(
                f"Voz '{voz_str}' no permitida. Opciones válidas: {', '.join(cls.ALLOWED_VOICES)}"
            )
        return voz_str

    @classmethod
    def normalizar_velocidad(cls, velocidad: Any) -> float:
        try:
            val = float(velocidad)
        except (TypeError, ValueError):
            return 1.0
        return round(max(cls.MIN_SPEED, min(cls.MAX_SPEED, val)), 2)

    @classmethod
    def velocidad_a_rate(cls, velocidad: Any) -> str:
        speed = cls.normalizar_velocidad(velocidad)
        pct = int(round((speed - 1.0) * 100))
        return f"{pct:+d}%"

    @classmethod
    def formatear_turno_hablado(cls, numero_llamado: Any) -> str:
        raw = str(numero_llamado or '').strip()
        if not raw:
            return ''
        match = re.match(r'^(Ext|G|Med|Csl)[-\s]*(\d+)$', raw, re.IGNORECASE)
        if match:
            pref_raw, num_str = match.groups()
            label = PREFIJO_HABLADO_MAP.get(pref_raw.lower(), pref_raw)
            return f"{label} {int(num_str)}"
        return raw.replace('-', ' ')

    @classmethod
    def prefijo_rellamado(cls, intentos: Any) -> str:
        try:
            intento_num = int(intentos or 1)
        except (TypeError, ValueError):
            intento_num = 1
        if intento_num == 2:
            return 'Segundo llamado. '
        if intento_num >= 3:
            return 'Último llamado. '
        return ''

    @classmethod
    def construir_texto_admision(cls, numero_llamado: Any, intentos: int = 1) -> str:
        prefix = cls.prefijo_rellamado(intentos)
        spoken_turn = cls.formatear_turno_hablado(numero_llamado)
        return f"{prefix}Turno {spoken_turn}, acercarse a admisión"

    @classmethod
    def construir_texto_box(
        cls,
        paciente_display: str,
        numero_llamado: Any,
        box_numero: Any,
        intentos: int = 1,
    ) -> str:
        prefix = cls.prefijo_rellamado(intentos)
        spoken_turn = cls.formatear_turno_hablado(numero_llamado)
        nombre = str(paciente_display or '').strip()
        box_str = str(box_numero or '').strip()
        if nombre:
            return f"{prefix}{nombre}, turno {spoken_turn}, pasar al box {box_str}"
        return f"{prefix}Turno {spoken_turn}, pasar al box {box_str}"

    @classmethod
    def _get_cached(cls, key: Tuple[str, str, str]) -> bytes | None:
        with cls._cache_lock:
            audio = cls._cache.get(key)
            if audio is not None:
                cls._cache.move_to_end(key)
            return audio

    @classmethod
    def _set_cached(cls, key: Tuple[str, str, str], audio: bytes) -> None:
        size = len(audio)
        if size == 0 or size > cls.MAX_CACHE_BYTES:
            return
        with cls._cache_lock:
            if key in cls._cache:
                old = cls._cache.pop(key)
                cls._cache_bytes -= len(old)
            while (
                len(cls._cache) >= cls.MAX_CACHE_ITEMS
                or (cls._cache_bytes + size) > cls.MAX_CACHE_BYTES
            ) and cls._cache:
                _, evicted = cls._cache.popitem(last=False)
                cls._cache_bytes -= len(evicted)
            cls._cache[key] = audio
            cls._cache_bytes += size

    @classmethod
    def limpiar_cache(cls) -> None:
        with cls._cache_lock:
            cls._cache.clear()
            cls._cache_bytes = 0

    @classmethod
    async def _sintetizar_async(cls, text: str, voice: str, rate_str: str) -> bytes:
        communicate = edge_tts.Communicate(
            text=text,
            voice=voice,
            rate=rate_str,
            connect_timeout=int(cls.TIMEOUT_SECONDS),
            receive_timeout=int(cls.TIMEOUT_SECONDS),
        )
        buffer = BytesIO()
        async for chunk in communicate.stream():
            if chunk.get('type') == 'audio':
                data = chunk.get('data')
                if data:
                    buffer.write(data)
        audio_bytes = buffer.getvalue()
        if not audio_bytes:
            raise RuntimeError("edge-tts no devolvió datos de audio.")
        return audio_bytes

    @classmethod
    def _run_async_synthesis(cls, text: str, voice: str, rate_str: str) -> bytes:
        async def _runner():
            return await asyncio.wait_for(
                cls._sintetizar_async(text, voice, rate_str),
                timeout=cls.TIMEOUT_SECONDS,
            )

        try:
            asyncio.get_running_loop()
            in_running_loop = True
        except RuntimeError:
            in_running_loop = False

        if in_running_loop:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(asyncio.run, _runner())
                return future.result(timeout=cls.TIMEOUT_SECONDS + 1.0)
        return asyncio.run(_runner())

    @classmethod
    def sintetizar(cls, text: str, voice: str, velocidad: float = 1.0) -> bytes:
        voz_validada = (
            voice if voice in cls.ALLOWED_VOICES else cls.DEFAULT_VOZ_ADMISION
        )
        rate_str = cls.velocidad_a_rate(velocidad)
        cache_key = (text, voz_validada, rate_str)

        cached = cls._get_cached(cache_key)
        if cached is not None:
            return cached

        audio_bytes = cls._run_async_synthesis(text, voz_validada, rate_str)
        cls._set_cached(cache_key, audio_bytes)
        return audio_bytes

    @classmethod
    def generar_audio_admision(
        cls,
        numero_llamado: str,
        intentos: int = 1,
        voz: str | None = None,
        velocidad: float | None = None,
    ) -> bytes:
        from app.models.monitor import ConfiguracionMonitores

        if voz is None or velocidad is None:
            config = ConfiguracionMonitores.get_solo()
            voz = voz or config.voz_admision
            velocidad = config.velocidad_voz if velocidad is None else velocidad

        texto = cls.construir_texto_admision(numero_llamado, intentos=intentos)
        return cls.sintetizar(texto, voz, velocidad)

    @classmethod
    def generar_audio_box(
        cls,
        paciente_display: str,
        numero_llamado: str,
        box_numero: Any,
        intentos: int = 1,
        voz: str | None = None,
        velocidad: float | None = None,
    ) -> bytes:
        from app.models.monitor import ConfiguracionMonitores

        if voz is None or velocidad is None:
            config = ConfiguracionMonitores.get_solo()
            voz = voz or config.voz_box
            velocidad = config.velocidad_voz if velocidad is None else velocidad

        texto = cls.construir_texto_box(
            paciente_display=paciente_display,
            numero_llamado=numero_llamado,
            box_numero=box_numero,
            intentos=intentos,
        )
        return cls.sintetizar(texto, voz, velocidad)

    @classmethod
    def generar_preview(
        cls,
        canal: str = 'admision',
        voz: str | None = None,
        velocidad: float = 1.0,
    ) -> bytes:
        canal_norm = str(canal or 'admision').strip().lower()
        if canal_norm == 'box':
            voz_def = cls.DEFAULT_VOZ_BOX
            voz_val = cls.validar_voz(voz, default=voz_def)
            texto = cls.construir_texto_box('María Gómez', 'Ext-01', 3, intentos=1)
        else:
            voz_def = cls.DEFAULT_VOZ_ADMISION
            voz_val = cls.validar_voz(voz, default=voz_def)
            texto = cls.construir_texto_admision('Ext-01', intentos=1)

        speed_val = cls.normalizar_velocidad(velocidad)
        return cls.sintetizar(texto, voz_val, speed_val)


__all__ = ['TTSService']
