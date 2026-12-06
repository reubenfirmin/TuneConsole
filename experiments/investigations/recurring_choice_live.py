"""Compare offer-time recurring NOW scores on choices from a frozen library."""

import argparse
from collections import defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from statistics import mean

from yt_playlist.repos import mix_choices
from yt_playlist.core.evidence_ledger import root_for_database
from yt_playlist.core.evidence_record_files import EvidenceRecordFiles
from yt_playlist.core.recurring_choice_contract import DECISIONS
from yt_playlist.rec import choice_attribution, recurring_choice_fit
from yt_playlist.rec.parameter_specs import SETTING_PREFIX, parameter_value
from yt_playlist.repos import research_listening
from yt_playlist.repos.evidence_file_writes import references


def summarize(rows):
    by_date = defaultdict(list)
    contexts = defaultdict(set)
    unpaired_contexts = defaultdict(set)
    publication_ids = set()
    for row in rows:
        pair = recurring_choice_fit.live_pair(row)
        if pair is not None:
            by_date[row.day].append(pair)
            contexts[row.projection_context].add(row.day)
            publication_ids.add(row.projection_id)
        for name, value in row.contexts.items():
            context = f'{name}={value}'
            if pair is None or row.projection_context != context:
                unpaired_contexts[context].add(row.day)
    daily_ranks = {day: {
        'choices': len(pairs),
        'ordinary_now': mean(base for base, _ in pairs),
        'recurring_now': mean(projected for _, projected in pairs),
    } for day, pairs in by_date.items()}
    paired = sum(row['choices'] for row in daily_ranks.values())
    return {
        'comparable_choices': len(rows),
        'corroborated_starts': sum(row.corroborated_at is not None for row in rows),
        'dates': len({row.day for row in rows}),
        'episodes': len({row.episode for row in rows}),
        'choices_without_projection': sum(row.projection_id is None for row in rows),
        'projected_choices_missing_scores': sum(row.projection_id is not None for row in rows) - paired,
        'paired_choices': paired,
        'paired_dates': len(daily_ranks),
        'paired_publications': sorted(publication_ids),
        'paired_dates_by_context': {key: len(dates) for key, dates in contexts.items()},
        'unpaired_dates_by_context': {key: len(dates) for key, dates in unpaired_contexts.items()},
        'chosen_rank_by_date': daily_ranks,
        'chosen_rank': {model: mean(row[model] for row in daily_ranks.values())
                        for model in ('ordinary_now', 'recurring_now')} if daily_ranks else None,
    }


def audit(ledger, captured, *, since, horizon, timezone):
    offers = {row['id']: row for row in ledger.records('opportunity')
              if row.get('recurring') and row['recurring']['timezone'] == timezone
              and since <= row['at'] <= captured and row['observed_at'] <= captured}
    responses = choice_attribution.observed_responses(ledger.records('response'), captured)
    by_offer = choice_attribution.by_offer(responses)
    rows = recurring_choice_fit.observations(offers.values(), responses, captured, attribution=horizon,
                                            since=since)
    report = {}
    for decision in DECISIONS:
        issued = [row for row in offers.values() if row['recurring']['decision'] == decision]
        events = [event for row in issued for event in by_offer[row['id']] if event['at'] >= row['at']]
        offered_contexts = defaultdict(set)
        for row in issued:
            offer_context = row['recurring']
            for name, value in offer_context['contexts'].items():
                offered_contexts[f'{name}={value}'].add(offer_context['day'])
        coverage = summarize(rows[decision])
        report[decision] = {
            'offers': len(issued),
            'offers_with_option_visibility': len({row['opportunity_id'] for row in events
                if row['kind'] == 'visible' and row['visible'] and not (row.get('details') or {}).get('panel_only')}),
            'offers_with_deliberate_choices': len({row['opportunity_id'] for row in events if row['kind'] == 'choice'}),
            'offered_dates_by_context': {key: len(dates) for key, dates in offered_contexts.items()},
            'unresolved_contexts': sorted(offered_contexts.keys() - coverage['paired_dates_by_context'].keys()),
            **coverage,
        }
    return report


def frozen_ledger(db, database):
    return EvidenceRecordFiles(root_for_database(database, None), 0, references=references(db),
                               opportunity_projection=lambda record: mix_choices.project(db, record))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', required=True)
    parser.add_argument('--captured', required=True, type=float)
    parser.add_argument('--database', default=Path('/library/state.db'), type=Path)
    parser.add_argument('--timezone', help='Calendar used for the comparison if the library has multiple calendar zones')
    args = parser.parse_args()
    with closing(sqlite3.connect(args.database.resolve().as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
        names = ('choice_halflife_d', 'choice_attribution_h')
        settings = research_listening.comparison_settings(db, tuple(SETTING_PREFIX + name for name in names))
        half_life, hours = (parameter_value(name, settings.get(SETTING_PREFIX + name)) for name in names)
        zones = research_listening.account_timezones(db)
        timezone = args.timezone or (next(iter(zones)) if len(zones) == 1 else None)
        if timezone is None:
            parser.error('Select the app calendar explicitly with --timezone')
        since = args.captured - 4 * half_life * recurring_choice_fit.DAY
        decisions = audit(frozen_ledger(db, args.database), args.captured, since=since,
                          horizon=hours * 3600, timezone=timezone)
    print(json.dumps({'baseline': args.baseline, 'captured': args.captured, 'timezone': timezone,
                      'decisions': decisions},
        indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
