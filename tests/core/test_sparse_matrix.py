"""Tests for the core ``SparseMatrix`` data type (ADR-057, #2521)."""

from __future__ import annotations

from pathlib import Path
from typing import ClassVar

import numpy as np
import pytest
from pydantic import BaseModel

from scistudio.blocks.base.block import Block
from scistudio.core.storage import flush_context
from scistudio.core.storage.sparse_backend import SparseParts, SparseZarrBackend, as_sparse_parts
from scistudio.core.types import Array, CompositeData, DataObject, SparseMatrix, TypeSignature
from scistudio.core.types.registry import TypeRegistry
from scistudio.core.types.serialization import _reconstruct_one, _serialise_one


def _dense(seed: int = 0, shape: tuple[int, int] = (30, 20)) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return np.where(rng.random(shape) < 0.2, rng.integers(1, 5, size=shape), 0).astype(np.float32)


@pytest.fixture
def output_dir(tmp_path: Path) -> object:
    flush_context.set_output_dir(str(tmp_path))
    yield tmp_path
    flush_context.clear()


def _persisted(dense: np.ndarray, fmt: str = "csr") -> SparseMatrix:
    matrix = SparseMatrix(axes=["obs", "var"], data=dense, format=fmt)
    Block._auto_flush(matrix)
    assert matrix.storage_ref is not None
    return matrix


class TestConstruction:
    def test_from_dense_infers_fields(self) -> None:
        dense = _dense()
        m = SparseMatrix(axes=["obs", "var"], data=dense)
        assert m.shape == dense.shape
        assert m.format == "csr"
        assert m.nnz == int(np.count_nonzero(dense))
        assert np.dtype(m.dtype) == np.float32
        assert m.ndim == 2
        assert m.density == pytest.approx(m.nnz / dense.size)
        np.testing.assert_array_equal(m.to_dense(), dense)

    def test_format_converts_input(self) -> None:
        parts = as_sparse_parts(_dense(), "csr")
        m = SparseMatrix(axes=["obs", "var"], data=parts, format="csc")
        assert m.format == "csc"
        assert m.to_memory().format == "csc"

    def test_from_scipy_keeps_layout(self) -> None:
        sp = pytest.importorskip("scipy.sparse")
        dense = _dense()
        m = SparseMatrix(axes=["obs", "var"], data=sp.csc_matrix(dense))
        assert m.format == "csc"
        np.testing.assert_array_equal(m.to_dense(), dense)

    def test_metadata_only_matrix(self) -> None:
        m = SparseMatrix(axes=["cells", "genes"], shape=(10, 4), dtype="int32", nnz=7)
        assert (m.shape, m.format, m.nnz) == ((10, 4), "csr", 7)
        assert m.density == pytest.approx(7 / 40)
        with pytest.raises(ValueError, match="no storage reference"):
            m.to_memory()

    @pytest.mark.parametrize("axes", [["obs"], ["obs", "obs"], ["a", "b", "c"]])
    def test_axes_must_be_two_distinct_names(self, axes: list[str]) -> None:
        with pytest.raises(ValueError, match="two distinct"):
            SparseMatrix(axes=axes)

    def test_rejects_unknown_format_and_mismatched_shape(self) -> None:
        with pytest.raises(ValueError, match="format"):
            SparseMatrix(axes=["obs", "var"], format="coo")
        with pytest.raises(ValueError, match="does not match"):
            SparseMatrix(axes=["obs", "var"], shape=(2, 2), data=np.eye(3))


class TestPortSeparationFromArray:
    def test_is_not_an_array(self) -> None:
        assert not issubclass(SparseMatrix, Array)
        assert issubclass(SparseMatrix, DataObject)
        assert not hasattr(SparseMatrix, "__array__")

    def test_signature_does_not_match_array_ports(self) -> None:
        sig = TypeSignature.from_type(SparseMatrix)
        assert sig.type_chain == ["DataObject", "SparseMatrix"]
        assert not sig.matches(TypeSignature.from_type(Array))
        assert not TypeSignature.from_type(Array).matches(sig)
        assert sig.matches(TypeSignature.from_type(DataObject))

    def test_registered_as_builtin(self) -> None:
        registry = TypeRegistry()
        registry.scan_builtins()
        assert registry.resolve(["DataObject", "SparseMatrix"]) is SparseMatrix


class TestDensify:
    def test_size_guard(self) -> None:
        m = SparseMatrix(axes=["obs", "var"], data=np.eye(100, dtype=np.float64))
        with pytest.raises(ValueError, match="max_bytes"):
            m.to_dense(max_bytes=100 * 100 * 8 - 1)
        assert m.to_dense(max_bytes=100 * 100 * 8).shape == (100, 100)
        assert m.to_dense(max_bytes=None).shape == (100, 100)

    def test_size_guard_applies_when_shape_and_dtype_are_unset(self, output_dir: Path) -> None:
        stored = _persisted(np.eye(100, dtype=np.float64))
        bare = SparseMatrix(axes=["obs", "var"], storage_ref=stored.storage_ref)
        assert bare.shape is None and bare.dtype is None
        with pytest.raises(ValueError, match="max_bytes"):
            bare.to_dense(max_bytes=1000)

    def test_size_guard_runs_before_reading_the_store(self, output_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        stored = _persisted(np.eye(100, dtype=np.float64))

        def _no_read(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("component arrays were read before the size check")

        monkeypatch.setattr(SparseZarrBackend, "read", _no_read)
        with pytest.raises(ValueError, match="max_bytes"):
            stored.to_dense(max_bytes=1000)

    def test_to_scipy(self) -> None:
        sp = pytest.importorskip("scipy.sparse")
        dense = _dense()
        assert isinstance(SparseMatrix(axes=["o", "v"], data=dense).to_scipy(), sp.csr_matrix)
        csc = SparseMatrix(axes=["o", "v"], data=dense, format="csc").to_scipy()
        assert isinstance(csc, sp.csc_matrix)
        np.testing.assert_array_equal(csc.toarray(), dense)


class TestPersistence:
    @pytest.mark.parametrize("fmt", ["csr", "csc"])
    def test_auto_flush_writes_sparse_store(self, output_dir: Path, fmt: str) -> None:
        dense = _dense()
        m = _persisted(dense, fmt)
        assert m.storage_ref is not None
        assert m.storage_ref.backend == "sparse_zarr"
        assert m.storage_ref.path.endswith(".sparse.zarr")
        assert Path(m.storage_ref.path).parent == output_dir
        loaded = m.to_memory()
        assert isinstance(loaded, SparseParts)
        assert loaded.format == fmt
        np.testing.assert_array_equal(loaded.to_dense(), dense)

    def test_save_records_axes_and_is_idempotent(self, tmp_path: Path) -> None:
        m = SparseMatrix(axes=["cells", "genes"], data=np.eye(3))
        ref = m.save(tmp_path / "m.sparse.zarr")
        assert ref.metadata["axes"] == ["cells", "genes"]
        assert m.save(tmp_path / "other.sparse.zarr") is ref

    def test_worker_serialisation_round_trip(self, output_dir: Path) -> None:
        dense = _dense()
        m = _persisted(dense, "csc")
        back = _reconstruct_one(_serialise_one(m))
        assert isinstance(back, SparseMatrix)
        assert (back.axes, back.shape, back.format, back.nnz) == (m.axes, m.shape, "csc", m.nnz)
        assert back.dtype == "float32"
        np.testing.assert_array_equal(back.to_dense(), dense)

    def test_iter_chunks_yields_sparse_blocks(self, output_dir: Path) -> None:
        dense = _dense()
        chunks = list(_persisted(dense).iter_chunks(8))
        assert all(isinstance(c, SparseParts) for c in chunks)
        np.testing.assert_array_equal(np.concatenate([c.to_dense() for c in chunks]), dense)


class TestSel:
    @pytest.mark.parametrize("fmt", ["csr", "csc"])
    def test_sel_returns_persisted_sub_matrix(self, output_dir: Path, fmt: str) -> None:
        dense = _dense()
        m = _persisted(dense, fmt)
        sub = m.sel(obs=slice(5, 15), var=slice(2, 12))
        assert isinstance(sub, SparseMatrix)
        assert sub.shape == (10, 10)
        assert sub.format == fmt
        assert sub.storage_ref is not None
        assert Path(sub.storage_ref.path).parent == output_dir
        np.testing.assert_array_equal(sub.to_dense(), dense[5:15, 2:12])
        assert sub.framework.object_id != m.framework.object_id

    def test_sel_on_in_memory_matrix_without_flush_context(self) -> None:
        dense = _dense()
        sub = SparseMatrix(axes=["obs", "var"], data=dense).sel(var=slice(0, 3))
        assert sub.storage_ref is not None
        np.testing.assert_array_equal(sub.to_dense(), dense[:, :3])

    def test_sel_rejects_integers_and_unknown_axes(self) -> None:
        m = SparseMatrix(axes=["obs", "var"], data=np.eye(3))
        with pytest.raises(ValueError, match="slices only"):
            m.sel(obs=1)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="Unknown axis"):
            m.sel(z=slice(0, 1))
        with pytest.raises(ValueError, match="backing data"):
            SparseMatrix(axes=["obs", "var"]).sel(obs=slice(0, 1))


class _Info(BaseModel):
    assay: str = "rna"


class _Counts(SparseMatrix):
    Meta: ClassVar[type[BaseModel]] = _Info


def test_with_meta_carries_matrix_fields() -> None:
    m = _Counts(axes=["obs", "var"], data=np.eye(4), meta=_Info())
    changed = m.with_meta(assay="atac")
    assert isinstance(changed, _Counts)
    assert changed.meta.assay == "atac"  # type: ignore[union-attr]
    assert (changed.axes, changed.shape, changed.format, changed.nnz) == (m.axes, m.shape, m.format, m.nnz)
    with pytest.raises(ValueError, match="typed `meta`"):
        SparseMatrix(axes=["obs", "var"]).with_meta(assay="x")


def test_sel_keeps_subclass_and_typed_meta(output_dir: Path) -> None:
    m = _Counts(axes=["obs", "var"], data=np.eye(6), meta=_Info(assay="atac"))
    Block._auto_flush(m)
    sub = m.sel(obs=slice(0, 3))
    assert type(sub) is _Counts
    # The wire payload names the subclass, so a registered subtype is rebuilt
    # with its Meta and the typed metadata travels with it.
    metadata = _serialise_one(sub)["metadata"]
    assert metadata["type_chain"] == ["DataObject", "SparseMatrix", "_Counts"]
    assert metadata["meta"] == {"assay": "atac"}


def test_sparse_matrix_in_composite_slot_round_trips(output_dir: Path) -> None:
    class Bundle(CompositeData):
        expected_slots: ClassVar[dict[str, type | tuple[type, ...]]] = {"X": (SparseMatrix, Array)}

    dense = _dense()
    bundle = Bundle()
    bundle.set("X", SparseMatrix(axes=["obs", "var"], data=dense))
    Block._auto_flush(bundle)
    assert bundle.storage_ref is not None
    assert (Path(bundle.storage_ref.path) / "X" / "data.sparse.zarr").is_dir()
    back = _reconstruct_one(_serialise_one(bundle))
    x = back.get("X")  # type: ignore[attr-defined]
    assert isinstance(x, SparseMatrix)
    np.testing.assert_array_equal(x.to_dense(), dense)
    np.testing.assert_array_equal(bundle.to_memory()["X"].to_dense(), dense)
