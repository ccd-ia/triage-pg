"""The tabular foundation classifier (#125).

Most tests replace the network with a small fake, so they run without the ``foundation``
extra. The last ones drive the real library with untrained weights (nothing is downloaded)
and are skipped when it is not installed.
"""

from __future__ import annotations

import importlib.metadata
import io
from typing import Any

import joblib
import numpy as np
import pytest

from triage.adapters.model import _declared_engine_versions, _score_column
from triage.component.catwalk.estimators import foundation
from triage.component.catwalk.estimators.foundation import (
    TabularFoundationClassifier,
    _SdmNetwork,
)

CLASS_PATH = (
    "triage.component.catwalk.estimators.foundation.TabularFoundationClassifier"
)


class _FakeNetwork:
    """P(1) is the logistic of the first feature, once a context was given."""

    loads: list[tuple[str, str | None, str]] = []
    batches: list[int] = []

    def __init__(self, model: str, size: str | None, device: str) -> None:
        self.loads.append((model, size, device))
        self.context: tuple[np.ndarray, np.ndarray, int, int] | None = None

    def fit(self, x: np.ndarray, y: np.ndarray, n_estimators: int, seed: int) -> None:
        self.context = (x, y, n_estimators, seed)

    def predict_proba(self, x: np.ndarray) -> np.ndarray:
        assert self.context is not None
        self.batches.append(len(x))
        p = 1 / (1 + np.exp(-x[:, 0].astype(float)))
        return np.column_stack([1 - p, p])


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setattr(foundation, "_SdmNetwork", _FakeNetwork)
    monkeypatch.setattr(_FakeNetwork, "loads", [])
    monkeypatch.setattr(_FakeNetwork, "batches", [])
    return _FakeNetwork


def _data(n: int = 200, share: float = 0.5, seed: int = 0):
    rng = np.random.default_rng(seed)
    x = rng.normal(size=(n, 4))
    y = np.zeros(n)
    y[: int(n * share)] = 1.0
    return x, y


def test_the_score_is_the_probability_of_the_positive_class(fake):
    x, y = _data()
    clf = TabularFoundationClassifier(random_state=3).fit(x, y)

    assert clf.classes_.tolist() == [0.0, 1.0]
    np.testing.assert_allclose(
        _score_column(clf, x), 1 / (1 + np.exp(-x[:, 0])), rtol=1e-6
    )
    assert clf.predict(x).tolist() == (x[:, 0] > 0).astype(float).tolist()
    assert fake.loads == [("KumoTabular", "large", "auto")]


def test_scoring_runs_in_batches_and_keeps_the_row_order(fake):
    x, y = _data(25)
    clf = TabularFoundationClassifier(predict_batch_rows=10).fit(x, y)
    whole = TabularFoundationClassifier().fit(x, y).predict_proba(x)
    fake.batches.clear()

    np.testing.assert_array_equal(clf.predict_proba(x), whole)
    assert fake.batches == [10, 10, 5]
    assert clf.predict_proba(x[:0]).shape == (0, 2)


def test_a_large_train_matrix_is_sampled_with_its_class_proportions(fake):
    x, y = _data(1000, share=0.1)
    kw: dict[str, Any] = {"max_context_rows": 100, "random_state": 7}
    clf = TabularFoundationClassifier(**kw).fit(x, y)

    assert clf.context_x_.shape == (100, 4)
    assert clf.context_y_.sum() == 10
    again = TabularFoundationClassifier(**kw).fit(x, y)
    np.testing.assert_array_equal(clf.context_x_, again.context_x_)


def test_a_rare_class_keeps_at_least_one_context_row(fake):
    x, y = _data(1000, share=0.001)
    clf = TabularFoundationClassifier(max_context_rows=50).fit(x, y)
    assert len(clf.context_y_) == 50
    assert clf.context_y_.sum() == 1


def test_every_row_is_context_below_the_cap_or_without_one(fake):
    x, y = _data(50)
    for cap in (50, None):
        clf = TabularFoundationClassifier(max_context_rows=cap).fit(x, y)
        assert len(clf.context_y_) == 50


def test_the_stored_model_holds_the_context_and_reloads_the_network(fake):
    x, y = _data()
    clf = TabularFoundationClassifier(random_state=5).fit(x, y)
    expected = clf.predict_proba(x)
    buffer = io.BytesIO()
    joblib.dump(clf, buffer)
    fake.loads.clear()

    buffer.seek(0)
    loaded = joblib.load(buffer)
    assert "_network" not in vars(loaded)
    assert fake.loads == []
    np.testing.assert_array_equal(loaded.predict_proba(x), expected)
    loaded.predict_proba(x)
    assert fake.loads == [("KumoTabular", "large", "auto")]
    assert loaded._network.context[3] == 5
    assert hasattr(clf, "_network")  # storing a model leaves the live one usable


@pytest.mark.parametrize("labels", [[0, 1, 2], [1, 1, 1]])
def test_a_label_that_is_not_binary_is_refused(fake, labels):
    with pytest.raises(ValueError, match="is binary"):
        TabularFoundationClassifier().fit(np.zeros((3, 2)), labels)


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"model": "TabFM"}, "unknown foundation model"),
        ({"size": "huge"}, "has no size 'huge'"),
        ({"model": "TabICLv2", "size": "large"}, "leave size unset"),
        ({"max_context_rows": 1}, "at least 2"),
    ],
)
def test_wrong_parameters_are_refused(fake, params, message):
    x, y = _data(10)
    with pytest.raises(ValueError, match=message):
        TabularFoundationClassifier(**params).fit(x, y)


def test_a_different_number_of_columns_is_refused(fake):
    x, y = _data(10)
    clf = TabularFoundationClassifier().fit(x, y)
    with pytest.raises(ValueError, match="fitted on 4"):
        clf.predict_proba(x[:, :3])


def test_the_library_version_enters_the_model_identity(monkeypatch):
    monkeypatch.setattr(importlib.metadata, "version", lambda name: f"{name}-v")
    assert _declared_engine_versions(CLASS_PATH) == {
        "structured-data-models": "structured-data-models-v"
    }
    assert _declared_engine_versions("sklearn.tree.DecisionTreeClassifier") == {}


def test_a_missing_library_names_the_extra(monkeypatch):
    def missing(name):
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", missing)
    with pytest.raises(ImportError, match="structured-data-models"):
        _declared_engine_versions(CLASS_PATH)


@pytest.mark.parametrize("device", ["cpu", "mps", "cuda"])
@pytest.mark.parametrize(
    ("model", "size"), [("KumoTabular", "small"), ("TabICLv2", None)]
)
def test_the_real_library_accepts_the_calls_and_names_its_classes(model, size, device):
    """Untrained weights: the values mean nothing, the contract does. The library's
    column order depends on the device (1, 0 on the CPU and 0, 1 on MPS), so only a read by
    name is right on both."""
    pytest.importorskip("sdm")
    import torch  # pyright: ignore[reportMissingImports]

    available = {
        "cpu": True,
        "mps": torch.backends.mps.is_available(),
        "cuda": torch.cuda.is_available(),
    }
    if not available[device]:
        pytest.skip(f"no {device} device here")
    rng = np.random.default_rng(0)
    x = rng.normal(size=(60, 5)).astype(np.float32)
    x[::7, 3] = np.nan
    y = np.array([1, 0] * 20)
    torch.manual_seed(0)
    network = _SdmNetwork(model, size, device, pretrained=False)
    network.fit(x[:40], y, n_estimators=2, seed=1)

    proba = network.predict_proba(x[40:])
    assert proba.shape == (20, 2)
    np.testing.assert_allclose(proba.sum(axis=1), 1.0, atol=1e-5)
    raw = network._model.predict(network._table(x[40:])).to_pandas()
    assert set(raw.columns) == {"0", "1"}
    np.testing.assert_allclose(proba[:, 1], raw["1"], atol=1e-6)
    parts = [network.predict_proba(x[40:47]), network.predict_proba(x[47:])]
    np.testing.assert_allclose(np.concatenate(parts), proba, atol=1e-5)
