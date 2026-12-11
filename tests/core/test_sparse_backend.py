"""Tests for the ``sparse_zarr`` storage backend and ``SparseParts`` (ADR-057, #2521)."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
import zarr

from scistudio.core.storage.backend_router import get_router
from scistudio.core.storage.errors import StorageMissingError, StorageReferenceInvalidError
from scistudio.core.storage.ref import StorageReference
from scistudio.core.storage.sparse_backend import (
    SparseParts,
    SparseZarrBackend,
    as_sparse_parts,
    select_parts,
)
from scistudio.core.types.sparse import SparseMatrix


def _dense(seed: int = 0, shape: tuple[int, int] = (37, 23), density: float = 0.15) -> np.ndarray:
    rng = np.random.default_rng(seed)
    values = rng.integers(1, 9, size=shape).astype(np.float32)
    return np.where(rng.random(shape) < density, values, 0).astype(np.float32)


def _write(tmp_path: Path, data: object, name: str = "m.sparse.zarr", **metadata: object) -> StorageReference:
    ref = StorageReference(backend="sparse_zarr", path=str(tmp_path / name), metadata=dict(metadata))
    return SparseZarrBackend().write(data, ref)


class TestSparseParts:
    def test_dense_round_trip_both_formats(self) -> None:
        dense = _dense()
        for fmt in ("csr", "csc"):
            parts = as_sparse_parts(dense, fmt)
            assert parts.format == fmt
            assert parts.nnz == int(np.count_nonzero(dense))
            np.testing.assert_array_equal(parts.to_dense(), dense)

    def test_asformat_converts_and_round_trips(self) -> None:
        dense = _dense(seed=1)
        csr = as_sparse_parts(dense, "csr")
        csc = csr.asformat("csc")
        assert csc.format == "csc"
        assert csc.indptr.shape[0] == dense.shape[1] + 1
        np.testing.assert_array_equal(csc.to_dense(), dense)
        np.testing.assert_array_equal(csc.asformat("csr").to_dense(), dense)
        assert csr.asformat("csr") is csr

    def test_asformat_widens_narrow_index_dtype(self) -> None:
        # One entry in row 256 of a 300-row CSR matrix with uint8 column indices:
        # as CSC its index is the row number 256, which uint8 cannot hold.
        indptr = np.concatenate([np.zeros(257, dtype=np.int64), np.ones(44, dtype=np.int64)])
        parts = SparseParts(
            format="csr",
            shape=(300, 2),
            data=np.array([7.0]),
            indices=np.array([1], dtype=np.uint8),
            indptr=indptr,
        )
        csc = parts.asformat("csc")
        assert csc.indices.tolist() == [256]
        np.testing.assert_array_equal(csc.to_dense(), parts.to_dense())

    def test_duplicates_are_summed_when_densified(self) -> None:
        parts = SparseParts(
            format="csr",
            shape=(1, 2),
            data=np.array([1.0, 2.0]),
            indices=np.array([1, 1]),
            indptr=np.array([0, 2]),
        )
        assert parts.to_dense().tolist() == [[0.0, 3.0]]

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"format": "coo"}, "format"),
            ({"indptr": np.array([0, 1])}, "indptr must have"),
            ({"indices": np.array([0, 5])}, "indices must lie"),
            ({"indices": np.array([0.0, 1.0])}, "integers"),
            ({"indptr": np.array([0, 2, 1])}, "non-decreasing"),
        ],
    )
    def test_invalid_parts_are_rejected(self, kwargs: dict[str, object], message: str) -> None:
        base: dict[str, object] = {
            "format": "csr",
            "shape": (2, 3),
            "data": np.array([1.0, 2.0]),
            "indices": np.array([0, 2]),
            "indptr": np.array([0, 1, 2]),
        }
        with pytest.raises(ValueError, match=message):
            SparseParts(**{**base, **kwargs})  # type: ignore[arg-type]

    def test_rejects_non_matrix_inputs(self) -> None:
        with pytest.raises(TypeError):
            as_sparse_parts(object())
        with pytest.raises(ValueError, match="2-D"):
            as_sparse_parts(np.zeros(3))

    def test_select_parts_in_memory(self) -> None:
        dense = _dense(seed=2)
        for fmt in ("csr", "csc"):
            parts = as_sparse_parts(dense, fmt)
            got = select_parts(parts, slice(3, 20), slice(4, 11))
            np.testing.assert_array_equal(got.to_dense(), dense[3:20, 4:11])

    def test_scipy_input_keeps_its_layout(self) -> None:
        sp = pytest.importorskip("scipy.sparse")
        dense = _dense(seed=3)
        parts = as_sparse_parts(sp.csc_matrix(dense))
        assert parts.format == "csc"
        np.testing.assert_array_equal(parts.to_dense(), dense)
        assert as_sparse_parts(sp.coo_matrix(dense)).format == "csr"


class TestSparseZarrBackend:
    @pytest.mark.parametrize("fmt", ["csr", "csc"])
    def test_round_trip_and_on_disk_encoding(self, tmp_path: Path, fmt: str) -> None:
        dense = _dense()
        ref = _write(tmp_path, as_sparse_parts(dense, fmt), axes=["obs", "var"])

        assert ref.backend == "sparse_zarr"
        assert ref.metadata["nnz"] == int(np.count_nonzero(dense))
        assert ref.metadata["sparse_format"] == fmt
        group = zarr.open_group(ref.path, mode="r")
        assert group.attrs["encoding-type"] == f"{fmt}_matrix"
        assert group.attrs["encoding-version"] == "0.1.0"
        assert group.attrs["shape"] == list(dense.shape)
        assert group.attrs["axes"] == ["obs", "var"]
        assert group["indptr"].dtype == np.int64

        np.testing.assert_array_equal(SparseZarrBackend().read(ref).to_dense(), dense)

    @pytest.mark.parametrize("fmt", ["csr", "csc"])
    def test_slice_on_both_axes(self, tmp_path: Path, fmt: str) -> None:
        dense = _dense(seed=4)
        ref = _write(tmp_path, as_sparse_parts(dense, fmt))
        backend = SparseZarrBackend()

        np.testing.assert_array_equal(backend.slice(ref, slice(5, 17)).to_dense(), dense[5:17])
        np.testing.assert_array_equal(backend.slice(ref, None, slice(2, 9)).to_dense(), dense[:, 2:9])
        np.testing.assert_array_equal(backend.slice(ref, slice(-10, None), slice(3, 20)).to_dense(), dense[-10:, 3:20])
        assert backend.slice(ref, slice(8, 8)).shape == (0, dense.shape[1])

    def test_slice_rejects_unsupported_selections(self, tmp_path: Path) -> None:
        ref = _write(tmp_path, _dense())
        backend = SparseZarrBackend()
        with pytest.raises(ValueError, match="step 1"):
            backend.slice(ref, slice(0, 10, 2))
        with pytest.raises(ValueError, match="must be a slice"):
            backend.slice(ref, 3)
        with pytest.raises(ValueError, match="two axes"):
            backend.slice(ref, None, None, None)

    def test_major_axis_slice_reads_only_its_range(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        dense = _dense(shape=(200, 10), density=0.5)
        ref = _write(tmp_path, dense)
        read_ranges: list[slice] = []
        real_open_group = zarr.open_group

        class _Recorder:
            def __init__(self, arr: object) -> None:
                self._arr = arr

            def __getitem__(self, key: slice) -> object:
                read_ranges.append(key)
                return self._arr[key]  # type: ignore[index]

        class _Group:
            def __init__(self, group: object) -> None:
                self._group = group
                self.attrs = group.attrs  # type: ignore[attr-defined]

            def __contains__(self, name: str) -> bool:
                return name in self._group  # type: ignore[operator]

            def __getitem__(self, name: str) -> object:
                return _Recorder(self._group[name])  # type: ignore[index]

        monkeypatch.setattr(zarr, "open_group", lambda *a, **k: _Group(real_open_group(*a, **k)))
        SparseZarrBackend().slice(ref, slice(100, 110))

        lo, hi = int(np.count_nonzero(dense[:100])), int(np.count_nonzero(dense[:110]))
        assert slice(100, 111) in read_ranges
        assert read_ranges.count(slice(lo, hi)) == 2

    @pytest.mark.parametrize("fmt", ["csr", "csc"])
    def test_iter_chunks_along_major_axis(self, tmp_path: Path, fmt: str) -> None:
        dense = _dense(seed=5)
        ref = _write(tmp_path, as_sparse_parts(dense, fmt))
        chunks = list(SparseZarrBackend().iter_chunks(ref, 6))
        axis = 0 if fmt == "csr" else 1
        assert len(chunks) == -(-dense.shape[axis] // 6)
        np.testing.assert_array_equal(np.concatenate([c.to_dense() for c in chunks], axis=axis), dense)
        with pytest.raises(ValueError):
            list(SparseZarrBackend().iter_chunks(ref, 0))

    def test_empty_and_all_zero_matrices(self, tmp_path: Path) -> None:
        backend = SparseZarrBackend()
        zero = backend.read(_write(tmp_path, np.zeros((4, 3)), "zero.sparse.zarr"))
        assert zero.nnz == 0
        assert zero.to_dense().shape == (4, 3)
        empty = backend.read(_write(tmp_path, np.zeros((0, 5)), "empty.sparse.zarr"))
        assert empty.shape == (0, 5)

    def test_get_metadata_reports_sparse_size(self, tmp_path: Path) -> None:
        dense = _dense()
        ref = _write(tmp_path, dense, axes=["cells", "genes"])
        meta = SparseZarrBackend().get_metadata(ref)
        parts = as_sparse_parts(dense)
        assert meta["shape"] == list(dense.shape)
        assert meta["nnz"] == parts.nnz
        assert meta["dtype"] == "float32"
        assert meta["sparse_format"] == "csr"
        assert meta["size"] == parts.nbytes
        assert meta["axes"] == ["cells", "genes"]

    def test_write_honours_requested_format(self, tmp_path: Path) -> None:
        ref = _write(tmp_path, _dense(), sparse_format="csc")
        assert SparseZarrBackend().read(ref).format == "csc"

    def test_overwrite_replaces_store(self, tmp_path: Path) -> None:
        _write(tmp_path, np.eye(3))
        ref = _write(tmp_path, np.zeros((2, 2)))
        assert SparseZarrBackend().read(ref).shape == (2, 2)

    def test_missing_and_invalid_stores(self, tmp_path: Path) -> None:
        backend = SparseZarrBackend()
        with pytest.raises(StorageMissingError):
            backend.read(StorageReference(backend="sparse_zarr", path=str(tmp_path / "nope")))
        dense_store = tmp_path / "dense.zarr"
        zarr.open_group(str(dense_store), mode="w")
        with pytest.raises(StorageReferenceInvalidError):
            backend.read(StorageReference(backend="sparse_zarr", path=str(dense_store)))

    def test_write_from_memory(self, tmp_path: Path) -> None:
        ref = SparseZarrBackend().write_from_memory(np.eye(2), str(tmp_path / "w.sparse.zarr"))
        assert ref.backend == "sparse_zarr"
        assert SparseZarrBackend().read(ref).nnz == 2


def test_router_maps_sparse_matrix_to_sparse_backend() -> None:
    name, backend = get_router().resolve(SparseMatrix)
    assert name == "sparse_zarr"
    assert isinstance(backend, SparseZarrBackend)
    assert get_router().extension_for(SparseMatrix) == ".sparse.zarr"
