"""TF-IDF + Multinomial Logistic Regression (Softmax) ML Classifier for automated complaint routing.

Uses weighted word unigrams, word bigrams, and subword character n-grams (3-4)
with sublinear TF-IDF normalization and L2-regularized Multinomial Logistic
Regression trained via SGD. Zero heavy external binary dependencies so it runs
deterministically both locally and on serverless runtimes (<2ms per prediction).
"""
from __future__ import annotations

import json
import math
import re
import threading
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.ml.dataset import (
    CATEGORY_TO_DEPARTMENT,
    PRIORITY_TRAINING_SAMPLES,
    TRAINING_SAMPLES,
)

MODEL_ARTIFACT_PATH = Path(__file__).resolve().parent / "model_artifact.json"

STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "been", "being", "by", "for",
    "from", "has", "have", "he", "her", "hers", "him", "his", "i", "in", "into",
    "is", "it", "its", "me", "my", "no", "not", "of", "on", "or", "our", "out",
    "she", "so", "that", "the", "their", "them", "there", "these", "they",
    "this", "to", "too", "us", "was", "we", "were", "what", "when", "where",
    "which", "who", "will", "with", "you", "your",
    # Common Hinglish function words
    "hai", "hain", "ho", "ka", "ke", "ki", "ko", "kya", "mein", "par", "pe",
    "se", "aur", "bhi", "nahi", "nhi", "yeh", "ye", "woh", "wo", "mere", "meri",
    "hamare", "hamari", "aap", "kar", "raha", "rahi", "rahe", "gaya", "gayi",
    "hota", "hoti", "please", "sir", "madam", "kindly", "urgent",
})

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def extract_features(text: str) -> List[Tuple[str, float]]:
    """Extract weighted word unigrams, bigrams, and word-boundary character n-grams (3-4)."""
    cleaned = text.lower()
    raw_tokens = _TOKEN_RE.findall(cleaned)
    words = [t for t in raw_tokens if len(t) >= 2 and t not in STOPWORDS]

    features: List[Tuple[str, float]] = []
    # Word unigrams carry strong semantic signal
    for w in words:
        features.append((f"w:{w}", 2.2))

    # Word bigrams capture exact domain phrases ("water supply", "street light", "wrong challan")
    for i in range(len(words) - 1):
        features.append((f"b:{words[i]}_{words[i + 1]}", 2.8))

    # Character n-grams (3 and 4 chars) within word boundaries for typo & stem resilience
    for w in words:
        if len(w) >= 4:
            padded = f"<{w}>"
            for n in (3, 4):
                for j in range(len(padded) - n + 1):
                    features.append((f"c:{padded[j:j + n]}", 0.45))

    return features


class TfidfSoftmaxClassifier:
    """TF-IDF Vectorizer + L2-regularized Multinomial Logistic Regression (Softmax)."""

    def __init__(self, learning_rate: float = 0.25, l2_reg: float = 1e-4, epochs: int = 45):
        self.learning_rate = learning_rate
        self.l2_reg = l2_reg
        self.epochs = epochs
        self.classes: List[str] = []
        self.vocab: Dict[str, int] = {}
        self.idf: List[float] = []
        self.weights: List[List[float]] = []  # [K][V]
        self.bias: List[float] = []           # [K]

    def fit(self, samples: Sequence[Tuple[str, str]]) -> "TfidfSoftmaxClassifier":
        if not samples:
            raise ValueError("Cannot train classifier on empty dataset.")

        docs_features = [extract_features(text) for text, _ in samples]
        labels = [label for _, label in samples]

        self.classes = sorted(set(labels))
        class_to_idx = {c: i for i, c in enumerate(self.classes)}

        # Build vocabulary and document frequency
        df: Counter[str] = Counter()
        for feats in docs_features:
            for f, _ in set(feats):
                df[f] += 1

        vocab_terms = sorted(df.keys())
        self.vocab = {term: idx for idx, term in enumerate(vocab_terms)}
        num_docs = len(samples)
        num_feats = len(vocab_terms)
        num_classes = len(self.classes)

        # Smooth IDF: ln((1 + N) / (1 + df)) + 1
        self.idf = [
            math.log((1.0 + num_docs) / (1.0 + df[term])) + 1.0
            for term in vocab_terms
        ]

        # Build L2-normalized sparse TF-IDF vectors
        doc_vectors: List[Dict[int, float]] = []
        for feats in docs_features:
            tf_counts: Counter[str] = Counter()
            feat_weights: Dict[str, float] = {}
            for f, fw in feats:
                tf_counts[f] += 1
                feat_weights[f] = fw

            vec: Dict[int, float] = {}
            sq_sum = 0.0
            for f, count in tf_counts.items():
                idx = self.vocab.get(f)
                if idx is not None:
                    val = (1.0 + math.log(count)) * feat_weights[f] * self.idf[idx]
                    vec[idx] = val
                    sq_sum += val * val

            norm = math.sqrt(sq_sum) or 1.0
            for idx in vec:
                vec[idx] /= norm
            doc_vectors.append(vec)

        targets = [class_to_idx[label] for label in labels]

        # Deterministic interleaved ordering for stable SGD convergence
        indices = list(range(num_docs))
        # Sort by (index % 7, index) to interleave classes cleanly without RNG state
        indices.sort(key=lambda idx: (idx % 7, idx))

        self.weights = [[0.0] * num_feats for _ in range(num_classes)]
        self.bias = [0.0] * num_classes

        for epoch in range(self.epochs):
            # Mild learning rate decay across epochs
            lr = self.learning_rate / (1.0 + 0.02 * epoch)
            for doc_i in indices:
                x = doc_vectors[doc_i]
                y = targets[doc_i]
                if not x:
                    continue

                logits = [
                    self.bias[k] + sum(xv * self.weights[k][fi] for fi, xv in x.items())
                    for k in range(num_classes)
                ]
                max_logit = max(logits)
                exps = [math.exp(z - max_logit) for z in logits]
                exp_sum = sum(exps) or 1.0
                probs = [e / exp_sum for e in exps]

                for k in range(num_classes):
                    err = probs[k] - (1.0 if k == y else 0.0)
                    self.bias[k] -= lr * err
                    w_row = self.weights[k]
                    for fi, xv in x.items():
                        w_row[fi] -= lr * (err * xv + self.l2_reg * w_row[fi])

        return self

    def vectorize(self, text: str) -> Dict[int, float]:
        feats = extract_features(text)
        tf_counts: Counter[int] = Counter()
        feat_weights: Dict[int, float] = {}
        for f, fw in feats:
            idx = self.vocab.get(f)
            if idx is not None:
                tf_counts[idx] += 1
                feat_weights[idx] = fw

        if not tf_counts:
            return {}

        vec: Dict[int, float] = {}
        sq_sum = 0.0
        for idx, count in tf_counts.items():
            val = (1.0 + math.log(count)) * feat_weights[idx] * self.idf[idx]
            vec[idx] = val
            sq_sum += val * val

        norm = math.sqrt(sq_sum) or 1.0
        for idx in vec:
            vec[idx] /= norm
        return vec

    def predict_proba(self, text: str) -> List[Tuple[str, float]]:
        if not self.classes:
            return []
        vec = self.vectorize(text)
        if not vec:
            uniform = 1.0 / len(self.classes)
            return [(c, uniform) for c in self.classes]

        logits = [
            self.bias[k] + sum(xv * self.weights[k][fi] for fi, xv in vec.items())
            for k in range(len(self.classes))
        ]
        max_logit = max(logits)
        exps = [math.exp(z - max_logit) for z in logits]
        exp_sum = sum(exps) or 1.0
        probs = [e / exp_sum for e in exps]

        return sorted(zip(self.classes, probs), key=lambda item: item[1], reverse=True)

    def predict(self, text: str) -> Tuple[str, float]:
        ranked = self.predict_proba(text)
        if not ranked:
            return ("Other Civic Issues", 0.0)
        return ranked[0]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "learning_rate": self.learning_rate,
            "l2_reg": self.l2_reg,
            "epochs": self.epochs,
            "classes": self.classes,
            "vocab": self.vocab,
            "idf": self.idf,
            "weights": self.weights,
            "bias": self.bias,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TfidfSoftmaxClassifier":
        model = cls(
            learning_rate=float(data.get("learning_rate", 0.25)),
            l2_reg=float(data.get("l2_reg", 1e-4)),
            epochs=int(data.get("epochs", 45)),
        )
        model.classes = list(data["classes"])
        model.vocab = {str(k): int(v) for k, v in data["vocab"].items()}
        model.idf = [float(x) for x in data["idf"]]
        model.weights = [[float(x) for x in row] for row in data["weights"]]
        model.bias = [float(x) for x in data["bias"]]
        return model


@dataclass
class PredictionResult:
    predicted_category: str
    confidence: float
    predicted_department: str
    predicted_priority: str
    priority_confidence: float
    is_challan_related: bool
    top_predictions: List[Dict[str, Any]] = field(default_factory=list)


def evaluate_cross_validation(
    samples: Sequence[Tuple[str, str]],
    k_folds: int = 5,
) -> Dict[str, Any]:
    """Run deterministic stratified k-fold cross-validation and return accuracy & macro-F1."""
    by_class: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
    for text, label in samples:
        by_class[label].append((text, label))

    folds: List[List[Tuple[str, str]]] = [[] for _ in range(k_folds)]
    for label in sorted(by_class.keys()):
        items = by_class[label]
        for idx, item in enumerate(items):
            folds[idx % k_folds].append(item)

    y_true: List[str] = []
    y_pred: List[str] = []

    for fold_idx in range(k_folds):
        val_set = folds[fold_idx]
        train_set = [item for i, f in enumerate(folds) if i != fold_idx for item in f]
        if not val_set or not train_set:
            continue
        clf = TfidfSoftmaxClassifier()
        clf.fit(train_set)
        for text, true_label in val_set:
            pred_label, _ = clf.predict(text)
            y_true.append(true_label)
            y_pred.append(pred_label)

    total = len(y_true)
    correct = sum(1 for t, p in zip(y_true, y_pred) if t == p)
    accuracy = round(correct / total, 4) if total else 0.0

    classes = sorted(set(y_true))
    per_class: Dict[str, Dict[str, Any]] = {}
    f1_scores: List[float] = []

    for c in classes:
        tp = sum(1 for t, p in zip(y_true, y_pred) if t == c and p == c)
        fp = sum(1 for t, p in zip(y_true, y_pred) if t != c and p == c)
        fn = sum(1 for t, p in zip(y_true, y_pred) if t == c and p != c)
        prec = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        rec = tp / (tp + fn) if (tp + fn) > 0 else 0.0
        f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
        f1_scores.append(f1)
        per_class[c] = {
            "precision": round(prec, 4),
            "recall": round(rec, 4),
            "f1": round(f1, 4),
            "support": sum(1 for t in y_true if t == c),
        }

    macro_f1 = round(sum(f1_scores) / len(f1_scores), 4) if f1_scores else 0.0
    return {
        "k_folds": k_folds,
        "total_evaluated": total,
        "accuracy": accuracy,
        "macro_f1": macro_f1,
        "per_class": per_class,
    }


class ComplaintMLModel:
    """High-level wrapper managing category & priority TF-IDF Softmax ML classifiers."""

    def __init__(self):
        self.category_model = TfidfSoftmaxClassifier(learning_rate=0.25, l2_reg=1e-4, epochs=45)
        self.priority_model = TfidfSoftmaxClassifier(learning_rate=0.25, l2_reg=2e-4, epochs=45)
        self.metrics: Dict[str, Any] = {}
        self.training_samples_count: int = 0
        self.is_trained: bool = False

    def train(
        self,
        extra_category_samples: Optional[Sequence[Tuple[str, str]]] = None,
        extra_priority_samples: Optional[Sequence[Tuple[str, str]]] = None,
        run_cv: bool = True,
    ) -> Dict[str, Any]:
        cat_samples = list(TRAINING_SAMPLES)
        if extra_category_samples:
            cat_samples.extend(extra_category_samples)

        prio_samples = list(PRIORITY_TRAINING_SAMPLES)
        if extra_priority_samples:
            prio_samples.extend(extra_priority_samples)

        self.category_model.fit(cat_samples)
        self.priority_model.fit(prio_samples)
        self.training_samples_count = len(cat_samples)
        self.is_trained = True

        cv_metrics = evaluate_cross_validation(cat_samples, k_folds=5) if run_cv else {}
        self.metrics = {
            "algorithm": "TF-IDF (Word 1-2 grams + Char 3-4 grams) + Multinomial Logistic Regression (Softmax)",
            "vocabulary_size": len(self.category_model.vocab),
            "classes": self.category_model.classes,
            "training_samples": len(cat_samples),
            "priority_training_samples": len(prio_samples),
            "cv_accuracy": cv_metrics.get("accuracy"),
            "cv_macro_f1": cv_metrics.get("macro_f1"),
            "per_class_metrics": cv_metrics.get("per_class", {}),
        }
        return self.metrics

    def predict(
        self,
        title: str = "",
        description: str = "",
        location_address: str = "",
    ) -> PredictionResult:
        if not self.is_trained:
            self.train(run_cv=True)

        # Give title slightly higher signal alongside description and optional location
        combined_parts = [title.strip(), title.strip(), description.strip(), location_address.strip()]
        combined_text = " ".join(p for p in combined_parts if p)

        ranked_cats = self.category_model.predict_proba(combined_text)
        best_cat, best_conf = ranked_cats[0] if ranked_cats else ("Other Civic Issues", 0.0)

        prio_text = f"{title} {description}".strip()
        best_prio, prio_conf = self.priority_model.predict(prio_text)

        predicted_dept = CATEGORY_TO_DEPARTMENT.get(best_cat, "Roads & Infrastructure")
        top_preds = [
            {
                "category": cat,
                "department": CATEGORY_TO_DEPARTMENT.get(cat, "Other"),
                "confidence": round(prob, 4),
            }
            for cat, prob in ranked_cats[:3]
        ]

        return PredictionResult(
            predicted_category=best_cat,
            confidence=round(best_conf, 4),
            predicted_department=predicted_dept,
            predicted_priority=best_prio,
            priority_confidence=round(prio_conf, 4),
            is_challan_related=(best_cat == "Traffic & Challan"),
            top_predictions=top_preds,
        )

    def save(self, path: Path = MODEL_ARTIFACT_PATH) -> None:
        payload = {
            "category_model": self.category_model.to_dict(),
            "priority_model": self.priority_model.to_dict(),
            "metrics": self.metrics,
            "training_samples_count": self.training_samples_count,
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload), encoding="utf-8")
        except Exception:
            pass

    @classmethod
    def load(cls, path: Path = MODEL_ARTIFACT_PATH) -> Optional["ComplaintMLModel"]:
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            instance = cls()
            instance.category_model = TfidfSoftmaxClassifier.from_dict(data["category_model"])
            instance.priority_model = TfidfSoftmaxClassifier.from_dict(data["priority_model"])
            instance.metrics = data.get("metrics", {})
            instance.training_samples_count = int(data.get("training_samples_count", 0))
            instance.is_trained = True
            return instance
        except Exception:
            return None

    def get_status(self) -> Dict[str, Any]:
        if not self.is_trained:
            self.train(run_cv=True)
        return {
            "is_trained": self.is_trained,
            **self.metrics,
        }


_model_lock = threading.Lock()
_cached_model: Optional[ComplaintMLModel] = None


def get_ml_classifier() -> ComplaintMLModel:
    """Return a thread-safe singleton ML classifier (loading artifact or training on demand)."""
    global _cached_model
    with _model_lock:
        if _cached_model is not None and _cached_model.is_trained:
            return _cached_model

        loaded = ComplaintMLModel.load(MODEL_ARTIFACT_PATH)
        if loaded is not None:
            _cached_model = loaded
            return _cached_model

        model = ComplaintMLModel()
        model.train(run_cv=True)
        model.save(MODEL_ARTIFACT_PATH)
        _cached_model = model
        return _cached_model


def retrain_ml_classifier(
    extra_category_samples: Optional[Sequence[Tuple[str, str]]] = None,
) -> ComplaintMLModel:
    """Retrain the ML classifier with optional DB-verified samples and refresh singleton."""
    global _cached_model
    with _model_lock:
        model = ComplaintMLModel()
        model.train(extra_category_samples=extra_category_samples, run_cv=True)
        model.save(MODEL_ARTIFACT_PATH)
        _cached_model = model
        return _cached_model
