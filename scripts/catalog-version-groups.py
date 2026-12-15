#!/usr/bin/env python3
"""Find catalog version candidates and import links verified against release evidence."""
import argparse
from contextlib import closing
import json
from pathlib import Path
from yt_playlist.core import sqlite as sqlite3
import time

from yt_playlist.composition.store import Store
from yt_playlist.repos import recording_relationships as relationships
from yt_playlist.repos import version_group_rollout


def reviewed_links(document):
    links = document.get('links') if isinstance(document, dict) else None
    if not isinstance(links, list) or not links:
        raise ValueError('The reviewed manifest must contain a nonempty links list.')
    for index, link in enumerate(links, start=1):
        if not isinstance(link, dict) or link.get('kind') not in ('version_group', *relationships.WHOLE_RECORDING_KINDS):
            raise ValueError(f'Link {index} needs a whole-recording relationship.')
        for field in ('base', 'version'):
            item = link.get(field)
            if (not isinstance(item, dict) or any(key not in item for key in version_group_rollout.SOURCE_FIELDS)
                    or not isinstance(item['video_id'], str) or not item['video_id']
                    or not isinstance(item['identity_key'], str) or not item['identity_key']):
                raise ValueError(f'Link {index} needs the catalog snapshot for {field}.')
        evidence = link.get('evidence')
        if (not isinstance(evidence, str) or not evidence.strip()
                or not any(word.startswith('https://') for word in evidence.split())):
            raise ValueError(f'Link {index} needs a release credit or composition reference with a URL.')
    return links


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('audit', 'apply'))
    parser.add_argument('--db', required=True, type=Path, help='Existing TuneConsole state.db')
    parser.add_argument('--manifest', type=Path, help='Reviewed JSON links for apply')
    parser.add_argument('--output', type=Path, help='Write the JSON report to this path')
    args = parser.parse_args()
    if not args.db.is_file():
        parser.error('--db must be an existing database file')
    if (args.action == 'apply') != (args.manifest is not None):
        parser.error('apply requires --manifest')
    if args.output and args.output.resolve() in {args.db.resolve(), args.manifest and args.manifest.resolve()}:
        parser.error('--output must be different from the database and manifest')
    try:
        if args.action == 'audit':
            report = {'candidates': version_group_rollout.audit(args.db)}
        else:
            links = reviewed_links(json.loads(args.manifest.read_text(encoding='utf-8')))
            store = Store.open_current(args.db)
            with closing(store.conn):
                report = {'links': store.tracks.import_catalog_version_links(links, now=time.time())}
    except (ValueError, OSError, sqlite3.Error) as error:
        parser.exit(1, f'{error}\n')
    output = json.dumps(report, ensure_ascii=False, indent=2) + '\n'
    if args.output:
        args.output.write_text(output, encoding='utf-8')
    else:
        print(output, end='')


if __name__ == '__main__':
    main()
