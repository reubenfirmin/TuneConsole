"""Per-mode Personalized PageRank / random-walk-with-restart over the co-occurrence graph (#57).

Computed once per bundle rebuild with the configured solver. Home defaults to a live 50/50
PPR/cosine experiment. Final displayed cards and the other policy's counterfactual are recorded
in the local recommendation ledger. Only displayed cards receive observed outcomes.
"""
import time

import numpy as np
from scipy.sparse.linalg import LinearOperator

from yt_playlist.core.activity import check_stopping
from yt_playlist.rec import embedding_training as training

_ALPHA = 0.85          # walk weight; restart probability is (1 - alpha)
_ITERS = 50            # power-iteration steps (converges well before this on a stochastic matrix)


def build_transition(store):
    """(keys, W, idx): a column-stochastic co-occurrence transition matrix built from the SAME baskets
    the embedding uses. W[:, j] is the distribution of where a walker at track j steps next. Returns
    ([], None, {}) when there are no baskets."""
    return transition_from_baskets(store.rec_evidence.rec_baskets())


def transition_from_baskets(baskets):
    """Build the stochastic graph from detached, eligible training baskets."""
    keys = sorted({k for b in baskets for k in b})
    if not keys:
        return [], None, {}
    C = training.cooc_matrix(baskets, keys)          # symmetric Newman-weighted co-occurrence
    col = np.asarray(C.sum(axis=0)).ravel()
    dangling = col == 0                            # isolated track: no co-listen edges
    col[dangling] = 1.0
    W = C.multiply(1.0 / col).tocsr()
    if dangling.any():
        # Teleport from dangling nodes to the uniform distribution so the walk stays column-stochastic
        # and PPR mass is conserved (otherwise mass arriving at isolated tracks vanishes, biasing the
        # ranking against modes whose members have little co-listen data).
        # Apply the uniform term at multiplication time, rather than storing dense columns.
        def step(vector):
            return W @ vector + vector[dangling].sum(axis=0) / len(keys)

        transition = LinearOperator(W.shape, matvec=step, matmat=step, dtype=np.float64)
    else:
        transition = W
    return keys, transition, {k: i for i, k in enumerate(keys)}


def ppr_rank(W, seed_idx, alpha=_ALPHA, iters=_ITERS, tol=0.0):
    """Personalized PageRank scores via power iteration r = (1-alpha)*p + alpha*(W @ r), with the
    restart/personalization vector p uniform over seed_idx. Stops early once the L1 change drops
    below tol (tol=0.0 disables early-stop and runs the full iteration cap). Returns (n,)."""
    n = W.shape[0]
    p = np.zeros(n)
    if len(seed_idx) == 0:
        return p
    p[list(seed_idx)] = 1.0 / len(seed_idx)
    r = p.copy()
    for _ in range(iters):
        check_stopping()
        time.sleep(0)
        nxt = (1.0 - alpha) * p + alpha * (W @ r)
        if tol > 0.0 and np.abs(nxt - r).sum() < tol:
            return nxt
        r = nxt
    return r


def rankings_from_members(members, graph, *, alpha, iters, tol, depth):
    """Restart each walk from that published group's members present in the graph."""
    keys, W, idx = graph
    if W is None:
        return {}
    out = {}
    active_groups, seeds = [], []
    for group, recordings in members.items():
        seed = [idx[key] for key in recordings if key in idx]
        if not seed:
            out[group] = []
        else:
            active_groups.append(group)
            seeds.append(seed)
    if not active_groups:
        return out
    n, m = W.shape[0], len(active_groups)
    P = np.zeros((n, m), dtype=np.float64)
    for col, seed in enumerate(seeds):
        P[seed, col] = 1.0 / len(seed)
    R = P.copy()
    if tol > 0.0:
        pending = np.arange(m)
        for _ in range(iters):
            check_stopping()
            time.sleep(0)
            nxt = (1.0 - alpha) * P[:, pending] + alpha * (W @ R[:, pending])
            diff = np.abs(nxt - R[:, pending]).sum(axis=0)
            R[:, pending] = nxt
            pending = pending[diff >= tol]
            if len(pending) == 0:
                break
    else:
        for _ in range(iters):
            check_stopping()
            time.sleep(0)
            R = (1.0 - alpha) * P + alpha * (W @ R)
    for col, group in enumerate(active_groups):
        r = R[:, col]
        if depth <= 0:
            out[group] = []
            continue
        if depth < n:
            top = np.argpartition(-r, depth - 1)[:depth]
            order = top[np.argsort(-r[top], kind='stable')]
        else:
            order = np.argsort(-r, kind='stable')[:depth]
        out[group] = [keys[i] for i in order]
    return out
