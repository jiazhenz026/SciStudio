"""Zarr storage backend for compressed sparse matrices (CSR / CSC).

A sparse matrix is stored as one Zarr group holding three 1-D arrays —
``data``, ``indices`` and ``indptr`` — with group attributes that follow
AnnData's on-disk sparse encoding (``encoding-type`` ``csr_matrix`` or
``csc_matrix``, ``encoding-version`` ``0.1.0``, ``shape``). Reading a range of
rows from a CSR matrix (or of columns from a CSC matrix) loads only that range.

The in-memory form is :class:`SparseParts`, which needs NumPy only; SciPy is
never imported here.
"""

# Maintainer context: ADR-057, #2521.

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import zarr

from scistudio.core.storage.errors import StorageMissingError, StorageReferenceInvalidError
from scistudio.core.storage.ref import StorageReference
from scistudio.utils.atomic_io import atomic_replace_dir

SPARSE_FORMATS: tuple[str, ...] = ("csr", "csc")
"""The compressed layouts a :class:`SparseParts` can hold."""

_ENCODING_VERSION = "0.1.0"
_COMPONENTS: tuple[str, ...] = ("data", "indices", "indptr")


@dataclass(frozen=True, eq=False)
class SparseParts:
    """The three arrays of a compressed sparse matrix, plus its layout and shape.

    For ``format="csr"`` the *major* axis is axis 0 (rows): ``indptr`` has one
    entry per row plus one, and ``indices`` holds column positions. For
    ``format="csc"`` the roles of rows and columns swap. Entries within a
    major-axis slot are not required to be sorted, and duplicate entries are
    summed when densified, as in SciPy.

    Example:
        >>> import numpy as np
        >>> parts = SparseParts(
        ...     format="csr",
        ...     shape=(2, 3),
        ...     data=np.array([1.0, 2.0]),
        ...     indices=np.array([2, 0]),
        ...     indptr=np.array([0, 1, 2]),
        ... )
        >>> parts.to_dense().tolist()
        [[0.0, 0.0, 1.0], [2.0, 0.0, 0.0]]
    """

    format: str
    """``"csr"`` or ``"csc"``."""
    shape: tuple[int, int]
    """``(n_rows, n_cols)``."""
    data: np.ndarray
    """Stored values, one per stored entry."""
    indices: np.ndarray
    """Minor-axis position of each stored entry."""
    indptr: np.ndarray
    """Offsets into ``data`` / ``indices``; length is the major-axis size plus one."""

    def __post_init__(self) -> None:
        if self.format not in SPARSE_FORMATS:
            raise ValueError(f"Sparse format must be one of {SPARSE_FORMATS}, got {self.format!r}")
        shape = tuple(int(n) for n in self.shape)
        if len(shape) != 2 or any(n < 0 for n in shape):
            raise ValueError(f"Sparse shape must be two non-negative sizes, got {self.shape!r}")
        object.__setattr__(self, "shape", shape)
        data = np.asarray(self.data).reshape(-1)
        indices = np.asarray(self.indices).reshape(-1)
        indptr = np.asarray(self.indptr, dtype=np.int64).reshape(-1)
        if not np.issubdtype(indices.dtype, np.integer):
            raise ValueError(f"Sparse indices must be integers, got dtype {indices.dtype}")
        n_major, n_minor = self._major_minor(shape)
        if indptr.shape[0] != n_major + 1:
            raise ValueError(f"indptr must have {n_major + 1} entries for shape {shape}, got {indptr.shape[0]}")
        if data.shape[0] != indices.shape[0]:
            raise ValueError(f"data and indices lengths differ: {data.shape[0]} != {indices.shape[0]}")
        if int(indptr[0]) != 0 or int(indptr[-1]) != data.shape[0] or np.any(np.diff(indptr) < 0):
            raise ValueError("indptr must start at 0, be non-decreasing, and end at the number of stored entries")
        if indices.shape[0] and (int(indices.min()) < 0 or int(indices.max()) >= n_minor):
            raise ValueError(f"indices must lie in [0, {n_minor}) for shape {shape}")
        object.__setattr__(self, "data", data)
        object.__setattr__(self, "indices", indices)
        object.__setattr__(self, "indptr", indptr)

    def _major_minor(self, shape: tuple[int, ...]) -> tuple[int, int]:
        return (shape[0], shape[1]) if self.format == "csr" else (shape[1], shape[0])

    @property
    def nnz(self) -> int:
        """Number of stored entries (explicit zeros included)."""
        return int(self.data.shape[0])

    @property
    def dtype(self) -> np.dtype[Any]:
        """Element dtype of :attr:`data`."""
        return self.data.dtype

    @property
    def nbytes(self) -> int:
        """Bytes held by the three component arrays."""
        return int(self.data.nbytes + self.indices.nbytes + self.indptr.nbytes)

    def to_dense(self) -> np.ndarray:
        """Return the matrix as a dense NumPy array, summing duplicate entries.

        Returns:
            A ``numpy.ndarray`` of :attr:`shape` and :attr:`dtype`.
        """
        out = np.zeros(self.shape, dtype=self.data.dtype)
        n_major, _ = self._major_minor(self.shape)
        major = np.repeat(np.arange(n_major, dtype=np.int64), np.diff(self.indptr))
        index = (major, self.indices) if self.format == "csr" else (self.indices, major)
        np.add.at(out, index, self.data)
        return out

    def asformat(self, format: str) -> SparseParts:
        """Return the same matrix in *format* (``"csr"`` or ``"csc"``).

        Args:
            format: The target layout.

        Returns:
            ``self`` when already in *format*, otherwise a converted copy whose
            minor-axis indices are sorted within each major-axis slot.
        """
        if format not in SPARSE_FORMATS:
            raise ValueError(f"Sparse format must be one of {SPARSE_FORMATS}, got {format!r}")
        if format == self.format:
            return self
        n_major, n_minor = self._major_minor(self.shape)
        major = np.repeat(np.arange(n_major, dtype=np.int64), np.diff(self.indptr))
        order = np.argsort(self.indices, kind="stable")
        counts = np.bincount(self.indices, minlength=n_minor) if self.nnz else np.zeros(n_minor, dtype=np.int64)
        indptr = np.concatenate([[0], np.cumsum(counts)]).astype(np.int64)
        return SparseParts(
            format=format,
            shape=self.shape,
            data=self.data[order],
            # The new indices are old major positions, which can exceed the
            # range of a narrow input index dtype (e.g. uint8 with 300 rows).
            indices=major[order].astype(_index_dtype(n_major), copy=False),
            indptr=indptr,
        )


def _index_dtype(size: int) -> np.dtype[Any]:
    """Return int32 when every index below *size* fits in it, otherwise int64."""
    return np.dtype(np.int32) if size <= np.iinfo(np.int32).max else np.dtype(np.int64)


def as_sparse_parts(obj: Any, format: str | None = None) -> SparseParts:
    """Convert *obj* to :class:`SparseParts`.

    Accepts a :class:`SparseParts`, any SciPy sparse matrix or array (detected
    by its ``tocsr`` / ``tocsc`` methods, so SciPy is not imported here), or a
    dense two-dimensional array-like.

    Args:
        obj: The matrix to convert.
        format: Target layout. ``None`` keeps a CSR/CSC input's own layout and
            uses ``"csr"`` for anything else.

    Returns:
        The matrix as :class:`SparseParts`.

    Raises:
        TypeError: If *obj* is not a recognised matrix.
        ValueError: If *format* is unknown or a dense input is not 2-D.
    """
    if format is not None and format not in SPARSE_FORMATS:
        raise ValueError(f"Sparse format must be one of {SPARSE_FORMATS}, got {format!r}")
    if isinstance(obj, SparseParts):
        return obj.asformat(format or obj.format)
    if hasattr(obj, "tocsr") and hasattr(obj, "tocsc") and hasattr(obj, "shape"):
        own = getattr(obj, "format", None)
        target = format or (own if own in SPARSE_FORMATS else "csr")
        converted = obj.tocsr() if target == "csr" else obj.tocsc()
        return SparseParts(
            format=target,
            shape=tuple(converted.shape),  # type: ignore[arg-type]
            data=np.asarray(converted.data),
            indices=np.asarray(converted.indices),
            indptr=np.asarray(converted.indptr),
        )
    if isinstance(obj, np.ndarray) or hasattr(obj, "__array__") or isinstance(obj, list):
        dense = np.asarray(obj)
        if dense.ndim != 2:
            raise ValueError(f"A dense input to a sparse matrix must be 2-D, got {dense.ndim}-D")
        rows, cols = np.nonzero(dense)
        counts = np.bincount(rows, minlength=dense.shape[0]) if rows.size else np.zeros(dense.shape[0], np.int64)
        csr = SparseParts(
            format="csr",
            shape=dense.shape,  # type: ignore[arg-type]
            data=dense[rows, cols],
            indices=cols.astype(np.int64),
            indptr=np.concatenate([[0], np.cumsum(counts)]),
        )
        return csr.asformat(format or "csr")
    raise TypeError(
        f"Cannot build a sparse matrix from {type(obj).__name__}; "
        "pass SparseParts, a SciPy sparse matrix, or a dense 2-D array"
    )


def _normalise_range(sel: slice | None, size: int, axis: int) -> tuple[int, int]:
    if sel is None:
        return 0, size
    if not isinstance(sel, slice):
        raise ValueError(f"Sparse selection on axis {axis} must be a slice, got {type(sel).__name__}")
    start, stop, step = sel.indices(size)
    if step != 1:
        raise ValueError(f"Sparse selection on axis {axis} supports step 1 only, got {step}")
    return start, max(start, stop)


def _select(
    fmt: str,
    shape: tuple[int, int],
    read_major: Any,
    rows: slice | None,
    cols: slice | None,
) -> SparseParts:
    """Select ``[rows, cols]`` using *read_major(start, stop)* for the major-axis read.

    *read_major* returns ``(data, indices, indptr)`` for the major range
    ``[start, stop)``, with ``indptr`` rebased to start at zero.
    """
    row_range = _normalise_range(rows, shape[0], 0)
    col_range = _normalise_range(cols, shape[1], 1)
    major_range, minor_range = (row_range, col_range) if fmt == "csr" else (col_range, row_range)
    n_minor = shape[1] if fmt == "csr" else shape[0]
    data, indices, indptr = read_major(*major_range)
    n_major = major_range[1] - major_range[0]
    lo, hi = minor_range
    if (lo, hi) != (0, n_minor):
        keep = (indices >= lo) & (indices < hi)
        major = np.repeat(np.arange(n_major, dtype=np.int64), np.diff(indptr))
        counts = np.bincount(major[keep], minlength=n_major) if n_major else np.zeros(0, np.int64)
        data = data[keep]
        indices = indices[keep] - lo
        indptr = np.concatenate([[0], np.cumsum(counts)])
    new_shape = (row_range[1] - row_range[0], col_range[1] - col_range[0])
    return SparseParts(format=fmt, shape=new_shape, data=data, indices=indices, indptr=indptr)


def select_parts(parts: SparseParts, rows: slice | None = None, cols: slice | None = None) -> SparseParts:
    """Return the sub-matrix ``parts[rows, cols]`` of an in-memory matrix.

    Args:
        parts: The matrix to select from.
        rows: Row range (step 1), or ``None`` for all rows.
        cols: Column range (step 1), or ``None`` for all columns.

    Returns:
        The selection as :class:`SparseParts` in the same layout.
    """

    def read_major(start: int, stop: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        lo, hi = int(parts.indptr[start]), int(parts.indptr[stop])
        return parts.data[lo:hi], parts.indices[lo:hi], parts.indptr[start : stop + 1] - lo

    return _select(parts.format, parts.shape, read_major, rows, cols)


class SparseZarrBackend:
    """Storage backend for :class:`SparseParts`, as a Zarr group.

    The router selects this backend for ``SparseMatrix``, so you rarely
    construct it directly. Writes are atomic, like :class:`ZarrBackend`.

    Example:
        >>> import os, tempfile
        >>> import numpy as np
        >>> backend = SparseZarrBackend()
        >>> path = os.path.join(tempfile.mkdtemp(), "m.sparse.zarr")
        >>> ref = backend.write(np.eye(3), StorageReference(backend="sparse_zarr", path=path))
        >>> backend.read(ref).nnz
        3
    """

    def _open(self, ref: StorageReference, operation: str) -> tuple[Any, str, tuple[int, int]]:
        if not Path(ref.path).exists():
            raise StorageMissingError(ref, operation=operation, detail="sparse store does not exist")
        try:
            group = zarr.open_group(ref.path, mode="r")
            encoding = group.attrs.get("encoding-type")
            shape_raw = group.attrs.get("shape")
            missing = [name for name in _COMPONENTS if name not in group]
        except Exception as exc:
            raise StorageReferenceInvalidError(
                ref, reason="corrupt_or_unreadable", operation=operation, detail=str(exc)
            ) from exc
        if encoding not in ("csr_matrix", "csc_matrix") or not isinstance(shape_raw, list) or missing:
            raise StorageReferenceInvalidError(
                ref,
                reason="corrupt_or_unreadable",
                operation=operation,
                detail=f"not a sparse store (encoding-type={encoding!r}, missing={missing})",
            )
        shape = (int(shape_raw[0]), int(shape_raw[1]))
        return group, str(encoding)[:3], shape

    @staticmethod
    def _major_reader(group: Any) -> Any:
        def read_major(start: int, stop: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
            indptr = np.asarray(group["indptr"][start : stop + 1], dtype=np.int64)
            lo, hi = int(indptr[0]), int(indptr[-1])
            return np.asarray(group["data"][lo:hi]), np.asarray(group["indices"][lo:hi]), indptr - lo

        return read_major

    def read(self, ref: StorageReference) -> SparseParts:
        """Read the whole matrix at *ref*.

        Args:
            ref: Pointer to the stored sparse group.

        Returns:
            The matrix as :class:`SparseParts`.

        Raises:
            StorageMissingError: When the store does not exist.
            StorageReferenceInvalidError: When the store is not a readable sparse group.
        """
        return self.slice(ref)

    def write(self, data: Any, ref: StorageReference) -> StorageReference:
        """Write *data* as a sparse group at *ref*, replacing any existing store atomically.

        Args:
            data: Anything :func:`as_sparse_parts` accepts. Its own layout is
                kept, unless ``ref.metadata["sparse_format"]`` names another.
            ref: Where to write. An ``"axes"`` entry in ``ref.metadata`` is
                stored as a group attribute.

        Returns:
            A :class:`StorageReference` whose metadata records ``shape``,
            ``dtype``, ``nnz`` and ``sparse_format``.
        """
        metadata = dict(ref.metadata) if ref.metadata else {}
        parts = as_sparse_parts(data, metadata.get("sparse_format"))
        with atomic_replace_dir(Path(ref.path)) as staging:
            group = zarr.open_group(str(staging), mode="w")
            for name in _COMPONENTS:
                values = getattr(parts, name)
                arr = group.create_array(name, shape=values.shape, dtype=values.dtype)
                if values.shape[0]:
                    arr[:] = values
            attrs: dict[str, Any] = {
                "encoding-type": f"{parts.format}_matrix",
                "encoding-version": _ENCODING_VERSION,
                "shape": list(parts.shape),
            }
            if "axes" in metadata:
                attrs["axes"] = list(metadata["axes"])
            group.attrs.update(attrs)

        metadata.update(
            {
                "shape": list(parts.shape),
                "dtype": str(parts.dtype),
                "nnz": parts.nnz,
                "sparse_format": parts.format,
            }
        )
        return StorageReference(backend="sparse_zarr", path=ref.path, format=ref.format, metadata=metadata)

    def slice(self, ref: StorageReference, *args: Any) -> SparseParts:
        """Read the sub-matrix ``[rows, cols]`` without loading the whole store.

        Only the requested major-axis range (rows for CSR, columns for CSC) is
        read from disk; a minor-axis range is filtered after that read.

        Args:
            ref: Pointer to the stored sparse group.
            *args: Up to two ``slice`` objects (step 1), for rows then columns.
                A missing or ``None`` argument selects the whole axis.

        Returns:
            The selection as :class:`SparseParts`.

        Raises:
            ValueError: For more than two arguments, a non-slice, or a step other than 1.
            StorageMissingError: When the store does not exist.
            StorageReferenceInvalidError: When the store is not a readable sparse group.
        """
        if len(args) > 2:
            raise ValueError(f"A sparse matrix has two axes; got {len(args)} selections")
        rows = args[0] if len(args) > 0 else None
        cols = args[1] if len(args) > 1 else None
        group, fmt, shape = self._open(ref, "slice")
        try:
            return _select(fmt, shape, self._major_reader(group), rows, cols)
        except ValueError:
            raise
        except Exception as exc:
            raise StorageReferenceInvalidError(
                ref, reason="corrupt_or_unreadable", operation="slice", detail=str(exc)
            ) from exc

    def iter_chunks(self, ref: StorageReference, chunk_size: int) -> Iterator[SparseParts]:
        """Yield the matrix in blocks along its major axis.

        Args:
            ref: Pointer to the stored sparse group.
            chunk_size: Rows (CSR) or columns (CSC) per block.

        Yields:
            Each block as :class:`SparseParts`.
        """
        if chunk_size < 1:
            raise ValueError(f"chunk_size must be at least 1, got {chunk_size}")
        group, fmt, shape = self._open(ref, "iter_chunks")
        reader = self._major_reader(group)
        n_major = shape[0] if fmt == "csr" else shape[1]
        for start in range(0, n_major, chunk_size):
            major = slice(start, min(start + chunk_size, n_major))
            rows, cols = (major, None) if fmt == "csr" else (None, major)
            yield _select(fmt, shape, reader, rows, cols)

    def write_from_memory(self, data: Any, path: str) -> StorageReference:
        """Write in-memory sparse data to a new store at *path*.

        Args:
            data: Anything :func:`as_sparse_parts` accepts.
            path: Target directory for the Zarr group.

        Returns:
            A :class:`StorageReference` pointing at the new store.
        """
        return self.write(data, StorageReference(backend="sparse_zarr", path=path))

    def get_metadata(self, ref: StorageReference) -> dict[str, Any]:
        """Return the stored matrix's metadata without reading its values.

        Args:
            ref: Pointer to the stored sparse group.

        Returns:
            A dict with ``shape``, ``dtype``, ``nnz``, ``sparse_format``,
            ``size`` (bytes of the three component arrays), and ``axes`` when
            the store records them.
        """
        group, fmt, shape = self._open(ref, "get_metadata")
        arrays = [group[name] for name in _COMPONENTS]
        meta: dict[str, Any] = {
            "shape": list(shape),
            "dtype": str(arrays[0].dtype),
            "nnz": int(arrays[0].shape[0]),
            "sparse_format": fmt,
            "size": int(sum(arr.nbytes for arr in arrays)),
        }
        axes = group.attrs.get("axes")
        if axes is not None:
            meta["axes"] = list(axes)
        return meta
