"""Deterministic preprocessing and attacks on images in the 0--255 input scale."""
from dataclasses import asdict, dataclass
import hashlib
import json
import math
from pathlib import Path

import numpy as np
import tensorflow as tf

DATASET_SHA256 = "882817250048c78ef7a759cf23e540d7b581f2327b16663c9d3db12f5d2ffdb4"
CLASSIFIER_SHA256 = "ff09342ee1fa88febbdfb132a74704ef977056c41839b956ad32de564adef60e"
CLASSES = ["glioma", "meningioma", "notumor", "pituitary"]


@dataclass
class Config:
    mode: str = "smoke"
    seed: int = 42
    batch_size: int = 8
    epochs: int = 1
    learning_rate: float = 0.0001
    train_epsilon: float = 4.0
    train_pgd_steps: int = 3
    train_pgd_alpha: float = 1.0
    train_attack: str = "mixed"
    adversarial_fraction: float = 0.5
    unfreeze_backbone_layers: int = 0
    eval_epsilons: tuple = (2.0,)
    eval_pgd_steps: tuple = (3,)
    eval_restarts: int = 1
    bits: int = 4
    blur_kernel: int = 3
    blur_sigma: float = 0.8
    max_train: int = 64
    max_val: int = 32
    max_test: int = 32
    exclude_known_test_duplicates: bool = True
    expected_dataset_sha256: str = DATASET_SHA256
    expected_classifier_sha256: str = CLASSIFIER_SHA256

    @classmethod
    def full(cls):
        return cls(mode="full", batch_size=32, epochs=10,
                   train_pgd_steps=10, eval_epsilons=(1.0, 2.0, 4.0, 8.0),
                   eval_pgd_steps=(10, 40), eval_restarts=3,
                   max_train=0, max_val=0, max_test=0)

    def validate(self):
        if self.mode not in ("smoke", "full"):
            raise ValueError("mode must be smoke or full")
        for name in ("batch_size", "epochs", "train_pgd_steps", "eval_restarts"):
            if type(getattr(self, name)) is not int or getattr(self, name) < 1:
                raise ValueError(f"{name} must be a positive integer")
        for name in ("learning_rate", "train_epsilon", "train_pgd_alpha", "blur_sigma"):
            value = getattr(self, name)
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be finite and positive")
        if self.train_epsilon > 255 or self.train_attack not in ("mixed", "fgsm", "pgd"):
            raise ValueError("Invalid training attack")
        if not 0 < self.adversarial_fraction < 1:
            raise ValueError("adversarial_fraction must be between 0 and 1")
        if type(self.unfreeze_backbone_layers) is not int or self.unfreeze_backbone_layers < 0:
            raise ValueError("unfreeze_backbone_layers must be nonnegative")
        if type(self.bits) is not int or not 1 <= self.bits <= 8:
            raise ValueError("bits must be an integer in [1, 8]")
        if self.blur_kernel < 1 or self.blur_kernel % 2 != 1 or self.blur_kernel > 223:
            raise ValueError("blur_kernel must be an odd integer in [1, 223]")
        if not self.eval_epsilons or not self.eval_pgd_steps:
            raise ValueError("Evaluation attack settings must not be empty")
        if any(not math.isfinite(e) or not 0 < e <= 255 for e in self.eval_epsilons):
            raise ValueError("epsilon must be in (0, 255] on the 0--255 scale")
        if any(type(s) is not int or s < 1 for s in self.eval_pgd_steps):
            raise ValueError("PGD step counts must be positive integers")
        if len(set(self.eval_epsilons)) != len(self.eval_epsilons):
            raise ValueError("Duplicate evaluation epsilons")
        if len(set(self.eval_pgd_steps)) != len(self.eval_pgd_steps):
            raise ValueError("Duplicate PGD step counts")
        for n in (self.max_train, self.max_val, self.max_test):
            if type(n) is not int or n < 0 or 0 < n < 4:
                raise ValueError("Subset sizes must be 0 (all) or at least 4")
        if self.mode == "full" and any((self.max_train, self.max_val, self.max_test)):
            raise ValueError("full mode must use all images; use smoke for subsets")
        for value in (self.expected_dataset_sha256, self.expected_classifier_sha256):
            if len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
                raise ValueError("Expected input SHA-256 values are required")
        return self

    def dictionary(self):
        return json.loads(json.dumps(asdict(self)))


def sha256(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def json_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False),
                   encoding="utf-8")
    tmp.replace(path)


@tf.custom_gradient
def identity_backward(source, forward_value):
    """Preserve the forward value bit-for-bit; route its gradient to source."""
    def gradient(dy):
        return dy, tf.zeros_like(forward_value)
    return forward_value, gradient


def squeeze(images, config, gradient="exact"):
    """Exact quantization + Gaussian blur forward; optional BPDA backward.

    smooth: straight-through rounding, true Gaussian gradient.
    identity: identity gradient for the entire preprocessing operation.
    Both approximations retain the EXACT preprocessing in the forward pass.
    """
    if gradient not in ("exact", "smooth", "identity"):
        raise ValueError(gradient)
    x = tf.cast(images, tf.float32)
    levels = float(2**config.bits - 1)
    quantized = tf.round(tf.clip_by_value(x, 0., 255.) / 255. * levels) / levels * 255.
    if gradient == "smooth":
        quantized = identity_backward(x, quantized)
    radius = config.blur_kernel // 2
    if radius:
        axis = tf.range(-radius, radius + 1, dtype=tf.float32)
        one = tf.exp(-(axis**2) / (2. * config.blur_sigma**2))
        one /= tf.reduce_sum(one)
        kernel = one[:, None] * one[None, :]
        kernel = tf.tile(kernel[:, :, None, None], [1, 1, tf.shape(x)[-1], 1])
        padded = tf.pad(quantized, [[0, 0], [radius, radius], [radius, radius], [0, 0]],
                        mode="REFLECT")
        result = tf.nn.depthwise_conv2d(padded, kernel, [1, 1, 1, 1], "VALID")
    else:
        result = quantized
    result = tf.clip_by_value(result, 0., 255.)
    if gradient == "identity":
        result = identity_backward(x, result)
    return result


def predictor(model, config, use_squeezing=False, gradient="exact"):
    def predict(x):
        if use_squeezing:
            x = squeeze(x, config, gradient)
        return model(x, training=False)
    return predict


def losses_and_wrong(predict, x, labels):
    p = predict(x)
    losses = tf.keras.losses.sparse_categorical_crossentropy(labels, p)
    wrong = tf.not_equal(tf.argmax(p, axis=1, output_type=tf.int32), tf.cast(labels, tf.int32))
    return losses, wrong


def prefer_candidate(best, candidate, predict, labels):
    """Retain any successful attack, then prefer larger CE within the same status."""
    old_loss, old_wrong = losses_and_wrong(predict, best, labels)
    new_loss, new_wrong = losses_and_wrong(predict, candidate, labels)
    use = tf.logical_or(tf.logical_and(new_wrong, tf.logical_not(old_wrong)),
                        tf.logical_and(tf.equal(new_wrong, old_wrong), new_loss > old_loss))
    return tf.where(use[:, None, None, None], candidate, best)


def input_gradient(predict, images, labels):
    with tf.GradientTape(watch_accessed_variables=False) as tape:
        tape.watch(images)
        loss, _ = losses_and_wrong(predict, images, labels)
        loss = tf.reduce_sum(loss)
    gradient = tape.gradient(loss, images)
    if gradient is None:
        raise RuntimeError("Missing input gradient; check the attack path")
    tf.debugging.assert_all_finite(gradient, "Non-finite input gradient")
    return gradient


def project(candidate, original, epsilon):
    return tf.clip_by_value(tf.clip_by_value(candidate, original - epsilon,
                                            original + epsilon), 0., 255.)


def make_attack(model, config, epsilon, kind="pgd", steps=10, restarts=1,
                use_squeezing=False, alpha=None):
    """Untargeted L-infinity attack. FS attacks try two BPDA gradients.

    PGD retains the worst per-image candidate across all iterates, restarts,
    BPDA variants and the FGSM candidate. No successful cases are filtered out.
    """
    if kind not in ("fgsm", "pgd") or epsilon < 0 or steps < 1 or restarts < 1:
        raise ValueError("Invalid attack settings")
    exact = predictor(model, config, use_squeezing)
    modes = ("smooth", "identity") if use_squeezing else ("exact",)
    alpha = epsilon / 4. if alpha is None else alpha

    @tf.function(reduce_retracing=True)
    def attack(images, labels, seed):
        original = tf.cast(images, tf.float32)
        labels = tf.cast(labels, tf.int32)
        best = original
        for mode_index, mode in enumerate(modes):
            approx = predictor(model, config, use_squeezing, mode)
            fgsm = project(original + epsilon * tf.sign(input_gradient(approx, original, labels)),
                           original, epsilon)
            best = prefer_candidate(best, fgsm, exact, labels)
            if kind == "pgd":
                for restart in range(restarts):
                    restart_seed = tf.random.experimental.stateless_fold_in(
                        seed, mode_index * restarts + restart)
                    noise = tf.random.stateless_uniform(tf.shape(original), restart_seed,
                                                        minval=-epsilon, maxval=epsilon)
                    adv = project(original + noise, original, epsilon)
                    best = prefer_candidate(best, adv, exact, labels)
                    for _ in tf.range(steps):
                        grad = input_gradient(approx, adv, labels)
                        adv = project(adv + alpha * tf.sign(grad), original, epsilon)
                        best = prefer_candidate(best, adv, exact, labels)
        return tf.stop_gradient(best)
    return attack


def classification_metrics(labels, predictions):
    cm = np.zeros((len(CLASSES), len(CLASSES)), dtype=np.int64)
    labels = np.asarray(labels, dtype=np.int32)
    predictions = np.asarray(predictions, dtype=np.int32)
    if len(labels) == 0 or len(labels) != len(predictions):
        raise ValueError("Empty or unequal predictions")
    np.add.at(cm, (labels, predictions), 1)
    recalls = np.divide(cm.diagonal(), cm.sum(axis=1),
                        out=np.zeros(len(CLASSES), dtype=float), where=cm.sum(axis=1) > 0)
    precision = np.divide(cm.diagonal(), cm.sum(axis=0),
                          out=np.zeros(len(CLASSES), dtype=float), where=cm.sum(axis=0) > 0)
    f1 = np.divide(2 * precision * recalls, precision + recalls,
                   out=np.zeros(len(CLASSES), dtype=float), where=precision + recalls > 0)
    return {"n": int(len(labels)), "correct": int(np.trace(cm)),
            "accuracy": float(np.trace(cm) / len(labels)),
            "macro_f1": float(f1.mean()), "confusion_matrix": cm.tolist(),
            "per_class_recall": dict(zip(CLASSES, recalls.tolist())),
            "per_class_f1": dict(zip(CLASSES, f1.tolist()))}
