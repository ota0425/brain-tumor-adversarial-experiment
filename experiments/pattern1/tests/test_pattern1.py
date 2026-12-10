"""Small CPU tests of scientific invariants, not a substitute for MRI/GPU runs."""
import csv
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

os.environ.setdefault("CUDA_VISIBLE_DEVICES", "-1")
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "2")
os.environ.setdefault("MPLCONFIGDIR", "/tmp/pattern1-test-matplotlib")

import numpy as np
import tensorflow as tf

from experiments.pattern1.core import (CLASSES, Config, classification_metrics,
                                       make_attack, predictor, sha256, squeeze, write_json)
from experiments.pattern1.run import Run, balanced_subset, extract_dataset

tf.config.threading.set_inter_op_parallelism_threads(2)
tf.config.threading.set_intra_op_parallelism_threads(2)


def toy_model(size=8):
    x = tf.keras.Input((size, size, 3))
    z = tf.keras.layers.Rescaling(1 / 255.)(x)
    z = tf.keras.layers.GlobalAveragePooling2D()(z)
    y = tf.keras.layers.Dense(4, activation="softmax")(z)
    return tf.keras.Model(x, y)


class AttackTests(unittest.TestCase):
    def setUp(self):
        tf.keras.utils.set_random_seed(42)
        self.config = Config()
        self.model = toy_model()
        self.x = tf.random.stateless_uniform([4, 8, 8, 3], [17, 4], 0., 255.)
        self.y = tf.constant([0, 1, 2, 3])

    def test_bpda_keeps_exact_forward_and_nonzero_gradient(self):
        exact = squeeze(self.x, self.config)
        for mode in ("smooth", "identity"):
            with tf.GradientTape() as tape:
                tape.watch(self.x)
                result = squeeze(self.x, self.config, mode)
                loss = tf.reduce_sum(result)
            gradient = tape.gradient(loss, self.x)
            np.testing.assert_array_equal(result.numpy(), exact.numpy())
            self.assertGreater(float(tf.reduce_max(tf.abs(gradient))), 0.)
        self.assertGreaterEqual(float(tf.reduce_min(exact)), 0.)
        self.assertLessEqual(float(tf.reduce_max(exact)), 255.)

    def test_attack_budget_determinism_and_worst_candidate(self):
        for fs in (False, True):
            for kind in ("fgsm", "pgd"):
                attack = make_attack(self.model, self.config, 4., kind, steps=2,
                                     restarts=2, use_squeezing=fs)
                a = attack(self.x, self.y, tf.constant([5, 9]))
                b = attack(self.x, self.y, tf.constant([5, 9]))
                np.testing.assert_array_equal(a.numpy(), b.numpy())
                self.assertLessEqual(float(tf.reduce_max(tf.abs(a - self.x))), 4.0001)
                self.assertGreaterEqual(float(tf.reduce_min(a)), 0.)
                self.assertLessEqual(float(tf.reduce_max(a)), 255.)
                predict = predictor(self.model, self.config, fs)
                old_wrong = tf.argmax(predict(self.x), 1) != tf.cast(self.y, tf.int64)
                new_wrong = tf.argmax(predict(a), 1) != tf.cast(self.y, tf.int64)
                self.assertTrue(bool(tf.reduce_all(tf.logical_or(~old_wrong, new_wrong))))

    def test_zero_budget_returns_identical_image(self):
        attack = make_attack(self.model, self.config, 0., "pgd", steps=2)
        result = attack(self.x, self.y, tf.constant([1, 2]))
        np.testing.assert_array_equal(result.numpy(), self.x.numpy())

    def test_more_pgd_steps_cannot_lose_found_failure(self):
        short = make_attack(self.model, self.config, 4., "pgd", steps=1)
        long = make_attack(self.model, self.config, 4., "pgd", steps=4)
        a = tf.argmax(self.model(short(self.x, self.y, tf.constant([3, 4]))), 1)
        b = tf.argmax(self.model(long(self.x, self.y, tf.constant([3, 4]))), 1)
        self.assertTrue(np.all((a.numpy() == self.y.numpy()) | (b.numpy() != self.y.numpy())))


class DataAndConfigTests(unittest.TestCase):
    def test_metrics_include_all_attacked_images(self):
        result = classification_metrics([0, 1, 2, 3], [0, 0, 2, 1])
        self.assertEqual(result["n"], 4)
        self.assertEqual(result["accuracy"], .5)
        self.assertEqual(np.sum(result["confusion_matrix"]), 4)
        self.assertEqual(result["per_class_recall"]["glioma"], 1.)

    def test_balanced_subset_stays_inside_original_split(self):
        rows = [{"path": f"{label}/{i}", "label": label} for label in range(4) for i in range(9)]
        a = balanced_subset(rows, 8, 42)
        self.assertEqual(a, balanced_subset(rows, 8, 42))
        self.assertEqual([sum(r["label"] == label for r in a) for label in range(4)], [2] * 4)
        self.assertTrue(all(r in rows for r in a))

    def test_invalid_config_is_rejected(self):
        cases = [{"mode": "full"}, {"eval_epsilons": [-1.]}, {"eval_epsilons": [float("nan")]},
                 {"eval_pgd_steps": [0]}, {"adversarial_fraction": 1.},
                 {"bits": 0}, {"blur_kernel": 2}, {"max_train": 2}]
        for overrides in cases:
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                Config(**overrides).validate()
        Config.full().validate()

    def test_zip_path_traversal_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bad.zip"
            with zipfile.ZipFile(p, "w") as z:
                z.writestr("../escaped.txt", "bad")
            with self.assertRaises(ValueError):
                extract_dataset(p, Path(tmp) / "cache", sha256(p))
            self.assertFalse((Path(tmp) / "escaped.txt").exists())

    def test_notebook_code_is_valid_and_outputs_are_empty(self):
        repo = Path(__file__).resolve().parents[3]
        notebook = json.loads((repo / "pattern1_ablation_colab.ipynb").read_text())
        self.assertEqual(notebook["nbformat"], 4)
        for index, cell in enumerate(notebook["cells"]):
            if cell["cell_type"] == "code":
                self.assertEqual(cell["outputs"], [])
                source = "".join(cell["source"])
                if not source.startswith("%pip"):
                    compile(source, f"cell_{index}", "exec")


class PipelineTests(unittest.TestCase):
    def test_training_evaluation_resume_and_tamper_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image_root = root / "images"
            parts = {"train": [], "val": [], "test": []}
            for split in parts:
                for label, name in enumerate(CLASSES):
                    rel = f"{'Testing' if split == 'test' else 'Training'}/{name}/{split}.png"
                    path = image_root / rel
                    path.parent.mkdir(parents=True, exist_ok=True)
                    pixel = tf.fill([8, 8, 3], tf.cast(40 + label * 40, tf.uint8))
                    path.write_bytes(tf.io.encode_png(pixel).numpy())
                    parts[split].append({"path": rel, "label": label})
            archive = root / "archive.zip"
            with zipfile.ZipFile(archive, "w") as z:
                for path in image_root.rglob("*.png"):
                    z.write(path, path.relative_to(image_root))
            initial = root / "initial.keras"
            toy_model(224).save(initial)
            initial_hash = sha256(initial)
            config = Config(epochs=2, batch_size=4, max_train=4, max_val=4, max_test=4,
                            train_pgd_steps=1, eval_pgd_steps=(1,),
                            exclude_known_test_duplicates=False,
                            expected_dataset_sha256=sha256(archive),
                            expected_classifier_sha256=initial_hash)
            path = root / "job.json"
            job = {"experiment": config.dictionary(), "run_dir": str(root / "run"),
                   "dataset_zip": str(archive), "initial_model": str(initial),
                   "dataset_cache": str(root / "cache")}
            write_json(path, job)
            run = Run(path)
            with patch("experiments.pattern1.run.canonical_splits", return_value=parts):
                run.prepare()

            def load_toy(instance, for_training=False):
                m = tf.keras.models.load_model(instance.initial, compile=False)
                if for_training:
                    m.compile(optimizer=tf.keras.optimizers.Adam(instance.config.learning_rate),
                              loss="sparse_categorical_crossentropy")
                return m

            with patch.object(Run, "load_initial", load_toy):
                original_validate = Run.validate_model
                calls = []

                def interrupt_second_epoch(instance, model):
                    calls.append(1)
                    if len(calls) == 2:
                        raise RuntimeError("simulated disconnect")
                    return original_validate(instance, model)

                with patch.object(Run, "validate_model", interrupt_second_epoch):
                    with self.assertRaisesRegex(RuntimeError, "simulated disconnect"):
                        run.train("clean")
                self.assertTrue((run.root / "training/clean/epoch_001/state.json").exists())
                self.assertFalse((run.root / "training/clean/epoch_002/state.json").exists())
                run.train("clean")
                run.train("adversarial")
                for branch in ("clean", "adversarial"):
                    summary = json.loads((run.root / "training" / branch / "summary.json").read_text())
                    self.assertEqual(summary["history"][0]["train_images"], 4)
                    self.assertEqual(summary["history"][0]["optimizer_steps"], 1)
                    self.assertEqual(summary["history"][1]["optimizer_steps"], 2)
                run.evaluate()
                run.summarize()
            self.assertEqual(sha256(initial), initial_hash)
            with (run.root / "summary.csv").open() as f:
                result = list(csv.DictReader(f))
            self.assertEqual(len(result), 25)
            self.assertTrue(all(int(r["n"]) == 4 for r in result))
            timestamps = {p: p.stat().st_mtime_ns for p in (run.root / "evaluation").glob("*/metrics.json")}
            # Completed stages must be reused, not silently retrained or rescored.
            with patch.object(Run, "load_initial", side_effect=AssertionError("Unexpected training")):
                run.train("clean")
                run.train("adversarial")
                run.evaluate()
            self.assertTrue(all(p.stat().st_mtime_ns == t for p, t in timestamps.items()))
            job["experiment"]["train_epsilon"] = 8.
            write_json(path, job)
            with self.assertRaisesRegex(ValueError, "Code/config changed"):
                Run(path).guard()
            split_path = run.root / "splits.json"
            split_path.write_text('{}')
            with self.assertRaisesRegex(ValueError, "Saved data split changed"):
                run.guard()


if __name__ == "__main__":
    unittest.main()
