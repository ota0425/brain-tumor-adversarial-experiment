"""Stages: prepare -> train -> evaluate -> summarize. Run via the Colab notebook."""
import argparse
import csv
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import zipfile

import numpy as np
import tensorflow as tf

try:
    from .core import (CLASSES, Config, classification_metrics, json_hash,
                       make_attack, predictor, sha256, write_json)
except ImportError:
    from core import (CLASSES, Config, classification_metrics, json_hash,
                      make_attack, predictor, sha256, write_json)

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def source_identity():
    names = ("core.py", "run.py", "known_test_duplicates.csv")
    return {name: sha256(HERE / name) for name in names}


def balanced_subset(records, maximum, seed):
    if maximum == 0 or len(records) <= maximum:
        return records
    rng = np.random.default_rng(seed)
    groups = []
    for label in range(len(CLASSES)):
        group = [r for r in records if r["label"] == label]
        order = rng.permutation(len(group))
        groups.append([group[i] for i in order])
    chosen = []
    for index in range(max(map(len, groups))):
        for group in groups:
            if index < len(group):
                chosen.append(group[index])
                if len(chosen) == maximum:
                    return sorted(chosen, key=lambda r: r["path"])
    raise RuntimeError("Subset allocation failed")


def extract_dataset(archive, cache_dir, digest):
    root = Path(cache_dir) / digest[:16]
    marker = root / "extraction_complete.json"
    if marker.exists() and read_json(marker).get("archive_sha256") == digest:
        if (root / "Training").is_dir() and (root / "Testing").is_dir():
            return root
    root.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as z:
        for item in z.infolist():
            target = (root / item.filename).resolve()
            if not target.is_relative_to(root.resolve()) or "\\" in item.filename:
                raise ValueError(f"Unsafe archive member: {item.filename}")
        z.extractall(root)
    if not (root / "Training").is_dir() or not (root / "Testing").is_dir():
        raise ValueError("Expected Training/ and Testing/ in the dataset archive")
    write_json(marker, {"archive_sha256": digest})
    return root


def canonical_splits(root):
    """Use the original Keras directory split before taking any smoke subsets."""
    train, val = tf.keras.utils.image_dataset_from_directory(
        root / "Training", validation_split=0.2, subset="both", seed=42,
        image_size=(224, 224), batch_size=32, label_mode="int", shuffle=True)
    test = tf.keras.utils.image_dataset_from_directory(
        root / "Testing", image_size=(224, 224), batch_size=32,
        label_mode="int", shuffle=False)
    assert list(train.class_names) == list(val.class_names) == list(test.class_names) == CLASSES
    parts = {}
    for name, ds, expected in (("train", train, 4480), ("val", val, 1120),
                               ("test", test, 1600)):
        records = [{"path": str(Path(p).relative_to(root)),
                    "label": CLASSES.index(Path(p).parent.name)} for p in ds.file_paths]
        if len(records) != expected:
            raise ValueError(f"{name}: expected {expected}, got {len(records)}")
        parts[name] = records
    if {r["path"] for r in parts["train"]} & {r["path"] for r in parts["val"]}:
        raise ValueError("Training/validation file overlap")
    return parts


class Run:
    def __init__(self, config_path):
        self.job = read_json(config_path)
        self.config = Config(**self.job["experiment"]).validate()
        if not tf.__version__.startswith("2.20."):
            raise RuntimeError("TensorFlow 2.20.x is required")
        self.root = Path(self.job["run_dir"]).resolve()
        self.archive = Path(self.job["dataset_zip"]).resolve()
        self.initial = Path(self.job["initial_model"]).resolve()
        self.cache = Path(self.job["dataset_cache"]).resolve()
        if self.initial.is_relative_to(self.root) or self.archive.is_relative_to(self.root):
            raise ValueError("Inputs must be outside the new run output directory")
        tf.keras.utils.set_random_seed(self.config.seed)
        tf.config.experimental.enable_op_determinism()
        self.signature = json_hash({"job": self.job, "source": source_identity()})

    def verify_inputs(self):
        for path, expected in ((self.archive, self.config.expected_dataset_sha256),
                               (self.initial, self.config.expected_classifier_sha256)):
            if not path.is_file():
                raise FileNotFoundError(path)
            if sha256(path) != expected:
                raise ValueError(f"Input SHA-256 mismatch: {path}")

    def guard(self):
        manifest = read_json(self.root / "manifest.json")
        if manifest["signature"] != self.signature:
            raise ValueError("Code/config changed. Choose a NEW RUN_ID; do not mix runs.")
        self.verify_inputs()
        split_path = self.root / "splits.json"
        if sha256(split_path) != manifest["splits_sha256"]:
            raise ValueError("Saved data split changed")
        self.parts = read_json(split_path)
        self.data_root = extract_dataset(self.archive, self.cache,
                                         self.config.expected_dataset_sha256)

    def prepare(self):
        if (self.root / "manifest.json").exists():
            self.guard()
            print("Existing run verified:", self.root)
            return
        if self.root.exists() and any(p.name != "config.json" for p in self.root.iterdir()):
            raise ValueError("Nonempty run without manifest; use a new RUN_ID")
        self.verify_inputs()
        root = extract_dataset(self.archive, self.cache, self.config.expected_dataset_sha256)
        parts = canonical_splits(root)
        original_counts = {key: len(value) for key, value in parts.items()}
        excluded = []
        if self.config.exclude_known_test_duplicates:
            with (HERE / "known_test_duplicates.csv").open(encoding="utf-8") as f:
                excluded = [row["test_path"] for row in csv.DictReader(f)]
            known = set(excluded)
            if len(known) != 100 or not known <= {r["path"] for r in parts["test"]}:
                raise ValueError("Known duplicate list does not match this dataset")
            parts["test"] = [r for r in parts["test"] if r["path"] not in known]
        eligible_counts = {key: len(value) for key, value in parts.items()}
        for key, maximum in (("train", self.config.max_train),
                             ("val", self.config.max_val), ("test", self.config.max_test)):
            parts[key] = balanced_subset(parts[key], maximum, self.config.seed)
        self.root.mkdir(parents=True, exist_ok=True)
        write_json(self.root / "splits.json", parts)
        try:
            commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO,
                                             text=True).strip()
        except (OSError, subprocess.CalledProcessError):
            commit = "unavailable"
        manifest = {"signature": self.signature, "job": self.job,
                    "source_sha256": source_identity(), "git_commit": commit,
                    "tensorflow": tf.__version__, "python": platform.python_version(),
                    "created_utc": datetime.now(timezone.utc).isoformat(),
                    "gpu_devices": [d.name for d in tf.config.list_physical_devices("GPU")],
                    "splits_sha256": sha256(self.root / "splits.json"),
                    "split_seed": 42, "original_counts": original_counts, "eligible_counts": eligible_counts,
                    "used_counts": {k: len(v) for k, v in parts.items()},
                    "excluded_test_duplicates": excluded,
                    "pixel_scale": "float32 [0,255]; epsilon and alpha in raw pixel units",
                    "selection": "mean(clean val accuracy, PGD val accuracy at train epsilon)",
                    "limitations": ["Not an exact reproduction of A6",
                                    "Patient-level independence is not established",
                                    "Known 100 train/test duplicates excluded by default; other leakage may remain",
                                    "One seed; smoke output is not a research result",
                                    "FS is inference-time quantization then Gaussian blur",
                                    "Adaptive PGD/BPDA evaluation is not a robustness guarantee"]}
        write_json(self.root / "manifest.json", manifest)
        self.guard()
        print(json.dumps({"used_counts": manifest["used_counts"],
                          "eligible_counts": eligible_counts, "mode": self.config.mode}, indent=2))

    def dataset(self, split, epoch=None):
        records = self.parts[split]
        paths = [str(self.data_root / row["path"]) for row in records]
        labels = [row["label"] for row in records]
        ds = tf.data.Dataset.from_tensor_slices((paths, labels))
        if epoch is not None:
            ds = ds.shuffle(len(records), seed=self.config.seed + epoch,
                            reshuffle_each_iteration=False)

        def decode(path, label):
            image = tf.io.decode_image(tf.io.read_file(path), channels=3, expand_animations=False)
            image.set_shape([None, None, 3])
            return tf.image.resize(tf.cast(image, tf.float32), [224, 224]), label

        options = tf.data.Options()
        options.experimental_deterministic = True
        options.threading.private_threadpool_size = 2
        return (ds.map(decode, num_parallel_calls=2).batch(self.config.batch_size)
                .with_options(options).prefetch(1))

    def load_initial(self, for_training=False):
        model = tf.keras.models.load_model(self.initial, compile=False)
        if model.input_shape[1:] != (224, 224, 3) or model.output_shape[-1] != 4:
            raise ValueError("Expected the original 224x224 four-class classifier")
        if for_training:
            model.trainable = True
            backbone = next((l for l in model.layers if l.name.startswith("mobilenetv2")), None)
            if backbone is None:
                raise ValueError("MobileNetV2 backbone missing")
            count = self.config.unfreeze_backbone_layers
            backbone.trainable = count > 0
            if count > len(backbone.layers):
                raise ValueError("Too many backbone layers requested")
            for index, layer in enumerate(backbone.layers):
                layer.trainable = (count > 0 and index >= len(backbone.layers) - count
                                   and not isinstance(layer, tf.keras.layers.BatchNormalization))
            model.compile(optimizer=tf.keras.optimizers.Adam(self.config.learning_rate),
                          loss="sparse_categorical_crossentropy")
        return model

    def validate_model(self, model):
        attack = make_attack(model, self.config, self.config.train_epsilon, "pgd",
                             self.config.train_pgd_steps, alpha=self.config.train_pgd_alpha)
        clean_correct = adv_correct = n = 0
        for index, (x, y) in enumerate(self.dataset("val")):
            adv = attack(x, y, tf.constant([self.config.seed, index], tf.int32))
            clean_correct += int(tf.reduce_sum(tf.cast(tf.argmax(model(x, training=False), 1,
                                                output_type=tf.int32) == y, tf.int32)))
            adv_correct += int(tf.reduce_sum(tf.cast(tf.argmax(model(adv, training=False), 1,
                                              output_type=tf.int32) == y, tf.int32)))
            n += len(y)
        return {"clean_val_accuracy": clean_correct / n, "pgd_val_accuracy": adv_correct / n,
                "selection_score": (clean_correct + adv_correct) / (2 * n)}

    def train(self, branch):
        self.guard()
        if branch not in ("clean", "adversarial"):
            raise ValueError(branch)
        folder = self.root / "training" / branch
        folder.mkdir(parents=True, exist_ok=True)
        history = []
        # An epoch is committed only when model.keras AND state.json exist and match.
        for epoch in range(1, self.config.epochs + 1):
            state = folder / f"epoch_{epoch:03d}" / "state.json"
            if not state.exists():
                break
            record = read_json(state)
            if record["epoch"] != epoch or record["signature"] != self.signature:
                raise ValueError("Epoch record mismatch")
            if sha256(state.parent / "model.keras") != record["model_sha256"]:
                raise ValueError("Epoch checkpoint changed")
            history.append(record)
        if len(history) < self.config.epochs:
            if history:
                model = tf.keras.models.load_model(folder / f"epoch_{len(history):03d}" / "model.keras")
            else:
                model = self.load_initial(for_training=True)
            fgsm = make_attack(model, self.config, self.config.train_epsilon, "fgsm")
            pgd = make_attack(model, self.config, self.config.train_epsilon, "pgd",
                              self.config.train_pgd_steps, alpha=self.config.train_pgd_alpha)

            @tf.function(reduce_retracing=True)
            def update(x, y, adv):
                # Same images, optimizer steps and two forward passes in both branches.
                with tf.GradientTape() as tape:
                    clean_loss = tf.reduce_mean(tf.keras.losses.sparse_categorical_crossentropy(
                        y, model(x, training=True)))
                    second_loss = tf.reduce_mean(tf.keras.losses.sparse_categorical_crossentropy(
                        y, model(adv, training=True)))
                    fraction = self.config.adversarial_fraction
                    loss = (1. - fraction) * clean_loss + fraction * second_loss
                gradients = tape.gradient(loss, model.trainable_variables)
                model.optimizer.apply_gradients(zip(gradients, model.trainable_variables))
                return loss

            for epoch in range(len(history) + 1, self.config.epochs + 1):
                tf.keras.utils.set_random_seed(self.config.seed + epoch)
                loss_sum = 0.
                seen = 0
                for batch, (x, y) in enumerate(self.dataset("train", epoch)):
                    if branch == "clean":
                        adv = x
                    else:
                        kind = self.config.train_attack
                        use_fgsm = kind == "fgsm" or (kind == "mixed" and batch % 2 == 0)
                        attack = fgsm if use_fgsm else pgd
                        adv = attack(x, y, tf.constant([self.config.seed + epoch, batch], tf.int32))
                    loss_sum += float(update(x, y, adv)) * len(y)
                    seen += len(y)
                    if batch % 25 == 0:
                        print(f"{branch} epoch {epoch}/{self.config.epochs} batch {batch} loss {loss_sum / seen:.4f}", flush=True)
                values = self.validate_model(model)
                epoch_dir = folder / f"epoch_{epoch:03d}"
                epoch_dir.mkdir(parents=True, exist_ok=True)
                checkpoint = epoch_dir / "model.keras"
                model.save(checkpoint)
                record = {"epoch": epoch, "signature": self.signature,
                          "model_sha256": sha256(checkpoint), "train_loss": loss_sum / seen,
                          "train_images": seen, "optimizer_steps": int(model.optimizer.iterations),
                          "trainable_parameters": int(sum(np.prod(v.shape) for v in model.trainable_variables)),
                          **values}
                write_json(epoch_dir / "state.json", record)
                history.append(record)
                print(json.dumps(record, indent=2), flush=True)
        best = max(history, key=lambda r: (r["selection_score"], r["clean_val_accuracy"], -r["epoch"]))
        summary = {"branch": branch, "signature": self.signature, "history": history,
                   "selected_epoch": best["epoch"], "model_sha256": best["model_sha256"],
                   "model_path": str(folder / f"epoch_{best['epoch']:03d}" / "model.keras")}
        write_json(folder / "summary.json", summary)
        print("Selected checkpoint:", summary["model_path"])

    def conditions(self):
        result = [("original_reference", self.initial, False, False)]
        for branch in ("clean", "adversarial"):
            summary = read_json(self.root / "training" / branch / "summary.json")
            if summary["signature"] != self.signature:
                raise ValueError("Training summary mismatch")
            model_path = Path(summary["model_path"])
            if sha256(model_path) != summary["model_sha256"]:
                raise ValueError("Selected model changed")
            result.extend([(branch, model_path, False, True),
                           (branch + "_fs", model_path, True, True)])
        return result

    def evaluate(self):
        self.guard()
        for condition, model_path, fs, primary in self.conditions():
            model = tf.keras.models.load_model(model_path, compile=False)
            for protocol in ("clean", "adaptive"):
                specs = [("clean", 0., 0)] if protocol == "clean" else [
                    (kind, epsilon, steps)
                    for epsilon in self.config.eval_epsilons
                    for kind, steps in [("fgsm", 1)] + [("pgd", s) for s in self.config.eval_pgd_steps]]
                for kind, epsilon, steps in specs:
                    self.evaluate_task(condition, model, model_path, fs, primary,
                                       protocol, kind, epsilon, steps)
            del model
            tf.keras.backend.clear_session()
        self.evaluate_common()

    def evaluate_common(self):
        """Generate each attack batch once and score all conditions on those exact images.

        Keep only predictions on Drive, not gigabytes of generated MRI tensors.
        """
        conditions = self.conditions()
        models = {str(p): tf.keras.models.load_model(p, compile=False)
                  for p in {c[1] for c in conditions}}
        source = models[str(self.initial)]
        specs = [(kind, epsilon, steps) for epsilon in self.config.eval_epsilons
                 for kind, steps in [("fgsm", 1)] + [("pgd", s) for s in self.config.eval_pgd_steps]]
        for kind, epsilon, steps in specs:
            jobs = []
            for condition, path, fs, primary in conditions:
                description, task = self.task_description(condition, path, "common_transfer", kind, epsilon, steps)
                if self.task_cached(description, task):
                    continue
                jobs.append((description, task, predictor(models[str(path)], self.config, fs), fs, primary, []))
            if not jobs:
                continue
            attack = make_attack(source, self.config, epsilon, kind, steps, self.config.eval_restarts)
            offset = 0
            for batch, (x, y) in enumerate(self.dataset("test")):
                adv = attack(x, y, tf.constant([self.config.seed, batch], tf.int32))
                if float(tf.reduce_max(tf.abs(adv - x))) > epsilon + 1e-4:
                    raise ValueError("Common attack exceeded budget")
                for description, task, exact, fs, primary, rows in jobs:
                    before = tf.argmax(exact(x), 1, output_type=tf.int32).numpy()
                    after = tf.argmax(exact(adv), 1, output_type=tf.int32).numpy()
                    for i, label in enumerate(y.numpy()):
                        rows.append({"path": self.parts["test"][offset + i]["path"],
                                     "label": int(label), "prediction": int(after[i]),
                                     "clean_prediction": int(before[i])})
                offset += len(y)
                if batch % 25 == 0:
                    print(f"common_transfer {kind} eps={epsilon} steps={steps}: {offset}/{len(self.parts['test'])}", flush=True)
            for description, task, exact, fs, primary, rows in jobs:
                self.save_evaluation(description, task, fs, primary, rows)
        models.clear()
        tf.keras.backend.clear_session()

    def task_description(self, condition, model_path, protocol, kind, epsilon, steps):
        description = {"condition": condition, "protocol": protocol, "attack": kind,
                       "epsilon_255": epsilon, "pgd_steps": steps,
                       "model_sha256": sha256(model_path), "signature": self.signature}
        return description, self.root / "evaluation" / json_hash(description)[:20]

    def task_cached(self, description, task):
        if not (task / "metrics.json").exists():
            return False
        cached = read_json(task / "metrics.json")
        if cached["task"] != description or sha256(task / "predictions.csv") != cached["predictions_sha256"]:
            raise ValueError("Cached evaluation changed")
        print("SKIPPED", description["condition"], description["protocol"],
              description["attack"], description["epsilon_255"], description["pgd_steps"], flush=True)
        return True

    def evaluate_task(self, condition, model, model_path, fs, primary, protocol, kind, epsilon, steps):
        description, task = self.task_description(condition, model_path, protocol, kind, epsilon, steps)
        if self.task_cached(description, task):
            return
        exact = predictor(model, self.config, fs)
        attack = None
        if protocol == "adaptive":
            attack = make_attack(model, self.config, epsilon, kind, steps,
                                 self.config.eval_restarts, fs)
        rows = []
        offset = 0
        for batch, (x, y) in enumerate(self.dataset("test")):
            clean_predictions = tf.argmax(exact(x), 1, output_type=tf.int32).numpy()
            if attack is not None:
                adv = attack(x, y, tf.constant([self.config.seed, batch], tf.int32))
            else:
                adv = x
            delta = float(tf.reduce_max(tf.abs(adv - x)))
            if delta > epsilon + 1e-4:
                raise ValueError(f"Attack exceeded budget: {delta} > {epsilon}")
            predictions = tf.argmax(exact(adv), 1, output_type=tf.int32).numpy()
            for i, label in enumerate(y.numpy()):
                rows.append({"path": self.parts["test"][offset + i]["path"],
                             "label": int(label), "prediction": int(predictions[i]),
                             "clean_prediction": int(clean_predictions[i])})
            offset += len(y)
            if batch % 25 == 0:
                print(f"{condition} {protocol} {kind} eps={epsilon} steps={steps}: {offset}/{len(self.parts['test'])}", flush=True)
        self.save_evaluation(description, task, fs, primary, rows)

    def save_evaluation(self, description, task, fs, primary, rows):
        protocol, kind = description["protocol"], description["attack"]
        metrics = classification_metrics([r["label"] for r in rows], [r["prediction"] for r in rows])
        clean_correct = sum(r["clean_prediction"] == r["label"] for r in rows)
        broken = sum(r["clean_prediction"] == r["label"] and r["prediction"] != r["label"] for r in rows)
        task.mkdir(parents=True, exist_ok=True)
        with (task / "predictions.csv").open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        write_json(task / "metrics.json", {"task": description, "primary_condition": primary,
                   "mode": self.config.mode, "fs": fs, "metrics": metrics,
                   "clean_correct": clean_correct, "correct_to_wrong": broken,
                   "attack_success_rate_initially_correct": broken / clean_correct if clean_correct else None,
                   "predictions_sha256": sha256(task / "predictions.csv"),
                   "attack_note": ("BPDA smooth + identity; worst per image" if fs and protocol == "adaptive"
                                   else "common source classifier" if protocol == "common_transfer" else ""),
                   "restarts": self.config.eval_restarts if kind == "pgd" else 1})

    def summarize(self):
        self.guard()
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        rows = []
        for path in sorted((self.root / "evaluation").glob("*/metrics.json")):
            value = read_json(path)
            if value["task"]["signature"] != self.signature:
                raise ValueError("Mixed evaluation runs")
            if sha256(path.parent / "predictions.csv") != value["predictions_sha256"]:
                raise ValueError("Prediction file changed")
            record = {k: value["task"][k] for k in ("condition", "protocol", "attack", "epsilon_255", "pgd_steps")}
            record.update({"mode": self.config.mode, "primary_condition": value["primary_condition"],
                           "n": value["metrics"]["n"], "accuracy_percent": 100 * value["metrics"]["accuracy"],
                           "macro_f1": value["metrics"]["macro_f1"], "correct_to_wrong": value["correct_to_wrong"]})
            for label in CLASSES:
                record[f"recall_{label}"] = value["metrics"]["per_class_recall"][label]
            rows.append(record)
        expected = len(self.conditions()) * (1 + 2 * len(self.config.eval_epsilons)
                                             * (1 + len(self.config.eval_pgd_steps)))
        if len(rows) != expected:
            raise ValueError(f"Evaluation incomplete ({len(rows)}/{expected}); run evaluate first")
        path = self.root / "summary.csv"
        with path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        for protocol in ("common_transfer", "adaptive"):
            fig, ax = plt.subplots(figsize=(8, 5))
            for condition, _, _, primary in self.conditions():
                if not primary:
                    continue
                sub = sorted([r for r in rows if r["condition"] == condition and r["protocol"] == protocol
                              and r["attack"] == "pgd" and r["pgd_steps"] == max(self.config.eval_pgd_steps)],
                             key=lambda r: r["epsilon_255"])
                ax.plot([r["epsilon_255"] for r in sub], [r["accuracy_percent"] for r in sub], marker="o", label=condition)
            ax.set(xlabel="Attack budget epsilon (0-255 pixel units)", ylabel="Classification accuracy (%)",
                   ylim=(0, 100), title=f"{protocol} | {self.config.mode.upper()} | PGD-{max(self.config.eval_pgd_steps)}")
            ax.grid(alpha=.2)
            ax.legend()
            fig.tight_layout()
            fig.savefig(self.root / f"accuracy_{protocol}.png", dpi=180)
            plt.close(fig)
        print("Saved", path, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("prepare", "train-clean", "train-adversarial", "evaluate", "summarize"))
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    run = Run(args.config)
    if args.stage.startswith("train-"):
        run.train(args.stage.removeprefix("train-"))
    else:
        getattr(run, args.stage)()


if __name__ == "__main__":
    main()
