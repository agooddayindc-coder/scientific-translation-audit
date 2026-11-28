#!/usr/bin/env python3
"""Create or safely resume a translation work file from a source map.

No translation is performed. Candidate blocks must still be checked against
the input, especially if PDF extraction was incomplete or reading order is wrong.
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path


def prepare(source_map, source_map_hash, previous=None):
    if not isinstance(source_map, dict) or not isinstance(source_map.get('blocks'), list):
        raise ValueError('Source map must contain a blocks array.')
    blocks = source_map['blocks']
    new_ids = []
    for block in blocks:
        if not isinstance(block, dict) or not isinstance(block.get('id'), str) or not block['id'].strip():
            raise ValueError('Every block must have a nonempty ID.')
        if not isinstance(block.get('text'), str) or not block['text'].strip():
            raise ValueError(f"Block {block['id']} has no source text.")
        new_ids.append(block['id'])
    if len(set(new_ids)) != len(new_ids):
        raise ValueError('Duplicate source block IDs are not allowed.')
    previous = previous or {}
    if not isinstance(previous, dict) or not isinstance(previous.get('segments', []), list):
        raise ValueError('Previous work file must contain a segments array.')
    old = {}
    for segment in previous.get('segments', []):
        if (not isinstance(segment, dict) or not isinstance(segment.get('id'), str)
                or not segment['id'].strip() or segment['id'] in old):
            raise ValueError('Previous segment IDs must be unique nonempty strings.')
        old[segment['id']] = segment
    old_orphans = previous.get('orphaned_segments', [])
    if not isinstance(old_orphans, list):
        raise ValueError('orphaned_segments must be an array.')
    orphans = list(old_orphans)
    segments = []
    preserved = 0
    source_keys = {'id', 'source', 'locator', 'type', 'source_flags'}

    def has_user_work(row):
        return any(key not in source_keys and value not in (None, '', [], {})
                   for key, value in row.items())

    for block in blocks:
        prior = old.pop(block['id'], None)
        row = {'id': block['id'], 'source': block['text'], 'target': None,
               'locator': block.get('locator', {}), 'type': block.get('type', 'text'),
               'source_flags': block.get('flags', [])}
        if prior and prior.get('source') == block['text']:
            for key, value in prior.items():
                if key not in source_keys:
                    row[key] = value
            if row.get('target'):
                preserved += 1
        elif prior and has_user_work(prior):
            orphans.append({'reason': 'source_changed', 'segment': prior})
        segments.append(row)
    for prior in old.values():
        if has_user_work(prior):
            orphans.append({'reason': 'source_block_removed', 'segment': prior})
    glossary = previous.get('glossary', [])
    if not isinstance(glossary, list):
        raise ValueError('Previous glossary must be an array.')
    result = {key: value for key, value in previous.items()
              if key not in {'schema_version', 'source_inventory', 'expected_ids', 'segments',
                             'glossary', 'orphaned_segments', 'resume_summary'}}
    result.update({'schema_version': 'translation-work/v1',
            'source_inventory': {'source_name': source_map.get('source_name'),
                                 'source_sha256': source_map.get('source_sha256'),
                                 'source_map_sha256': source_map_hash,
                                 'source_type': source_map.get('source_type'),
                                 'extraction_status': source_map.get('extraction_status'),
                                 'page_count': source_map.get('page_count'),
                                 'pages_needing_review': source_map.get('coverage', {}).get('pages_needing_review', []),
                                 'warnings': source_map.get('warnings', [])},
            'expected_ids': new_ids, 'segments': segments, 'glossary': glossary,
            'orphaned_segments': orphans,
            'resume_summary': {'preserved_translations': preserved, 'orphaned_count': len(orphans)}})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source_map', type=Path)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--resume', action='store_true', help='Preserve translations only when source IDs and text still match.')
    args = parser.parse_args()
    try:
        if args.source_map.resolve() == args.out.resolve():
            raise ValueError('Output must not overwrite the source map.')
        if args.out.exists() and not args.resume:
            raise ValueError('Output exists; use --resume to preserve prior work.')
        raw = args.source_map.read_bytes()
        source_map = json.loads(raw.decode('utf-8'))
        previous = json.loads(args.out.read_text(encoding='utf-8')) if args.out.exists() else None
        result = prepare(source_map, hashlib.sha256(raw).hexdigest(), previous)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        temporary = args.out.with_name(args.out.name + '.tmp')
        temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
        temporary.replace(args.out)
    except (ValueError, OSError, UnicodeError) as exc:
        sys.exit(f'Translation preparation failed: {exc}')
    print(f"Prepared {len(result['segments'])} segments; preserved {result['resume_summary']['preserved_translations']} translations; {args.out}")


if __name__ == '__main__':
    main()
