"""One group per worker turn, sharing listening relationships for one pass."""
from yt_playlist.rec import ppr, rec_params
from yt_playlist.repos import live_group_queries


class GroupPass:
    def __init__(self):
        self.remaining = []
        self.graph = None

    def run(self, store, now):
        with store.read_view(pinned=True, seconds=None) as reader:
            if not reader.recommendations.pool('radio', 'all', 'membership'):
                return False
            if not self.remaining:
                groups = reader.recommendations.repository.ranking_groups()
                if groups:
                    self.graph = ppr.build_transition(reader)
                self.remaining = list(reversed(groups))
            group = self.remaining[-1] if self.remaining else None
            members = live_group_queries.ranking_members(reader.conn, group) if group else []
            params = {name: rec_params.get_param(reader, 'ppr_' + name)
                      for name in ('alpha', 'iters', 'tol', 'rank_depth')}
        keys = []
        if members:
            ranks = ppr.rankings_from_members({group: members}, self.graph,
                alpha=params['alpha'], iters=int(params['iters']), tol=params['tol'],
                depth=int(params['rank_depth']))
            keys = ranks.get(group, [])
        store.recommendations.update_group_ranking(group, keys, now)
        if self.remaining:
            self.remaining.pop()
        if not self.remaining:
            self.graph = None
        return bool(self.remaining)
