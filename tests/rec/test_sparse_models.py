"""Compare sparse production calculations with the former dense math on fixed inputs."""
from itertools import permutations
from types import SimpleNamespace

import numpy as np
import pytest
from scipy.sparse import csc_array, csr_array, issparse

from yt_playlist.core.activity import Activity, WorkClosing
from yt_playlist.rec import embedding_training as training, ppr


def fixture_baskets(n=96):
    rng = np.random.default_rng(115)
    keys = [f"track-{i:04d}" for i in range(n)]
    baskets = [rng.choice(keys, size=int(rng.integers(3, min(15, n + 1))), replace=False).tolist()
               for _ in range(n * 2)]
    return keys, baskets


def dense_cooc(baskets, keys, weights=None):
    index = {key: i for i, key in enumerate(keys)}
    C = np.zeros((len(keys), len(keys)))
    for basket in baskets:
        for a, b in permutations(basket, 2):
            gain = 1 if weights is None else weights.get(a, 1) * weights.get(b, 1)
            C[index[a], index[b]] += gain / (len(basket) - 1)
    return C


def dense_ppmi(C):
    total = C.sum()
    row = C.sum(axis=1)
    P = C / total
    expected = np.outer(row, row) / total ** 2
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = np.where((P > 0) & (expected > 0),
                         P / np.where(expected > 0, expected, 1.0), 1.0)
        return np.maximum(np.log(ratio), 0)


def dense_vectors(baskets, keys, dim, weights=None):
    ppmi = dense_ppmi(dense_cooc(baskets, keys, weights))
    omega = np.random.default_rng(0).standard_normal((len(keys), dim + 10))
    Q, _ = np.linalg.qr(ppmi @ omega)
    U, S, _ = np.linalg.svd(Q.T @ ppmi, full_matrices=False)
    V = (Q @ U)[:, :dim] * np.sqrt(S[:dim])
    return (V / (np.linalg.norm(V, axis=1, keepdims=True) + 1e-9)).astype(np.float32)


@pytest.mark.parametrize("weighted", [False, True])
@pytest.mark.parametrize("count", [9, 96])
def test_sparse_cooccurrence_ppmi_cosines_and_neighbors_match_dense(weighted, count):
    keys, baskets = fixture_baskets(count)
    # Cross the production accumulation boundary; overlap must accumulate correctly.
    baskets *= 2
    weights = {key: 1 + i % 5 / 3 for i, key in enumerate(keys)} if weighted else None
    dense = dense_cooc(baskets, keys, weights)
    sparse = training.cooc_matrix(baskets, keys, weights)
    assert issparse(sparse) and sparse.format == "csr"
    np.testing.assert_allclose(sparse.toarray(), dense, rtol=1e-13, atol=1e-13)
    np.testing.assert_allclose(training.positive_pmi(sparse).toarray(), dense_ppmi(dense),
                               rtol=1e-12, atol=1e-12)
    actual_keys, actual = training.svd(baskets, keys, 8, weights)
    expected = dense_vectors(baskets, keys, 8, weights)
    assert actual_keys == keys and actual.dtype == np.float32
    actual_cosine, expected_cosine = actual @ actual.T, expected @ expected.T
    np.testing.assert_allclose(actual_cosine, expected_cosine, atol=2e-6)
    np.testing.assert_array_equal(np.argsort(-actual_cosine, axis=1)[:, :6],
                                  np.argsort(-expected_cosine, axis=1)[:, :6])
    np.testing.assert_array_equal(training.svd(baskets, keys, 8, weights)[1], actual)


@pytest.mark.parametrize("isolated", [False, True])
@pytest.mark.parametrize("tol", [0, 1e-12])
def test_sparse_ppr_matches_dense_scores_rankings_and_mass(isolated, tol):
    keys, baskets = fixture_baskets()
    if isolated:
        keys += ["unconnected"]
        baskets += [["unconnected"]]
    C = dense_cooc(baskets, keys)
    col = C.sum(axis=0)
    dangling = col == 0
    col[dangling] = 1
    dense = C / col
    dense[:, dangling] = 1 / len(keys)
    store = SimpleNamespace(rec_evidence=SimpleNamespace(rec_baskets=lambda: baskets))
    actual_keys, transition, index = ppr.build_transition(store)
    assert actual_keys == sorted(keys)
    # The fixture's isolated key sorts last, so both representations have identical row order.
    seed = [index[keys[3]], index[keys[-1]]]
    expected = ppr.ppr_rank(dense, seed, iters=300, tol=tol)
    actual = ppr.ppr_rank(transition, seed, iters=300, tol=tol)
    np.testing.assert_allclose(actual, expected, rtol=1e-12, atol=1e-14)
    np.testing.assert_array_equal(np.argsort(-actual), np.argsort(-expected))
    assert actual.sum() == pytest.approx(1)
    # Also exercise the operator's multi-column multiplication and isolated-column fallback.
    np.testing.assert_allclose(transition @ np.eye(len(keys)), dense, atol=1e-14)


def test_sparse_paths_do_not_allocate_or_convert_a_dense_square(monkeypatch):
    keys, baskets = fixture_baskets(256)
    n = len(keys)
    for name in ("zeros", "ones", "empty", "full"):
        original = getattr(np, name)

        def checked(shape, *args, _original=original, **kwargs):
            if isinstance(shape, tuple) and shape == (n, n):
                pytest.fail("Production allocated a dense vocabulary-sized square")
            return _original(shape, *args, **kwargs)

        monkeypatch.setattr(np, name, checked)

    def forbidden(*args, **kwargs):
        pytest.fail("Production densified sparse co-occurrence or formed a dense marginal product")

    monkeypatch.setattr(csr_array, "toarray", forbidden)
    monkeypatch.setattr(csr_array, "todense", forbidden)
    monkeypatch.setattr(np, "outer", forbidden)
    actual_keys, vectors = training.svd(baskets, keys, 8)
    assert actual_keys == keys and vectors.shape == (n, 8)
    store = SimpleNamespace(rec_evidence=SimpleNamespace(rec_baskets=lambda: baskets))
    _, transition, _ = ppr.build_transition(store)
    assert ppr.ppr_rank(transition, [0], tol=1e-8).sum() == pytest.approx(1)


def test_empty_singleton_duplicate_and_zero_weight_baskets():
    keys = ["a", "b", "isolated"]
    baskets = [[], ["isolated"], ["a", "a", "b"], ["b", "a"]]
    C = training.cooc_matrix(baskets, keys)
    np.testing.assert_array_equal(C.toarray(), [[0, 2, 0], [2, 0, 0], [0, 0, 0]])
    assert np.isfinite(training.positive_pmi(C).data).all()
    assert training.cooc_matrix([], []).shape == (0, 0)
    assert training.positive_pmi(csr_array((3, 3))).nnz == 0
    result_keys, vectors = training.svd(baskets, keys, 1, {"a": 0, "b": 0})
    assert result_keys == [] and vectors.shape == (0, 1)
    for basket_set in ([], [[], ["singleton"]]):
        result_keys, vectors = training.build_vectors_from_baskets(basket_set, dim=4)
        assert result_keys == [] and vectors.shape == (0, 4)


def test_small_library_still_builds_finite_vectors():
    keys = [str(i) for i in range(9)]
    result_keys, vectors = training.build_vectors_from_baskets([keys], dim=4)
    assert result_keys == keys and vectors.shape == (9, 4)
    assert np.isfinite(vectors).all()
    np.testing.assert_allclose(np.linalg.norm(vectors, axis=1), 1, atol=1e-6)


def test_fit_is_invariant_to_basket_and_member_order():
    baskets = [[f'key-{(start + offset) % 20}' for offset in range(7)] for start in range(20)]
    baskets += [baskets[0]]  # Repeated baskets still carry repeated evidence.
    reordered = [list(reversed(basket)) + [basket[0]] for basket in reversed(baskets)]
    first = training.build_vectors_from_baskets(baskets, dim=4)
    second = training.build_vectors_from_baskets(reordered, dim=4)
    assert first.keys == second.keys
    np.testing.assert_array_equal(first.matrix, second.matrix)


def test_cooccurrence_stops_between_sparse_products(monkeypatch):
    keys, baskets = fixture_baskets()
    baskets *= 3
    work = Activity()
    original = csc_array.__matmul__
    calls = []

    def multiply(self, other):
        result = original(self, other)
        calls.append(True)
        work.close_admission()
        return result

    monkeypatch.setattr(csc_array, "__matmul__", multiply)
    with pytest.raises(WorkClosing):
        work.wrap("embedding", training.cooc_matrix, baskets, keys)()
    assert len(calls) == 1 and work.wait(0)
