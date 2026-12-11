"""Finite model checkpoint fields shared by readers and explicit preparation."""

KEYS = {'rec_preparation_basis': 'basis', 'rec_preparation_full': 'full', 'rec_preparation_fit': 'fit'}
FIELDS = {
 'rec_preparation_basis':('serial','rows','at','reason','estimated_bytes','dimensions','input_fingerprint'),
 'rec_preparation_full':('content','evidence','rows','at'),
 'rec_preparation_fit':('state','reason','attempted_at','attempts','since','next_attempt_at','memory_bytes',
                        'estimated_bytes','rows','dimensions','max_rows')}
MODES = ('mode_count','mode_min_members','mode_match_threshold')
CONFIG = ('embed_method','dimensions_setting','cooc_weighting','restore_run','mode_count_setting',
          'mode_min_members_setting','mode_match_threshold_setting')
PHASES = ('encoding','clustering','publication')
