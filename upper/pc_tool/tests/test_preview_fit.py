"""预览铺满计算：fill 无黑边、fit 等比内嵌、预算裁剪、坐标映射正确。"""
import unittest
import time
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np

from app.ui.base import PreviewRenderer, plan_compose


def blank_ratio(plan, panel_w, panel_h):
    """输出图像没覆盖住面板的比例（黑边占比）。"""
    if panel_w <= 0 or panel_h <= 0:
        return 0.0
    covered = min(plan.target[0], panel_w) * min(plan.target[1], panel_h)
    return 1.0 - covered / float(panel_w * panel_h)


class PlanComposeTest(unittest.TestCase):
    def test_fill_covers_panel_without_bars(self):
        # 采集页实测面板 580x410，相机 640x480
        plan = plan_compose(640, 480, 580, 410, "fill", 260000, (640, 480))
        self.assertEqual(plan.target, (580, 410))
        self.assertLess(blank_ratio(plan, 580, 410), 0.02, "fill 模式黑边必须 < 2%")
        # 4:3 的源裁到 580:410 的比例
        _, _, w, h = plan.source
        self.assertAlmostEqual(w / float(h), 580 / 410.0, delta=0.02)

    def test_fill_crops_landscape_source(self):
        plan = plan_compose(1920, 1080, 400, 400, "fill", 200000, (640, 480))
        x, y, w, h = plan.source
        self.assertLess(w, 1920)
        self.assertEqual(h, 1080)
        self.assertGreater(x, 0)

    def test_fit_keeps_whole_frame(self):
        plan = plan_compose(640, 480, 580, 410, "fit", 260000, (640, 480))
        self.assertEqual(plan.source, (0, 0, 640, 480))
        self.assertLessEqual(plan.target[0], 580)
        self.assertLessEqual(plan.target[1], 410)
        self.assertAlmostEqual(plan.target[0] / float(plan.target[1]), 4 / 3.0, delta=0.02)

    def test_stretch_uses_panel_as_is(self):
        # max_size 要够大，否则会先被上限裁掉（这里刻意用 640x640）
        plan = plan_compose(640, 480, 500, 500, "stretch", 260000, (640, 640))
        self.assertEqual(plan.target, (500, 500))
        self.assertEqual(plan.source, (0, 0, 640, 480))

    def test_max_size_caps_stretch_too(self):
        plan = plan_compose(640, 480, 500, 500, "stretch", 260000, (640, 480))
        self.assertEqual(plan.target, (480, 480))

    def test_budget_shrinks_render(self):
        plan = plan_compose(640, 480, 1200, 900, "fill", 172800, (1920, 1080))
        self.assertLessEqual(plan.target[0] * plan.target[1], 172800 * 1.02)

    def test_max_size_caps_render(self):
        plan = plan_compose(640, 480, 1920, 1080, "fill", 10 ** 7, (640, 480))
        self.assertLessEqual(plan.target[0], 640)
        self.assertLessEqual(plan.target[1], 480)

    def test_map_box_center_maps_to_center(self):
        plan = plan_compose(640, 480, 320, 240, "fill", 10 ** 7, (640, 480))
        x, y, w, h = plan.map_box((270, 190, 100, 100))
        self.assertAlmostEqual((x + w / 2) / 320.0, 0.5, delta=0.02)
        self.assertAlmostEqual((y + h / 2) / 240.0, 0.5, delta=0.02)

    def test_invalid_panel_falls_back_to_max_size(self):
        plan = plan_compose(640, 480, 0, 0, "fill", 260000, (640, 480))
        self.assertGreater(plan.target[0], 0)
        self.assertGreater(plan.target[1], 0)

    def test_preview_composition_uses_latest_only_background_slot(self):
        cfg=SimpleNamespace(preview_fit='fill',preview_budget_pixels=200000,
            preview_max_width=640,preview_max_height=480,show_boxes=False,show_names=False,
            only_largest_face=False)
        renderer=PreviewRenderer(Mock(),cfg);renderer._blit=Mock(return_value=True)
        first=np.zeros((480,640,3),np.uint8);second=np.ones((480,640,3),np.uint8)
        self.assertFalse(renderer.render(first))
        renderer.render(second)
        deadline=time.monotonic()+1
        while renderer._last_frame is not second and time.monotonic()<deadline:
            renderer.render(second);time.sleep(.01)
        self.assertGreaterEqual(renderer._blit.call_count,1)
        self.assertIs(renderer._last_frame,second)


if __name__ == "__main__":
    unittest.main()
