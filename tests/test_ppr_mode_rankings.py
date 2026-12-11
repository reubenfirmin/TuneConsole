import numpy as np
from yt_playlist.rec import ppr


def test_ppr_rank_tol_early_stops_at_fixed_point():
    # 3-node path graph a-b-c.  C (symmetric adjacency):
    #   C = [[0,1,0],[1,0,1],[0,1,0]]  -> column sums [1,2,1]
    #   W = C / col = [[0,0.5,0],[1,0,1],[0,0.5,0]]
    # Seed node 0 (a), alpha=0.5, p=[1,0,0].  Fixed point of r=(1-a)p + aWr:
    #   x = 0.5 + 0.25y ; y = 0.5(x+z) ; z = 0.25y  ->  0.75y = 0.25 -> y = 1/3,
    #   x = 0.5 + 1/12 = 7/12, z = 1/12.  r* = [7/12, 1/3, 1/12] (sums to 1; PPR conserves mass).
    W = np.array([[0.0, 0.5, 0.0], [1.0, 0.0, 1.0], [0.0, 0.5, 0.0]])
    r = ppr.ppr_rank(W, [0], alpha=0.5, iters=500, tol=1e-12)
    assert np.allclose(r, [7 / 12, 1 / 3, 1 / 12], atol=1e-6)
    # tol=0 with a tight cap must reach the same fixed point (500 iters is far past convergence).
    r2 = ppr.ppr_rank(W, [0], alpha=0.5, iters=500, tol=0.0)
    assert np.allclose(r2, [7 / 12, 1 / 3, 1 / 12], atol=1e-6)
