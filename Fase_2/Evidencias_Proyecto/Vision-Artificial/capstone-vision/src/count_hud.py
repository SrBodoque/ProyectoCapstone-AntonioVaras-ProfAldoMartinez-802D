"""Presentacion del conteo en vivo: panel superior derecho y marcas por persona.

Solo dibuja sobre el frame ya procesado. No lee ni modifica el contador, el
tracker, la persistencia ni la comunicacion con Django. Cualquier fallo de
dibujo se registra una vez y se omite: nunca interrumpe la sesion de conteo.

Rendimiento: el fondo del panel (con cabecera, etiquetas y acentos) se genera
una vez por tamaño; las cifras y la linea secundaria son parches pequeños
cacheados por texto. Cada frame solo compone arrays ya preparados.
"""

import logging
import os
from dataclasses import dataclass
from functools import lru_cache

from .zones import bottom_center

# numpy y Pillow se importan dentro de cada funcion (como zones.draw_regions):
# importar src.track_count debe seguir siendo liviano (ver test_counting_config).

LOGGER = logging.getLogger(__name__)

# Paleta. RGB para componer el panel; BGR para dibujar con OpenCV.
TURQUOISE_RGB = (47, 217, 197)
TURQUOISE_BGR = TURQUOISE_RGB[::-1]
NUMBER_RGB = (246, 248, 249)
LABEL_RGB = (168, 178, 186)
MUTED_RGB = (130, 141, 150)
PANEL_RGB = (16, 21, 26)
PANEL_ALPHA = .76
SEPARATOR_ALPHA = .16
BORDER_ALPHA = .10
UNTRACKED_BGR = (0, 180, 255)
CHIP_BGR = (26, 21, 16)
COLORS = {"accent": TURQUOISE_RGB, "label": LABEL_RGB, "number": NUMBER_RGB, "muted": MUTED_RGB}

# Diseño de referencia (720 px de alto); todo se escala con la resolucion.
DESIGN_WIDTH = 330
DESIGN_HEIGHT = 188
REFERENCE_HEIGHT = 720
MIN_SCALE, MAX_SCALE = .45, 3.0

FONT_FILES = {
    "bold": ("segoeuib.ttf", "arialbd.ttf"),
    "semibold": ("seguisb.ttf", "segoeuib.ttf", "arialbd.ttf"),
    "regular": ("segoeui.ttf", "arial.ttf"),
}

_warned = set()


@dataclass(frozen=True)
class HudData:
    entries: int
    exits: int
    people: int
    tracker_label: str
    fps: float | None


@dataclass(frozen=True)
class HudGeometry:
    x0: int
    y0: int
    x1: int
    y1: int
    scale: float

    @property
    def width(self):
        return self.x1 - self.x0

    @property
    def height(self):
        return self.y1 - self.y0


@dataclass(frozen=True)
class TextItem:
    color: str
    text: str
    role: str
    size: int
    x: float
    baseline: float


def frame_scale(height):
    return min(max(height / REFERENCE_HEIGHT, MIN_SCALE), MAX_SCALE)


def hud_geometry(width, height):
    """Panel anclado arriba a la derecha, proporcional a la resolucion."""
    if width < 1 or height < 1:
        raise ValueError("Frame vacio.")
    scale = frame_scale(height)
    margin = max(2, round(18 * scale))
    panel_width = round(max(DESIGN_WIDTH * scale, .25 * width))
    # En video vertical el panel puede ocupar más ancho para seguir siendo legible.
    max_fraction = .46 if width >= height else .70
    panel_width = max(1, min(panel_width, round(max_fraction * width), width - 2 * margin))
    # El contenido nunca supera el ancho ni el alto disponibles.
    scale = min(scale, panel_width / DESIGN_WIDTH, max(1, height - 2 * margin) / DESIGN_HEIGHT)
    panel_height = max(1, round(DESIGN_HEIGHT * scale))
    x1 = width - margin
    return HudGeometry(x1 - panel_width, margin, x1, margin + panel_height, round(scale, 4))


def fps_text(fps):
    return f"{fps:.0f} FPS" if fps is not None else "-- FPS"


def people_text(people):
    return "1 persona" if people == 1 else f"{people} personas"


# ---------------------------------------------------------------- composicion

def _coverage(height, width, x0, y0, x1, y1, radius):
    """Cobertura antialias (0..1) de un rectangulo redondeado en una grilla h x w."""
    import numpy as np
    ys = np.arange(height, dtype=np.float32)[:, None] + .5
    xs = np.arange(width, dtype=np.float32)[None, :] + .5
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    half_w, half_h = max(0., (x1 - x0) / 2), max(0., (y1 - y0) / 2)
    radius = min(max(0., radius), half_w, half_h)
    qx = np.abs(xs - cx) - (half_w - radius)
    qy = np.abs(ys - cy) - (half_h - radius)
    outside = np.hypot(np.maximum(qx, 0), np.maximum(qy, 0))
    inside = np.minimum(np.maximum(qx, qy), 0)
    return np.clip(.5 - (outside + inside - radius), 0, 1)


def _over(premultiplied, alpha, mask, color, opacity=1.):
    """Operador 'over' de un color solido con cobertura mask (in situ)."""
    import numpy as np
    weight = (mask * opacity)[..., None]
    premultiplied *= 1 - weight
    premultiplied += weight * np.asarray(color, dtype=np.float32)
    alpha *= 1 - weight[..., 0]
    alpha += weight[..., 0]


def _over_shape(premultiplied, alpha, x0, y0, x1, y1, radius, color, opacity=1.):
    """'over' de un rectangulo redondeado calculado solo en su caja envolvente."""
    import numpy as np
    height, width = alpha.shape
    left, top = max(0, int(np.floor(x0))), max(0, int(np.floor(y0)))
    right, bottom = min(width, int(np.ceil(x1))), min(height, int(np.ceil(y1)))
    if right <= left or bottom <= top:
        return
    mask = _coverage(bottom - top, right - left, x0 - left, y0 - top, x1 - left, y1 - top, radius)
    _over(premultiplied[top:bottom, left:right], alpha[top:bottom, left:right], mask, color, opacity)


def _over_patch(premultiplied, alpha, mask, x, y, color):
    height, width = alpha.shape
    left, top = max(0, x), max(0, y)
    right, bottom = min(width, x + mask.shape[1]), min(height, y + mask.shape[0])
    if right > left and bottom > top:
        _over(premultiplied[top:bottom, left:right], alpha[top:bottom, left:right],
              mask[top - y:bottom - y, left - x:right - x], color)


def _to_integer(premultiplied, alpha):
    """Arrays enteros BGR para region = (region * inverse + term) >> 8."""
    import numpy as np
    inverse = np.rint((1 - alpha) * 256).astype(np.uint16)[..., None]
    term = np.rint(premultiplied[..., ::-1] * 256).astype(np.uint16)
    return inverse, term


def _composite(region, inverse, term):
    import numpy as np
    region[...] = ((region.astype(np.uint16) * inverse + term) >> 8).astype(np.uint8)


# ---------------------------------------------------------------- tipografia

def _font_dirs():
    windows = os.environ.get("WINDIR") or os.environ.get("SystemRoot") or r"C:\Windows"
    return (os.path.join(windows, "Fonts"),)


@lru_cache(maxsize=96)
def _load_font(role, size):
    try:
        from PIL import ImageFont
    except ImportError:
        return None
    for directory in _font_dirs():
        for name in FONT_FILES[role]:
            path = os.path.join(directory, name)
            if os.path.isfile(path):
                try:
                    return ImageFont.truetype(path, max(6, int(size)))
                except OSError:
                    continue
    return None


class _PillowText:
    """Texto TrueType (Segoe UI): tildes, Ñ y antialias de calidad."""

    kind = "pillow"
    separator = " \u00b7 "

    def __init__(self, _cv2=None):
        pass

    # Igualdad por valor: las caches deben acertar entre frames.
    def __eq__(self, other):
        return type(other) is _PillowText

    def __hash__(self):
        return hash(self.kind)

    @staticmethod
    def available():
        return all(_load_font(role, 12) is not None for role in FONT_FILES)

    def width(self, text, role, size):
        return _load_font(role, size).getlength(text)

    def patch(self, text, role, size):
        """Mascara uint8 ajustada al texto y su desplazamiento respecto de (x, linea base)."""
        import numpy as np
        from PIL import Image, ImageDraw
        font = _load_font(role, size)
        left, top, right, bottom = font.getbbox(text, anchor="ls")
        image = Image.new("L", (max(1, right - left), max(1, bottom - top)), 0)
        ImageDraw.Draw(image).text((-left, -top), text, fill=255, font=font, anchor="ls")
        return np.asarray(image), left, top


class _HersheyText:
    """Respaldo sin Pillow/fuentes: OpenCV Hershey, solo ASCII."""

    kind = "hershey"
    separator = " | "

    def __init__(self, cv2):
        self.cv2 = cv2

    def __eq__(self, other):
        return type(other) is _HersheyText and other.cv2 is self.cv2

    def __hash__(self):
        return hash((self.kind, id(self.cv2)))

    @staticmethod
    def params(role, size):
        scale = max(.2, size * .72 / 22)
        return scale, max(1, round(scale * (2.2 if role == "bold" else 1.2)))

    def _measure(self, text, role, size):
        scale, thickness = self.params(role, size)
        try:
            (width, height), baseline = self.cv2.getTextSize(
                text, self.cv2.FONT_HERSHEY_DUPLEX, scale, thickness)
            return int(width), int(height), int(baseline)
        except (TypeError, ValueError):
            return round(len(text) * 20 * scale), round(22 * scale), round(8 * scale)

    def width(self, text, role, size):
        return float(self._measure(text, role, size)[0])

    def patch(self, text, role, size):
        import numpy as np
        scale, thickness = self.params(role, size)
        width, height, baseline = self._measure(text, role, size)
        pad = thickness + 1
        mask = np.zeros((height + baseline + 2 * pad, width + 2 * pad), dtype=np.uint8)
        self.cv2.putText(mask, text, (pad, pad + height), self.cv2.FONT_HERSHEY_DUPLEX,
                         scale, 255, thickness, self.cv2.LINE_AA)
        return mask, -pad, -(pad + height)


def _typeface(cv2):
    return _PillowText() if _PillowText.available() else _HersheyText(cv2)


def _fit_size(text, role, size, available, typeface):
    """Reduce el tamaño hasta que el texto quepa en el ancho disponible."""
    size = max(6, int(size))
    width = typeface.width(text, role, size)
    if width > available > 0:
        size = max(6, int(size * available / width))
        while size > 6 and typeface.width(text, role, size) > available:
            size -= 1
    return size


def _fit_text(candidates, role, size, available, typeface):
    """Primera variante que cabe; si ninguna cabe, recorta la ultima con '...'."""
    for text in candidates:
        if typeface.width(text, role, size) <= available:
            return text
    text = candidates[-1]
    while len(text) > 1 and typeface.width(text + "...", role, size) > available:
        text = text[:-1]
    return text.rstrip(" .|\u00b7") + "..."


# ---------------------------------------------------------------- diseño

@dataclass(frozen=True)
class _Frame:
    """Medidas del diseño para un tamaño de panel (independientes de los datos)."""
    pad: float
    right: float
    column_width: float
    usable: float
    header_base: float
    label_base: float
    number_base: float
    separator_y: float
    secondary_base: float


def _measures(width, scale):
    u = lambda value: value * scale
    pad = u(18)
    usable = width - 2 * pad
    column = usable / 2
    header_base = pad + u(12)
    label_base = header_base + u(30)
    number_base = label_base + u(54)
    separator_y = number_base + u(34)
    return _Frame(pad, pad + column + u(8), column - u(14), usable, header_base,
                  label_base, number_base, separator_y, separator_y + u(24))


def _static_items(width, scale, typeface):
    m = _measures(width, scale)
    header_x = m.pad + 14 * scale
    header_size = round(12.5 * scale)
    sep = typeface.separator
    header = _fit_text(("LIMPIA" + sep + "EN VIVO", "EN VIVO"), "semibold", header_size,
                       width - m.pad - header_x, typeface)
    label_size = round(14 * scale)
    items = [TextItem("accent", header, "semibold", header_size, header_x, m.header_base)]
    for x, label in ((m.pad, "Entradas"), (m.right, "Salidas")):
        items.append(TextItem("label", _fit_text((label,), "regular", label_size, m.column_width, typeface),
                              "regular", label_size, x, m.label_base))
    return items


def _dynamic_items(width, scale, data, typeface):
    m = _measures(width, scale)
    number_size = round(58 * scale)
    fitted = min(_fit_size(str(value), "bold", number_size, m.column_width, typeface)
                 for value in (data.entries, data.exits))
    secondary_size = round(13 * scale)
    sep = typeface.separator
    people, tracker, fps = people_text(data.people), data.tracker_label, fps_text(data.fps)
    secondary = _fit_text((people + sep + tracker + sep + fps,
                           str(data.people) + sep + tracker + sep + fps,
                           str(data.people) + sep + fps + sep + tracker),
                          "regular", secondary_size, m.usable, typeface)
    return [TextItem("number", str(data.entries), "bold", fitted, m.pad, m.number_base),
            TextItem("number", str(data.exits), "bold", fitted, m.right, m.number_base),
            TextItem("muted", secondary, "regular", secondary_size, m.pad, m.secondary_base)]


def layout_items(width, scale, data, typeface):
    """Todos los textos del panel con su posicion (para dibujar y para verificar)."""
    return _static_items(width, scale, typeface) + _dynamic_items(width, scale, data, typeface)


@lru_cache(maxsize=16)
def _static_layer(width, height, scale, typeface):
    """Fondo redondeado, borde tenue, punto en vivo, cabecera, etiquetas, acentos y separador."""
    import numpy as np
    u = lambda value: value * scale
    m = _measures(width, scale)
    premultiplied = np.zeros((height, width, 3), dtype=np.float32)
    alpha = np.zeros((height, width), dtype=np.float32)
    radius = u(16)
    panel = _coverage(height, width, 0, 0, width, height, radius)
    _over(premultiplied, alpha, panel, PANEL_RGB, PANEL_ALPHA)
    inner = _coverage(height, width, 1, 1, width - 1, height - 1, radius - 1)
    _over(premultiplied, alpha, np.clip(panel - inner, 0, 1), (255, 255, 255), BORDER_ALPHA)
    dot = u(3.6)
    cx, cy = m.pad + dot, m.header_base - u(4.4)
    _over_shape(premultiplied, alpha, cx - dot, cy - dot, cx + dot, cy + dot, dot, TURQUOISE_RGB)
    bar_y = m.number_base + u(11)
    for x in (m.pad, m.right):
        _over_shape(premultiplied, alpha, x + u(1), bar_y, x + u(35), bar_y + u(4), u(2), TURQUOISE_RGB)
    _over_shape(premultiplied, alpha, m.pad, m.separator_y, width - m.pad,
                m.separator_y + max(1., u(1)), 0, (255, 255, 255), SEPARATOR_ALPHA)
    for item in _static_items(width, scale, typeface):
        mask, left, top = typeface.patch(item.text, item.role, item.size)
        _over_patch(premultiplied, alpha, mask.astype(np.float32) / 255,
                    round(item.x + left), round(item.baseline + top), COLORS[item.color])
    return _to_integer(premultiplied, alpha)


@lru_cache(maxsize=256)
def _text_patch(text, role, size, color, typeface):
    """Parche de texto listo para componer: (inverse, term, dx, dy)."""
    import numpy as np
    mask, left, top = typeface.patch(text, role, size)
    weight = mask.astype(np.float32) / 255
    premultiplied = weight[..., None] * np.asarray(COLORS[color], dtype=np.float32)
    inverse, term = _to_integer(premultiplied, weight)
    return inverse, term, left, top


def _clear_caches():
    for cached in (_static_layer, _text_patch, _load_font):
        cached.cache_clear()


def _warn_once(key, message, exc):
    if key not in _warned:
        _warned.add(key)
        LOGGER.warning(message, exc)


def draw_count_hud(cv2, frame, data):
    """Panel flotante superior derecho. Un fallo visual nunca detiene el conteo."""
    try:
        height, width = frame.shape[:2]
        g = hud_geometry(width, height)
        typeface = _typeface(cv2)
        roi = frame[g.y0:g.y1, g.x0:g.x1]
        _composite(roi, *_static_layer(g.width, g.height, g.scale, typeface))
        for item in _dynamic_items(g.width, g.scale, data, typeface):
            inverse, term, left, top = _text_patch(item.text, item.role, item.size, item.color, typeface)
            x, y = round(item.x + left), round(item.baseline + top)
            x0, y0 = max(0, x), max(0, y)
            x1, y1 = min(g.width, x + term.shape[1]), min(g.height, y + term.shape[0])
            if x1 > x0 and y1 > y0:
                _composite(roi[y0:y1, x0:x1], inverse[y0 - y:y1 - y, x0 - x:x1 - x],
                           term[y0 - y:y1 - y, x0 - x:x1 - x])
    except Exception as exc:  # solo presentacion: se omite el panel y se registra una vez
        _warn_once("hud", "No se pudo dibujar el panel de conteo: %s", exc)


# ---------------------------------------------------------------- personas

def _text_size(cv2, text, scale, thickness):
    try:
        (width, height), baseline = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, scale, thickness)
        return int(width), int(height), int(baseline)
    except (TypeError, ValueError):
        return round(len(text) * 19 * scale), round(22 * scale), round(8 * scale)


def _chip(cv2, frame, text, anchor, scale):
    """Etiqueta compacta sobre fondo oscuro translucido."""
    import numpy as np
    height, width = frame.shape[:2]
    font_scale = .48 * scale
    thickness = max(1, round(scale))
    text_w, text_h, baseline = _text_size(cv2, text, font_scale, thickness)
    pad_x, pad_y = max(2, round(6 * scale)), max(2, round(4 * scale))
    chip_w, chip_h = text_w + 2 * pad_x, text_h + baseline + 2 * pad_y
    x0 = max(0, min(width - chip_w, anchor[0]))
    y0 = anchor[1] - chip_h - max(1, round(3 * scale))
    if y0 < 0:
        y0 = anchor[1] + max(1, round(3 * scale))
    y0 = max(0, min(height - chip_h, y0))
    x1, y1 = min(width, x0 + chip_w), min(height, y0 + chip_h)
    if x1 > x0 and y1 > y0:
        mask = _coverage(y1 - y0, x1 - x0, 0, 0, x1 - x0, y1 - y0, 4 * scale) * .72
        premultiplied = mask[..., None] * np.asarray(CHIP_BGR[::-1], dtype=np.float32)
        _composite(frame[y0:y1, x0:x1], *_to_integer(premultiplied, mask))
    cv2.putText(frame, text, (x0 + pad_x, y0 + pad_y + text_h), cv2.FONT_HERSHEY_SIMPLEX,
                font_scale, (255, 255, 255), thickness, cv2.LINE_AA)


def draw_people(cv2, frame, result, history=None, *, show_track_id=True):
    """Caja, estela, punto de referencia y una etiqueta corta por persona."""
    try:
        height, width = frame.shape[:2]
        scale = frame_scale(height)
        box_thickness = max(1, round(2 * scale))
        trail_thickness = max(1, round(1.5 * scale))

        def clip(point):
            return (max(0, min(width - 1, round(point[0]))),
                    max(0, min(height - 1, round(point[1]))))

        chips = []
        for item in (*result.tracks, *result.untracked_detections):
            track_id = getattr(item, "track_id", None)
            color = TURQUOISE_BGR if track_id is not None else UNTRACKED_BGR
            first, last = clip((item.x1, item.y1)), clip((item.x2, item.y2))
            cv2.rectangle(frame, first, last, color, box_thickness, cv2.LINE_AA)
            if history is not None and track_id is not None:
                points = list(history.points.get(track_id, ()))
                for a, b in zip(points, points[1:]):
                    cv2.line(frame, clip(a), clip(b), color, trail_thickness, cv2.LINE_AA)
            try:
                cv2.circle(frame, clip(bottom_center(item)), max(2, round(4 * scale)),
                           (255, 255, 255), -1, cv2.LINE_AA)
            except ValueError:
                pass  # caja invalida: el contador ya la trata; solo no se dibuja el punto
            text = "Sin ID" if track_id is None else (f"ID {track_id}" if show_track_id else None)
            if text is not None:
                chips.append((text, first))
        # Etiquetas al final: ninguna caja posterior las tapa.
        for text, anchor in chips:
            _chip(cv2, frame, text, anchor, scale)
    except Exception as exc:  # solo presentacion
        _warn_once("people", "No se pudieron dibujar las marcas de personas: %s", exc)
