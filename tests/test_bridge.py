"""comfy_a1111.py 的单元测试：只测纯逻辑，不需要开 ComfyUI。

    python -m unittest discover -s tests -v

每个用例要么钉住一个真踩过的坑，要么钉住接口契约的一部分。
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import comfy_a1111 as bridge  # noqa: E402


class SamplerTests(unittest.TestCase):
    """A1111 / NovelAI 采样器名 -> ComfyUI 采样器。

    回归用：第一版把 `DPM++` 的 `+` 当符号删掉，`DPM++ 2M` 变成 `dpm2m`，
    再退回 euler——画出来风格会飘，而且日志里只有一行小字。
    """

    def test_a1111_dpmpp_2m_karras(self):
        name, sched, note = bridge.resolve_sampler("DPM++ 2M Karras")
        self.assertEqual((name, sched), ("dpmpp_2m", "karras"))
        self.assertIsNone(note)

    def test_a1111_dpmpp_2m_plain(self):
        self.assertEqual(bridge.resolve_sampler("DPM++ 2M")[:2], ("dpmpp_2m", "normal"))

    def test_a1111_dpmpp_2m_sde(self):
        self.assertEqual(bridge.resolve_sampler("DPM++ 2M SDE")[:2], ("dpmpp_2m_sde", "normal"))

    def test_a1111_euler_a(self):
        self.assertEqual(bridge.resolve_sampler("Euler a")[:2], ("euler_ancestral", "normal"))

    def test_a1111_euler(self):
        self.assertEqual(bridge.resolve_sampler("Euler")[:2], ("euler", "normal"))

    def test_novelai_k_prefix(self):
        self.assertEqual(bridge.resolve_sampler("k_euler_ancestral")[:2],
                         ("euler_ancestral", "normal"))

    def test_novelai_k_dpmpp_2m(self):
        self.assertEqual(bridge.resolve_sampler("k_dpmpp_2m")[:2], ("dpmpp_2m", "normal"))

    def test_explicit_scheduler_wins(self):
        self.assertEqual(bridge.resolve_sampler("Euler", "exponential")[:2],
                         ("euler", "exponential"))

    def test_unknown_falls_back_with_note(self):
        name, sched, note = bridge.resolve_sampler("Some Fancy Sampler")
        self.assertEqual((name, sched), ("euler", "normal"))
        self.assertIn("没认出来", note or "")

    def test_empty_name(self):
        self.assertEqual(bridge.resolve_sampler("")[:2], ("euler", "normal"))


class LoraTests(unittest.TestCase):

    def test_split_and_clean(self):
        prompt, marks = bridge.split_loras("1girl, <lora:style.safetensors:0.8>, smile")
        self.assertEqual(marks, [("style.safetensors", 0.8)])
        self.assertNotIn("<lora:", prompt)
        self.assertIn("1girl", prompt)

    def test_multiple_loras(self):
        _, marks = bridge.split_loras(
            "a <lora:one:1> b <lora:two:0.35>"
        )
        self.assertEqual(marks, [("one", 1.0), ("two", 0.35)])

    def test_no_lora(self):
        prompt, marks = bridge.split_loras("1girl, smile")
        self.assertEqual(marks, [])
        self.assertEqual(prompt, "1girl, smile")


class WorkflowTests(unittest.TestCase):

    def setUp(self):
        self._ckpt = bridge.checkpoints
        self._loras = bridge.loras
        bridge.checkpoints = lambda: ["test-xl.safetensors", "other.safetensors"]
        bridge.loras = lambda: []

    def tearDown(self):
        bridge.checkpoints = self._ckpt
        bridge.loras = self._loras

    def test_size_aligns_to_8(self):
        _, meta = bridge.build_workflow({"prompt": "a", "width": 1010, "height": 1000})
        self.assertEqual(meta["width"], 1008)
        self.assertEqual(meta["height"], 1000)

    def test_size_never_below_64(self):
        _, meta = bridge.build_workflow({"prompt": "a", "width": 8, "height": 1})
        self.assertEqual((meta["width"], meta["height"]), (64, 64))

    def test_steps_and_cfg_clamped(self):
        _, meta = bridge.build_workflow({"prompt": "a", "steps": 999, "cfg_scale": 99})
        self.assertEqual(meta["steps"], 100)
        self.assertEqual(meta["cfg"], 30.0)

    def test_checkpoint_selected(self):
        nodes, meta = bridge.build_workflow({
            "prompt": "a", "override_settings": {"sd_model_checkpoint": "other.safetensors"},
        })
        self.assertEqual(meta["checkpoint"], "other.safetensors")
        self.assertEqual(nodes["1"]["inputs"]["ckpt_name"], "other.safetensors")

    def test_checkpoint_stem_match(self):
        _, meta = bridge.build_workflow({
            "prompt": "a", "override_settings": {"sd_model_checkpoint": "test-xl"},
        })
        self.assertEqual(meta["checkpoint"], "test-xl.safetensors")

    def test_unknown_checkpoint_falls_back(self):
        _, meta = bridge.build_workflow({
            "prompt": "a", "override_settings": {"sd_model_checkpoint": "nope.safetensors"},
        })
        self.assertEqual(meta["checkpoint"], "test-xl.safetensors")
        self.assertTrue(any("没有模型" in n for n in meta["notes"]))

    def test_workflow_shape(self):
        nodes, _ = bridge.build_workflow({"prompt": "1girl", "negative_prompt": "bad"})
        self.assertEqual(nodes["1"]["class_type"], "CheckpointLoaderSimple")
        self.assertEqual(nodes["2"]["inputs"]["text"], "1girl")
        self.assertEqual(nodes["3"]["inputs"]["text"], "bad")
        self.assertEqual(nodes["5"]["inputs"]["positive"], ["2", 0])
        self.assertEqual(nodes["7"]["class_type"], "SaveImage")

    def test_seed_passthrough(self):
        _, meta = bridge.build_workflow({"prompt": "a", "seed": 12345})
        self.assertEqual(meta["seed"], 12345)

    def test_seed_random_when_minus_one(self):
        _, meta = bridge.build_workflow({"prompt": "a", "seed": -1})
        self.assertGreaterEqual(meta["seed"], 0)

    def test_lora_node_inserted(self):
        bridge.loras = lambda: ["style.safetensors"]
        nodes, meta = bridge.build_workflow({"prompt": "1girl <lora:style.safetensors:0.8>"})
        self.assertEqual(nodes["10"]["class_type"], "LoraLoader")
        self.assertEqual(nodes["10"]["inputs"]["lora_name"], "style.safetensors")
        self.assertEqual(nodes["10"]["inputs"]["strength_model"], 0.8)
        self.assertEqual(nodes["2"]["inputs"]["clip"], ["10", 1])
        self.assertEqual(nodes["5"]["inputs"]["model"], ["10", 0])
        self.assertEqual(meta["loras"], ["style.safetensors"])

    def test_missing_lora_is_reported(self):
        _, meta = bridge.build_workflow({"prompt": "1girl <lora:ghost:1>"})
        self.assertEqual(meta["loras"], [])
        self.assertTrue(any("没找到 LoRA" in n for n in meta["notes"]))


class ErrorTests(unittest.TestCase):
    """连不上 ComfyUI 时要说人话，别把 URLError 甩给前端。"""

    def setUp(self):
        self._req = bridge._request
        self._alive = bridge.comfy_alive

    def tearDown(self):
        bridge._request = self._req
        bridge.comfy_alive = self._alive

    def test_checkpoints_raises_comfy_down(self):
        def boom(*a, **k):
            raise bridge.ComfyDown("连不上 ComfyUI（http://127.0.0.1:8188）：拒绝连接")
        bridge._request = boom
        with self.assertRaises(bridge.ComfyDown) as ctx:
            bridge._input_choices("CheckpointLoaderSimple", "ckpt_name")
        self.assertIn("连不上", str(ctx.exception))

    def test_comfy_alive_swallows_comfy_down(self):
        def boom(*a, **k):
            raise bridge.ComfyDown("连不上 ComfyUI：拒绝连接")
        bridge._request = boom
        ok, detail = bridge.comfy_alive()
        self.assertFalse(ok)
        self.assertIn("连不上", detail)


if __name__ == "__main__":
    unittest.main(verbosity=2)
