"""A pool with the same visible inputs still needs the same content identity."""
from yt_playlist.core import bundle_plan, recommendation_plan, recommendation_pools


def test_old_digest_is_not_reused_when_pool_inputs_match():
    pool = recommendation_pools.prepare(
        'wheelhouse', 'a' * 64, 'card', [recommendation_pools.Candidate(1, .8)])
    plan = recommendation_plan.Plan('next', 1, 10,
        (recommendation_plan.Slot('home', 'all', 'wheelhouse', pool),))
    inputs = ('wheelhouse', pool.input_fingerprint, 'card', 1)
    recent = {('home', 'all', 'wheelhouse'): [(7, *inputs, '0' * 64),
                                           (8, *inputs, pool.content_digest)]}

    assert list(bundle_plan.reuse_options(plan, recent)) == [
        (pool.content_digest, [(8, pool)])]
