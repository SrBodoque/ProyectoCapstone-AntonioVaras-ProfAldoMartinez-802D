"""Panel de conteo y marcas por persona: solo presentación, sin lógica de conteo."""

import itertools
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from src import count_hud
from src.count_hud import HudData, draw_count_hud, draw_people, fps_text, hud_geometry, people_text
from src.detector import Detection
from src.tracker import FrameTracks, Track
from zone_test_support import make_ui

try:
    import cv2 as real_cv2
except ImportError:  # pragma: no cover - entorno sin OpenCV
    real_cv2 = None

FONTS = count_hud._PillowText.available()
NORMAL = HudData(12, 9, 3, "ByteTrack", 27.6)
CASES = (
    NORMAL,
    HudData(0, 0, 1, "ByteTrack", None),
    HudData(12345, 9876, 128, "ByteTrack Recovery (experimental)", 143.2),
    HudData(99999, 99999, 0, "BoT-SORT sin ReID", 5.0),
)
RESOLUTIONS = ((640, 360), (1280, 720), (1920, 1080), (405, 720), (960, 720), (320, 240))


def boxes_overlap(a, b):
    return a[1] < b[3] and b[1] < a[3] and a[2] < b[4] and b[2] < a[4]


class HudTestCase(unittest.TestCase):
    def setUp(self):
        count_hud._warned.clear()
        count_hud._clear_caches()


class GeometryTests(HudTestCase):
    def test_anchored_top_right_and_proportional_to_resolution(self):
        previous = None
        for width, height in ((640, 360), (1280, 720), (1920, 1080), (3840, 2160)):
            with self.subTest(size=(width, height)):
                g = hud_geometry(width, height)
                margin = width - g.x1
                self.assertEqual(g.y0, margin)
                self.assertGreater(margin, 0)
                self.assertTrue(0 <= g.x0 < g.x1 <= width and 0 <= g.y0 < g.y1 <= height)
                self.assertAlmostEqual(g.width / width, .258, delta=.01)
                self.assertAlmostEqual(g.height / height, .26, delta=.01)
                if previous is not None:
                    self.assertGreater(g.width, previous.width)
                    self.assertGreater(g.scale, previous.scale)
                previous = g

    def test_panel_stays_in_right_half_for_landscape(self):
        for width, height in ((1280, 720), (960, 720), (1920, 1080)):
            g = hud_geometry(width, height)
            self.assertGreaterEqual(g.x0, width / 2)

    def test_portrait_and_tiny_frames_fit(self):
        for width, height in ((405, 720), (720, 1280), (160, 120), (64, 48), (20, 20)):
            with self.subTest(size=(width, height)):
                g = hud_geometry(width, height)
                self.assertTrue(0 <= g.x0 < g.x1 <= width and 0 <= g.y0 < g.y1 <= height)
                self.assertGreater(g.scale, 0)

    def test_empty_frame_is_rejected(self):
        with self.assertRaises(ValueError):
            hud_geometry(0, 720)


class TextTests(unittest.TestCase):
    def test_secondary_texts(self):
        self.assertEqual(people_text(0), "0 personas")
        self.assertEqual(people_text(1), "1 persona")
        self.assertEqual(people_text(4), "4 personas")
        self.assertEqual(fps_text(None), "-- FPS")
        self.assertEqual(fps_text(27.6), "28 FPS")


class LayoutTests(HudTestCase):
    """Ningún texto se sale del panel, se corta ni se superpone con otro."""

    def assert_layout(self, typeface, measure):
        for (width, height), data in itertools.product(RESOLUTIONS, CASES):
            g = hud_geometry(width, height)
            with self.subTest(size=(width, height), data=data):
                items = count_hud.layout_items(g.width, g.scale, data, typeface)
                boxes = [(i.text, *measure(i)) for i in items]
                texts = [box[0] for box in boxes]
                self.assertEqual(len(texts), 6)  # cabecera, 2 etiquetas, 2 cifras, secundaria
                self.assertIn(str(data.entries), texts)
                self.assertIn(str(data.exits), texts)
                inset = max(1, g.scale * 6)
                for text, x0, y0, x1, y1 in boxes:
                    self.assertGreaterEqual(x0, inset, text)
                    self.assertGreaterEqual(y0, inset, text)
                    self.assertLessEqual(x1, g.width - inset, text)
                    self.assertLessEqual(y1, g.height - inset, text)
                for a, b in itertools.combinations(boxes, 2):
                    self.assertFalse(boxes_overlap(a, b), f"{a[0]!r} se superpone con {b[0]!r}")

    @unittest.skipUnless(FONTS, "Fuentes TrueType de Windows no disponibles")
    def test_truetype_layout_fits_without_overlap(self):
        def measure(item):
            left, top, right, bottom = count_hud._load_font(item.role, item.size).getbbox(item.text, anchor="ls")
            return item.x + left, item.baseline + top, item.x + right, item.baseline + bottom
        self.assert_layout(count_hud._PillowText(), measure)

    @unittest.skipIf(real_cv2 is None, "OpenCV no disponible")
    def test_hershey_fallback_layout_fits_without_overlap(self):
        def measure(item):
            scale, thickness = count_hud._HersheyText.params(item.role, item.size)
            (w, h), base = real_cv2.getTextSize(item.text, real_cv2.FONT_HERSHEY_DUPLEX, scale, thickness)
            return item.x, item.baseline - h, item.x + w, item.baseline + base
        self.assert_layout(count_hud._HersheyText(real_cv2), measure)

    @unittest.skipUnless(FONTS, "Fuentes TrueType de Windows no disponibles")
    def test_long_tracker_name_is_shortened_not_cut(self):
        g = hud_geometry(640, 360)
        data = HudData(1, 2, 3, "Tracker con un nombre extraordinariamente largo para el panel", 30.)
        items = count_hud.layout_items(g.width, g.scale, data, count_hud._PillowText())
        self.assertTrue(items[-1].text.endswith("..."))
        self.assertTrue(items[-1].text.startswith("3"))


class PanelTests(HudTestCase):
    def frame(self, width=1280, height=720):
        rng = np.random.default_rng(7)
        return rng.integers(90, 255, size=(height, width, 3), dtype=np.uint8)

    def assert_only_panel_changed(self, before, after):
        g = hud_geometry(before.shape[1], before.shape[0])
        outside = np.ones(before.shape[:2], dtype=bool)
        outside[g.y0:g.y1, g.x0:g.x1] = False
        self.assertTrue(np.array_equal(before[outside], after[outside]))
        inner = (slice(g.y0 + g.height // 3, g.y1 - g.height // 3),
                 slice(g.x0 + g.width // 3, g.x1 - g.width // 3))
        self.assertLess(after[inner].mean(), before[inner].mean() * .6)
        corner = after[g.y0, g.x0].astype(int) - before[g.y0, g.x0].astype(int)
        self.assertTrue(np.all(np.abs(corner) <= 2), "esquina redondeada transparente")

    @unittest.skipUnless(FONTS, "Fuentes TrueType de Windows no disponibles")
    def test_truetype_panel_only_changes_its_region(self):
        for size in ((1280, 720), (1920, 1080), (405, 720)):
            frame = self.frame(*size)
            before = frame.copy()
            draw_count_hud(make_ui()[0], frame, NORMAL)
            self.assert_only_panel_changed(before, frame)

    def test_fallback_without_fonts_uses_hershey_and_same_region(self):
        ui = make_ui()[0]
        frame = self.frame()
        before = frame.copy()
        with patch.object(count_hud, "_load_font", return_value=None):
            draw_count_hud(ui, frame, NORMAL)
        texts = [c.args[1] for c in ui.putText.call_args_list]
        for expected in ("Entradas", "Salidas", "12", "9", "3 personas | ByteTrack | 28 FPS"):
            self.assertIn(expected, texts)
        self.assert_only_panel_changed(before, frame)

    @unittest.skipUnless(FONTS, "Fuentes TrueType de Windows no disponibles")
    def test_static_layer_and_text_patches_are_cached(self):
        frame = self.frame()
        for _ in range(5):
            draw_count_hud(None, frame, NORMAL)
        static = count_hud._static_layer.cache_info()
        self.assertEqual((static.misses, static.hits), (1, 4))
        patches = count_hud._text_patch.cache_info()
        self.assertEqual((patches.misses, patches.hits), (3, 12))  # 2 cifras + secundaria
        # Cambiar un dato solo genera el parche nuevo; el fondo no se recalcula.
        draw_count_hud(None, frame, HudData(13, 9, 3, "ByteTrack", 27.6))
        self.assertEqual(count_hud._static_layer.cache_info().misses, 1)
        self.assertEqual(count_hud._text_patch.cache_info().misses, 4)

    @unittest.skipUnless(FONTS, "Fuentes TrueType de Windows no disponibles")
    def test_cached_and_fresh_rendering_are_identical(self):
        cold, warm = self.frame(), self.frame()
        draw_count_hud(None, cold, NORMAL)   # genera caches
        draw_count_hud(None, warm, NORMAL)   # usa caches
        self.assertGreater(count_hud._text_patch.cache_info().hits, 0)
        self.assertTrue(np.array_equal(cold, warm))
        self.assertFalse(np.array_equal(cold, self.frame()))

    def test_drawing_errors_are_logged_once_and_never_raised(self):
        frame = self.frame()
        before = frame.copy()
        with patch.object(count_hud, "_static_layer", side_effect=RuntimeError("fallo")), \
                self.assertLogs(count_hud.LOGGER, level="WARNING") as captured:
            draw_count_hud(None, frame, NORMAL)
            draw_count_hud(None, frame, NORMAL)
        self.assertEqual(len(captured.output), 1)
        self.assertTrue(np.array_equal(frame, before))

    def test_invalid_frame_is_ignored(self):
        with self.assertLogs(count_hud.LOGGER, level="WARNING"):
            draw_count_hud(None, SimpleNamespace(shape=(0, 0, 3)), NORMAL)


class PeopleTests(HudTestCase):
    def result(self):
        return FrameTracks((Track(100., 50., 180., 300., .87, 0, 7),),
                           (Detection(300., 60., 360., 280., .80, 0),), 1., 2.)

    def test_short_labels_only(self):
        ui = make_ui()[0]
        frame = np.full((480, 640, 3), 70, dtype=np.uint8)
        draw_people(ui, frame, self.result())
        self.assertEqual([c.args[1] for c in ui.putText.call_args_list], ["ID 7", "Sin ID"])
        colors = [c.args[3] for c in ui.rectangle.call_args_list]
        self.assertEqual(colors, [count_hud.TURQUOISE_BGR, count_hud.UNTRACKED_BGR])
        self.assertEqual(ui.circle.call_count, 2)

    def test_track_ids_can_be_hidden(self):
        ui = make_ui()[0]
        draw_people(ui, np.zeros((480, 640, 3), dtype=np.uint8), self.result(), show_track_id=False)
        self.assertEqual([c.args[1] for c in ui.putText.call_args_list], ["Sin ID"])

    def test_labels_are_drawn_after_every_box(self):
        ui = make_ui()[0]
        draw_people(ui, np.zeros((480, 640, 3), dtype=np.uint8), self.result())
        names = [call[0] for call in ui.method_calls if call[0] in ("rectangle", "putText")]
        self.assertEqual(names, ["rectangle", "rectangle", "putText", "putText"])

    def test_trail_uses_history_points(self):
        ui = make_ui()[0]
        history = SimpleNamespace(points={7: [(110, 100), (120, 150), (130, 200)]})
        draw_people(ui, np.zeros((480, 640, 3), dtype=np.uint8), self.result(), history)
        self.assertEqual(ui.line.call_count, 2)

    def test_chip_stays_inside_frame(self):
        ui = make_ui()[0]
        frame = np.zeros((120, 160, 3), dtype=np.uint8)
        result = FrameTracks((Track(150., 0., 159., 119., .9, 0, 12345),), (), 1., 2.)
        draw_people(ui, frame, result)
        x, y = ui.putText.call_args.args[2]
        self.assertTrue(0 <= x < 160 and 0 < y <= 120)

    def test_drawing_errors_are_logged_once_and_never_raised(self):
        broken = SimpleNamespace(tracks=(object(),), untracked_detections=())
        with self.assertLogs(count_hud.LOGGER, level="WARNING") as captured:
            draw_people(make_ui()[0], np.zeros((10, 10, 3), dtype=np.uint8), broken)
            draw_people(make_ui()[0], np.zeros((10, 10, 3), dtype=np.uint8), broken)
        self.assertEqual(len(captured.output), 1)


if __name__ == "__main__":
    unittest.main()
