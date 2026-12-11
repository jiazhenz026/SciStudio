"""Two-dimensional compressed sparse matrices (:class:`SparseMatrix`).

Use this for matrices that are mostly zeros and too large to hold dense:
single-cell count matrices, peak-by-cell matrices, kNN graphs. It is a sibling
of :class:`~scistudio.core.types.Array`, not a subclass, so a port that accepts
``Array`` never receives sparse data and nothing densifies it by accident. A
block that handles both declares ``accepted_types=[Array, SparseMatrix]``.

The data is stored on disk as a Zarr group in AnnData's sparse encoding and
read lazily. In memory it is a :class:`SparseParts` (NumPy only); call
:meth:`SparseMatrix.to_scipy` for a SciPy matrix.
"""

# Maintainer context: ADR-057, #2521.

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Self

from scistudio.core.storage.sparse_backend import (
    SPARSE_FORMATS,
    SparseParts,
    SparseZarrBackend,
    as_sparse_parts,
    select_parts,
)
from scistudio.core.types.base import DataObject
from scistudio.stability import provisional

DEFAULT_MAX_DENSE_BYTES = 2 * 1024 * 1024 * 1024
"""Largest dense result :meth:`SparseMatrix.to_dense` produces unless told otherwise (2 GiB)."""


@provisional(since="0.3.5")
class SparseMatrix(DataObject):
    """A two-dimensional compressed sparse matrix (CSR or CSC) with named axes.

    ``format="csr"`` stores the matrix row by row, so reading a range of rows
    is cheap; ``"csc"`` stores it column by column. For a cells x genes count
    matrix, CSR makes per-cell access cheap and CSC per-gene access.

    Pass ``data`` as a SciPy sparse matrix, a :class:`SparseParts`, or a dense
    2-D NumPy array. The framework writes it to storage when the block
    finishes; after that, reads go through storage.

    Example:
        >>> import numpy as np
        >>> from scistudio.core.types import SparseMatrix
        >>> m = SparseMatrix(axes=["obs", "var"], data=np.eye(3))
        >>> m.shape, m.nnz, m.format
        ((3, 3), 3, 'csr')
        >>> m.to_dense().tolist()
        [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
    """

    @provisional(since="0.3.5")
    def __init__(
        self,
        *,
        axes: list[str],
        shape: tuple[int, int] | None = None,
        dtype: Any = None,
        format: str | None = None,
        nnz: int | None = None,
        data: Any = None,
        **kwargs: Any,
    ) -> None:
        """Construct a sparse matrix with two named axes.

        Args:
            axes: Exactly two distinct axis names, rows first, e.g. ``["obs", "var"]``.
            shape: ``(n_rows, n_cols)``, or ``None`` to take it from *data*
                (or leave it unknown for a metadata-only matrix).
            dtype: Element dtype, or ``None`` to take it from *data*.
            format: ``"csr"`` or ``"csc"``. ``None`` keeps a CSR/CSC input's
                layout and otherwise uses ``"csr"``; a different value converts
                *data*.
            nnz: Number of stored entries, or ``None`` to take it from *data*.
            data: Optional in-memory matrix: a SciPy sparse matrix or array, a
                :class:`SparseParts`, or a dense 2-D array. Held only until the
                framework writes it to storage.
            **kwargs: The shared :class:`DataObject` slots (``framework``,
                ``meta``, ``user``, ``storage_ref``).

        Raises:
            ValueError: If *axes* is not two distinct names, *format* is
                unknown, or *shape* disagrees with *data*.
        """
        super().__init__(**kwargs)
        axes = list(axes)
        if len(axes) != 2 or len(set(axes)) != 2:
            raise ValueError(f"SparseMatrix needs exactly two distinct axis names, got {axes}")
        if format is not None and format not in SPARSE_FORMATS:
            raise ValueError(f"SparseMatrix format must be one of {SPARSE_FORMATS}, got {format!r}")
        if data is not None:
            parts = as_sparse_parts(data, format)
            if shape is not None and tuple(shape) != parts.shape:
                raise ValueError(f"shape {tuple(shape)} does not match the data's shape {parts.shape}")
            shape, format, nnz = parts.shape, parts.format, parts.nnz
            dtype = parts.dtype if dtype is None else dtype
            self._transient_data = parts
        self.axes: list[str] = axes
        """The two axis names, rows first."""
        self.shape: tuple[int, int] | None = (int(shape[0]), int(shape[1])) if shape is not None else None
        """``(n_rows, n_cols)``, or ``None`` when unknown."""
        self.dtype: Any = dtype
        """Element dtype, or ``None`` when unknown."""
        self.format: str = format or "csr"
        """``"csr"`` (row-major) or ``"csc"`` (column-major)."""
        self.nnz: int | None = int(nnz) if nnz is not None else None
        """Number of stored entries, or ``None`` when unknown."""

    @property
    @provisional(since="0.3.5")
    def ndim(self) -> int:
        """Always ``2``.

        Returns:
            The number of axes.
        """
        return 2

    @property
    @provisional(since="0.3.5")
    def density(self) -> float | None:
        """Fraction of positions that hold a stored entry, or ``None`` when unknown.

        Returns:
            ``nnz / (n_rows * n_cols)``; ``0.0`` for an empty shape.
        """
        if self.nnz is None or self.shape is None:
            return None
        total = self.shape[0] * self.shape[1]
        return self.nnz / total if total else 0.0

    @provisional(since="0.3.5")
    def to_memory(self) -> SparseParts:
        """Load the whole matrix and return it as :class:`SparseParts`.

        Reads from storage when the matrix is persisted; otherwise returns the
        in-memory data it was constructed with.

        Returns:
            The matrix as :class:`SparseParts`.

        Raises:
            ValueError: If there is neither a storage reference nor in-memory data.
        """
        if self._storage_ref is not None:
            parts: SparseParts = super().to_memory()
            return parts
        if self._transient_data is not None:
            transient: SparseParts = self._transient_data
            return transient
        raise ValueError("Cannot load data: no storage reference set.")

    @provisional(since="0.3.5")
    def to_scipy(self) -> Any:
        """Return the matrix as a SciPy ``csr_matrix`` or ``csc_matrix``.

        SciPy is imported only here; it is not a SciStudio core dependency.

        Returns:
            A ``scipy.sparse.csr_matrix`` (CSR) or ``csc_matrix`` (CSC).

        Raises:
            ImportError: If SciPy is not installed.
        """
        try:
            import scipy.sparse as sp
        except ImportError as exc:  # pragma: no cover - depends on the environment
            raise ImportError("SparseMatrix.to_scipy() needs SciPy. Install it with `pip install scipy`.") from exc
        parts = self.to_memory()
        build = sp.csr_matrix if parts.format == "csr" else sp.csc_matrix
        return build((parts.data, parts.indices, parts.indptr), shape=parts.shape)

    @provisional(since="0.3.5")
    def to_dense(self, *, max_bytes: int | None = DEFAULT_MAX_DENSE_BYTES) -> Any:
        """Return the matrix as a dense NumPy array.

        Densifying an omics-scale matrix can need hundreds of gigabytes, so the
        size of the result is checked first.

        Args:
            max_bytes: Refuse when the dense result would exceed this many
                bytes. ``None`` disables the check.

        Returns:
            A ``numpy.ndarray`` of :attr:`shape`.

        Raises:
            ValueError: If the dense result would exceed *max_bytes*.
        """
        import numpy as np

        if max_bytes is not None:
            shape, dtype = self._source_shape_dtype()
            needed = math.prod(shape) * np.dtype(dtype).itemsize
            if needed > max_bytes:
                raise ValueError(
                    f"Densifying this {shape[0]} x {shape[1]} matrix needs {needed} bytes, "
                    f"more than max_bytes={max_bytes}. Work on a selection (sel) or pass max_bytes=None."
                )
        return self.to_memory().to_dense()

    def _source_shape_dtype(self) -> tuple[tuple[int, ...], Any]:
        """Return the shape and dtype of the data :meth:`to_memory` would load.

        Uses the store's metadata, not the optional ``shape``/``dtype`` fields
        (an object rebuilt from a storage reference may leave them unset), and
        never reads the component arrays, so a size check can run first.
        """
        if self._storage_ref is not None:
            from scistudio.core.types.base import _get_backend

            meta = _get_backend(self._storage_ref).get_metadata(self._storage_ref)
            return tuple(int(n) for n in meta["shape"]), meta["dtype"]
        parts = self.to_memory()
        return parts.shape, parts.dtype

    @provisional(since="0.3.5")
    def sel(self, **kwargs: slice) -> Self:
        """Select a sub-matrix by naming a range on one or both axes.

        ``m.sel(obs=slice(0, 1000))`` keeps the first 1,000 rows. Only the
        requested major-axis range (rows for CSR, columns for CSC) is read from
        storage. Both axes are kept, so integers are not accepted: use
        ``slice(i, i + 1)`` for a single row or column.

        The result is a new, persisted matrix of the same class with derived
        lineage. It shares the typed ``meta`` by reference and copies ``user``.

        Args:
            **kwargs: Axis name to ``slice`` (step 1).

        Returns:
            The selected sub-matrix.

        Raises:
            ValueError: For an unknown axis, a non-slice value, a step other
                than 1, or a matrix with no data.
        """
        for name, value in kwargs.items():
            if name not in self.axes:
                raise ValueError(f"Unknown axis {name!r}; this matrix has axes {self.axes}")
            if not isinstance(value, slice):
                raise ValueError(
                    f"SparseMatrix.sel() takes slices only (got {type(value).__name__} for {name!r}); "
                    "use slice(i, i + 1) to keep one row or column"
                )
        rows = kwargs.get(self.axes[0])
        cols = kwargs.get(self.axes[1])
        if self._storage_ref is not None:
            if self._storage_ref.backend == "sparse_zarr":
                parts = SparseZarrBackend().slice(self._storage_ref, rows, cols)
            else:
                parts = select_parts(self.to_memory(), rows, cols)
        elif self._transient_data is not None:
            parts = select_parts(self._transient_data, rows, cols)
        else:
            raise ValueError(f"{type(self).__name__}.sel() requires backing data.")

        # Keep the subclass, so its typed ``meta`` still matches its ``Meta``
        # contract and survives worker reconstruction.
        result = type(self)(
            axes=list(self.axes),
            dtype=self.dtype,
            framework=self._framework.derive(),
            meta=self._meta,
            user=dict(self._user),
        )
        result.shape, result.format, result.nnz = parts.shape, parts.format, parts.nnz
        result._storage_ref = _persist(parts, list(self.axes))
        return result

    @provisional(since="0.3.5")
    def with_meta(self, **changes: Any) -> Self:
        """Return a copy with some typed ``meta`` fields changed.

        Carries :attr:`axes`, :attr:`shape`, :attr:`dtype`, :attr:`format` and
        :attr:`nnz` onto the copy, which the base version cannot do.

        Args:
            **changes: Field name / value pairs to update on the ``meta`` model.

        Returns:
            A new matrix of the same type with the updated metadata.

        Raises:
            ValueError: If this matrix has no typed ``meta``.
        """
        if self._meta is None:
            raise ValueError(
                f"{type(self).__name__}.with_meta() requires a typed `meta` slot. "
                f"This instance has meta=None. Subclass with a class-level `Meta` "
                f"Pydantic model and pass an instance via the constructor to use "
                f"with_meta()."
            )
        from scistudio.core.meta import with_meta_changes

        return type(self)(
            axes=list(self.axes),
            shape=self.shape,
            dtype=self.dtype,
            format=self.format,
            nnz=self.nnz,
            framework=self._framework.derive(),
            meta=with_meta_changes(self._meta, **changes),
            user=dict(self._user),
            storage_ref=self._storage_ref,
        )

    @classmethod
    @provisional(since="0.3.5")
    def reconstruct_extra_kwargs(cls, metadata: dict[str, Any]) -> dict[str, Any]:
        """Rebuild the constructor arguments from saved metadata.

        Args:
            metadata: The dict produced by :meth:`serialise_extra_metadata`.

        Returns:
            Keyword arguments to pass to ``cls(**kwargs)``.
        """
        shape_raw = metadata.get("shape")
        return {
            "axes": list(metadata.get("axes", [])),
            "shape": tuple(shape_raw) if shape_raw is not None else None,
            "dtype": metadata.get("dtype"),
            "format": metadata.get("sparse_format"),
            "nnz": metadata.get("nnz"),
        }

    @classmethod
    @provisional(since="0.3.5")
    def serialise_extra_metadata(cls, obj: DataObject) -> dict[str, Any]:
        """Return the matrix's own fields as plain JSON.

        Args:
            obj: The matrix to serialise.

        Returns:
            ``axes``, ``shape``, ``dtype``, ``sparse_format`` and ``nnz``.
        """
        assert isinstance(obj, SparseMatrix), f"Expected SparseMatrix, got {type(obj).__name__}"
        import numpy as np

        dtype_str = None if obj.dtype is None else str(np.dtype(obj.dtype))
        return {
            "axes": list(obj.axes),
            "shape": list(obj.shape) if obj.shape is not None else None,
            "dtype": dtype_str,
            "sparse_format": obj.format,
            "nnz": obj.nnz,
        }

    @provisional(since="0.3.5")
    def save(self, path: str | Path) -> Any:
        """Persist the matrix to *path*, recording its axes in the store.

        Args:
            path: Destination directory for the sparse Zarr group.

        Returns:
            The :class:`~scistudio.core.types.StorageReference` of the written data.
        """
        if self._storage_ref is not None:
            return self._storage_ref
        from scistudio.core.storage.ref import StorageReference

        ref = StorageReference(
            backend="sparse_zarr",
            path=str(path),
            metadata={"axes": list(self.axes), "sparse_format": self.format},
        )
        self._storage_ref = SparseZarrBackend().write(self.get_in_memory_data(), ref)
        return self._storage_ref


def _persist(parts: SparseParts, axes: list[str]) -> Any:
    """Write *parts* to the flush context's output directory, or a temp directory."""
    import tempfile
    import uuid

    from scistudio.core.storage.flush_context import get_output_dir
    from scistudio.core.storage.ref import StorageReference

    output_dir = get_output_dir() or tempfile.mkdtemp(prefix="scistudio_sel_")
    path = str(Path(output_dir) / f"{uuid.uuid4()}.sparse.zarr")
    ref = StorageReference(backend="sparse_zarr", path=path, metadata={"axes": axes})
    return SparseZarrBackend().write(parts, ref)
