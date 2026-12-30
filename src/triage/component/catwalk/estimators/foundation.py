"""Pretrained tabular foundation models as a scikit-learn style classifier (#125).

The models come from NVIDIA's ``structured-data-models`` (``sdm``), the optional ``foundation``
extra. They are not trained on the matrix: ``fit`` keeps labeled rows as *context*, and
``predict_proba`` scores new rows by attending to them. Three consequences shape this module:

* **The context is the model.** A stored estimator holds its context rows and its parameters,
  not a copy of the pretrained weights. The network is loaded again the first time a reloaded
  estimator scores, on whatever device that machine has.
* **Memory grows with the context**, so ``max_context_rows`` caps it with a sample that keeps
  the class proportions, and scoring runs in batches of ``predict_batch_rows``. A row's score
  does not depend on the batch it is in.
* **The class order of the output is not fixed**: the same context gives (1, 0) on the CPU and
  (0, 1) on an Apple GPU. Columns are read by class name.

``sdm``'s version enters the model's identity through ``engine_distributions``.
"""

# Fitted attributes follow the sklearn convention: set in fit(), absent before it.
# pyright: reportUninitializedInstanceVariable=false
from __future__ import annotations

from typing import Any

import numpy as np
from sklearn.base import BaseEstimator, ClassifierMixin
from sklearn.utils.validation import check_is_fitted

from triage.logging import get_logger

logger = get_logger(__name__)

#: model name → its accepted sizes; the first is the default. Empty: the model has one size.
MODELS: dict[str, tuple[str, ...]] = {
    "KumoTabular": ("large", "medium", "small"),
    "TabICLv2": (),
}

#: KumoTabular reads at most this many columns per ensemble member.
KUMO_COLUMNS_PER_MEMBER = 500


class _SdmNetwork:
    """One ``sdm`` classification network with numpy arrays in and out."""

    def __init__(
        self,
        model: str,
        size: str | None,
        device: str,
        *,
        pretrained: bool = True,
    ) -> None:
        try:
            import sdm  # pyright: ignore[reportMissingImports]
            import torch  # pyright: ignore[reportMissingImports]
        except ImportError as exc:
            raise ImportError(
                "TabularFoundationClassifier needs structured-data-models — install"
                + " triage[foundation] (`uv sync --extra foundation`)"
            ) from exc

        if device == "auto":
            if torch.cuda.is_available():
                device = "cuda"
            elif torch.backends.mps.is_available():
                device = "mps"
            else:
                device = "cpu"
        self._sdm: Any = sdm
        self._torch: Any = torch
        self.device = device
        kwargs = {} if size is None else {"size": size}
        self._model: Any = getattr(sdm.models, model)(
            "classification", pretrained=pretrained, device=device, **kwargs
        )
        logger.info(f"Loaded {model} ({size or 'single size'}) on {device}")

    def _table(self, x: np.ndarray) -> Any:
        # float32: MPS has no float64
        tensor = self._torch.from_numpy(np.asarray(x, dtype=np.float32))
        return self._sdm.TableTensor.from_tensor(
            tensor.to(self.device), columns=[f"f{i}" for i in range(x.shape[1])]
        )

    def _autocast(self) -> Any:
        return self._torch.amp.autocast(
            self.device, self._torch.float16, enabled=self.device == "cuda"
        )

    def fit(self, x: np.ndarray, y: np.ndarray, n_estimators: int, seed: int) -> None:
        """Encode the context rows; ``y`` holds the class codes 0 and 1."""
        target = self._sdm.TableTensor.from_tensor(
            self._torch.from_numpy(y.astype(np.int64)[:, None]).to(self.device),
            columns=["target"],
        )
        with self._autocast():
            self._model.fit(
                self._table(x),
                target,
                num_estimators=n_estimators,
                # sdm draws on the data's device and rejects a generator from another one
                generator=self._torch.Generator(self.device).manual_seed(seed),
            )

    def predict_proba(self, x: np.ndarray) -> np.ndarray:
        """P(class code 0), P(class code 1) per row."""
        with self._autocast():
            out = self._model.predict(self._table(x))
        return out.to_pandas()[["0", "1"]].to_numpy(dtype=np.float64)


class TabularFoundationClassifier(BaseEstimator, ClassifierMixin):
    """A binary classifier over a pretrained tabular foundation model.

    Args:
        model: ``"KumoTabular"`` or ``"TabICLv2"``.
        size: ``"large"`` (default), ``"medium"`` or ``"small"`` for KumoTabular; TabICLv2 has
            one size and takes none.
        n_estimators: ensemble members, each a different view of the same context.
        max_context_rows: labeled rows kept as context; a larger train matrix is sampled with
            its class proportions kept. ``None`` keeps every row.
        predict_batch_rows: rows scored per forward pass. It changes memory, not scores: on an
            Apple GPU, the large KumoTabular with 2,000 context rows and 198 columns took
            about 59 GB at 10,000 rows per pass and 20 GB at 1,000, at a similar speed.
        device: ``"auto"`` picks CUDA, then MPS (Apple GPUs), then the CPU.
        random_state: seeds the context sample and the ensemble's views.
    """

    #: Distributions whose versions enter the model's identity besides triage-pg (ADR-0016).
    engine_distributions = ("structured-data-models",)

    def __init__(
        self,
        model: str = "KumoTabular",
        size: str | None = None,
        n_estimators: int = 8,
        max_context_rows: int | None = 10_000,
        predict_batch_rows: int = 1_000,
        device: str = "auto",
        random_state: int | None = None,
    ):
        self.model = model
        self.size = size
        self.n_estimators = n_estimators
        self.max_context_rows = max_context_rows
        self.predict_batch_rows = predict_batch_rows
        self.device = device
        self.random_state = random_state

    def _resolved_size(self) -> str | None:
        if self.model not in MODELS:
            raise ValueError(
                f"unknown foundation model {self.model!r} (expected {'|'.join(MODELS)})"
            )
        sizes = MODELS[self.model]
        if self.size is None:
            return sizes[0] if sizes else None
        if self.size not in sizes:
            raise ValueError(
                f"{self.model} has no size {self.size!r}"
                + (f" (expected {'|'.join(sizes)})" if sizes else "; leave size unset")
            )
        return self.size

    def fit(self, X, y):
        size = self._resolved_size()
        x = np.asarray(X, dtype=np.float32)
        labels = np.asarray(y)
        self.classes_ = np.unique(labels)
        if len(self.classes_) != 2:
            raise ValueError(
                "TabularFoundationClassifier is binary: the label has"
                + f" {len(self.classes_)} distinct value(s) in the train matrix"
            )
        self.n_features_in_ = x.shape[1]
        capacity = KUMO_COLUMNS_PER_MEMBER * self.n_estimators
        if self.model == "KumoTabular" and x.shape[1] > capacity:
            logger.warning(
                f"KumoTabular reads {KUMO_COLUMNS_PER_MEMBER} columns per ensemble member:"
                + f" {self.n_estimators} member(s) cannot cover {x.shape[1]} columns"
            )
        codes = (labels == self.classes_[1]).astype(np.int64)
        rows = self._context_rows(codes)
        self.context_x_ = x[rows]
        self.context_y_ = codes[rows]
        self._network = self._load(size)
        return self

    def _context_rows(self, codes: np.ndarray) -> np.ndarray:
        """The rows kept as context, in matrix order, with the class proportions kept."""
        cap = self.max_context_rows
        if cap is None or len(codes) <= cap:
            return np.arange(len(codes))
        if cap < 2:
            raise ValueError(f"max_context_rows must be at least 2, got {cap}")
        rng = np.random.default_rng(self.random_state)
        # at least one row of each class, however rare
        n_pos = int(np.clip(round(cap * codes.mean()), 1, cap - 1))
        kept = [
            rng.choice(np.flatnonzero(codes == code), size=n, replace=False)
            for code, n in ((0, cap - n_pos), (1, n_pos))
        ]
        logger.info(f"Context: {cap} of {len(codes)} labeled rows ({n_pos} positive)")
        return np.sort(np.concatenate(kept))

    def _load(self, size: str | None) -> _SdmNetwork:
        network = _SdmNetwork(self.model, size, self.device)
        network.fit(
            self.context_x_,
            self.context_y_,
            self.n_estimators,
            0 if self.random_state is None else self.random_state,
        )
        return network

    def predict_proba(self, X) -> np.ndarray:
        check_is_fitted(self, "context_x_")
        x = np.asarray(X, dtype=np.float32)
        if x.shape[1] != self.n_features_in_:
            raise ValueError(
                f"X has {x.shape[1]} columns, the model was fitted on {self.n_features_in_}"
            )
        if self.__dict__.get("_network") is None:
            self._network = self._load(self._resolved_size())
        batches = [
            self._network.predict_proba(x[i : i + self.predict_batch_rows])
            for i in range(0, len(x), self.predict_batch_rows)
        ]
        return np.concatenate(batches) if batches else np.empty((0, 2))

    def predict(self, X) -> np.ndarray:
        return self.classes_[(self.predict_proba(X)[:, 1] > 0.5).astype(int)]

    def __getstate__(self) -> dict[str, Any]:
        """The context and the parameters; the network is loaded again when it is needed."""
        state: dict[str, Any] = dict(super().__getstate__())  # pyright: ignore
        state.pop("_network", None)
        return state
