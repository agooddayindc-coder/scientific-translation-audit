#!/usr/bin/env python3
"""Flag possible alignment, terminology and protected-token problems in translations.

Only uses the Python standard library. Findings require source-aware review.
"""
import argparse
from collections import Counter
import json
import re
import sys
import unicodedata
from pathlib import Path

CITATION = re.compile(r'\[\s*\d+(?:\s*[,;\-–—]\s*\d+)*\s*\]')
FORMULA = re.compile(r'(?<!\\)\$(?!\$)(.+?)(?<!\\)\$|\\\((.+?)\\\)|\\\[(.+?)\\\]')
NUMBER = re.compile(r'(?<![A-Za-z0-9_])[-+]?\d+(?:,\d{3})*(?:\.\d+)?(?:[eE][-+]?\d+)?(?![A-Za-z0-9_])')
QUANTITY = re.compile(r'(?<![A-Za-z0-9_])[-+]?\d+(?:,\d{3})*(?:\.\d+)?\s*(?:μg|ng|mg|kg|g|mmol|μmol|nmol|ml|μl|dl|nm|μm|mm|cm|km|kda|hz|°c|%)(?:\s*/\s*(?:kg|g|ml|μl|l|h|day|d))?(?![A-Za-z])', re.IGNORECASE)
UNRESOLVED = re.compile(r'\[(?:unresolved|untranslated|未译|无法翻译|无法判断)(?:\s*[:：\]][^\]]*)?\]', re.IGNORECASE)
CJK = re.compile(r'[\u3400-\u9fff]')
EN_NEGATION = re.compile(r"\b(?:no|not|never|neither|nor|without|cannot|can't|couldn't|didn't|doesn't|isn't|wasn't|weren't)\b", re.IGNORECASE)
ZH_NEGATION = re.compile(r'没有|并未|未曾|未能|尚未|不能|无法|并非|缺乏|不|未|无|非')


def normalize(text):
    return unicodedata.normalize('NFKC', text).replace('−', '-').replace('–', '-').replace('—', '-')


def token_difference(source, target, pattern, strip_spaces=False):
    def tokens(text):
        matches = [m.group(0) for m in pattern.finditer(normalize(text))]
        return Counter(re.sub(r'\s+', '', x).casefold() if strip_spaces else x.replace(',', '') for x in matches)
    a, b = tokens(source), tokens(target)
    return {'missing': dict(a - b), 'added': dict(b - a)}


def number_difference(source, target):
    # Citations have their own check; avoid reporting the same reference as a numeric value.
    return token_difference(CITATION.sub(' ', normalize(source)), CITATION.sub(' ', normalize(target)), NUMBER)


def term_pattern(term):
    # ASCII short forms require word boundaries; CJK terms can adjoin other words.
    prefix = r'(?<![A-Za-z0-9_])' if re.match(r'[A-Za-z0-9_]', term) else ''
    suffix = r'(?![A-Za-z0-9_])' if re.search(r'[A-Za-z0-9_]$', term) else ''
    return prefix + re.escape(normalize(term)) + suffix


def contains_term(text, term, case_sensitive=False):
    flags = 0 if case_sensitive else re.IGNORECASE
    return bool(re.search(term_pattern(term), normalize(text), flags))


def count_term_occurrences(text, variants, case_sensitive=False):
    """Count non-overlapping variant matches; longer matches win at the same start."""
    flags = 0 if case_sensitive else re.IGNORECASE
    spans = set()
    for variant in variants:
        spans.update(m.span() for m in re.finditer(term_pattern(variant), normalize(text), flags))
    selected, end = [], -1
    for start, stop in sorted(spans, key=lambda item: (item[0], -(item[1] - item[0]))):
        if start >= end:
            selected.append((start, stop))
            end = stop
    return len(selected)


def check_terms(source, target, glossary):
    findings = []
    for term in glossary:
        sensitive = bool(term.get('case_sensitive', False))
        source_count = count_term_occurrences(source, term['source_variants'], sensitive)
        target_count = count_term_occurrences(target, term['target_accepted'], sensitive)
        if source_count and not target_count:
            findings.append({'type': 'glossary_target_not_found', 'term_id': term['id'],
                             'accepted': term['target_accepted']})
        elif source_count > 1 and target_count < source_count:
            findings.append({'type': 'glossary_occurrence_review', 'term_id': term['id'],
                             'source_count': source_count, 'target_count': target_count})
    return findings


def negation_review(source, target):
    """Flag obvious English/Chinese cue loss, without claiming semantic verification."""
    if CJK.search(target) and EN_NEGATION.search(source) and not ZH_NEGATION.search(target):
        return [{'type': 'possible_negation_omission', 'direction': 'en_to_zh'}]
    if (CJK.search(source) and ZH_NEGATION.search(source) and not CJK.search(target)
            and re.search(r'[A-Za-z]', target) and not EN_NEGATION.search(target)):
        return [{'type': 'possible_negation_omission', 'direction': 'zh_to_en'}]
    return []


def validate(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get('segments'), list):
        raise ValueError('Input must be an object with a segments array.')
    glossary = payload.get('glossary', [])
    expected = payload.get('expected_ids')
    if expected is not None:
        if not isinstance(expected, list) or not all(isinstance(x, str) and x.strip() for x in expected):
            raise ValueError('expected_ids must be an array of nonempty strings.')
    if not isinstance(glossary, list):
        raise ValueError('glossary must be an array.')
    for term in glossary:
        if not isinstance(term, dict) or not isinstance(term.get('id'), str) or not term['id'].strip():
            raise ValueError('Each glossary entry needs a nonempty string id.')
        for key in ('source_variants', 'target_accepted'):
            if not isinstance(term.get(key), list) or not term[key] or not all(isinstance(x, str) and x.strip() for x in term[key]):
                raise ValueError(f"Glossary entry {term['id']} needs a nonempty {key} array of nonempty strings.")
    for index, segment in enumerate(payload['segments']):
        if not isinstance(segment, dict) or not isinstance(segment.get('id'), str) or not segment['id'].strip():
            raise ValueError(f'Segment {index} needs a nonempty string id.')
        if not isinstance(segment.get('source'), str) or not segment['source'].strip():
            raise ValueError(f"Segment {segment['id']} needs nonempty source text.")
        if segment.get('target') is not None and not isinstance(segment.get('target'), str):
            raise ValueError(f"Segment {segment['id']} target must be text or null.")
    return glossary


def audit(payload, source_map=None, source_map_sha256=None):
    glossary = validate(payload)
    findings = []
    ids = Counter(s['id'] for s in payload['segments'])
    expected = payload.get('expected_ids')
    missing_ids, unexpected_ids = [], []
    if expected is not None:
        for sid, count in Counter(expected).items():
            if count > 1:
                findings.append({'type': 'duplicate_expected_id', 'segment_id': sid, 'count': count})
        missing_ids = sorted(set(expected) - set(ids))
        unexpected_ids = sorted(set(ids) - set(expected))
        for sid in missing_ids:
            findings.append({'type': 'expected_segment_missing', 'segment_id': sid})
        for sid in unexpected_ids:
            findings.append({'type': 'unexpected_segment', 'segment_id': sid})
    for sid, count in ids.items():
        if count > 1:
            findings.append({'type': 'duplicate_segment_id', 'segment_id': sid, 'count': count})
    term_ids = Counter(t['id'] for t in glossary)
    for tid, count in term_ids.items():
        if count > 1:
            findings.append({'type': 'duplicate_glossary_id', 'term_id': tid, 'count': count})
    source_integrity = None
    if source_map is not None:
        if not isinstance(source_map, dict) or not isinstance(source_map.get('blocks'), list):
            raise ValueError('Source map must contain a blocks array.')
        source_blocks = {}
        for block in source_map['blocks']:
            if not isinstance(block, dict) or not isinstance(block.get('id'), str) or not block['id'].strip():
                raise ValueError('Every source-map block needs a nonempty ID.')
            if not isinstance(block.get('text'), str) or not block['text'].strip():
                raise ValueError(f"Source-map block {block['id']} has no text.")
            if block['id'] in source_blocks:
                raise ValueError('Source-map IDs must be unique.')
            source_blocks[block['id']] = block['text']
        missing_source_ids = sorted(set(source_blocks) - set(ids))
        unexpected_source_ids = sorted(set(ids) - set(source_blocks))
        for sid in missing_source_ids:
            findings.append({'type': 'source_block_missing', 'segment_id': sid})
        for sid in unexpected_source_ids:
            findings.append({'type': 'source_block_unexpected', 'segment_id': sid})
        changed_sources = []
        for segment in payload['segments']:
            sid = segment['id']
            if sid in source_blocks and segment['source'] != source_blocks[sid]:
                changed_sources.append(sid)
                findings.append({'type': 'source_text_changed', 'segment_id': sid})
        if expected is not None:
            for sid in sorted(set(source_blocks) - set(expected)):
                findings.append({'type': 'source_block_missing_from_expected_ids', 'segment_id': sid})
        inventory = payload.get('source_inventory', {})
        if not isinstance(inventory, dict):
            raise ValueError('source_inventory must be an object when present.')
        prior_hash = inventory.get('source_map_sha256')
        if prior_hash and source_map_sha256 and prior_hash != source_map_sha256:
            findings.append({'type': 'source_map_changed', 'detail': 'Review or resume the work file against the supplied map.'})
        map_coverage = source_map.get('coverage', {})
        if not isinstance(map_coverage, dict):
            raise ValueError('source-map coverage must be an object.')
        review_pages = map_coverage.get('pages_needing_review', [])
        if review_pages:
            findings.append({'type': 'source_pages_need_visual_review', 'pages': review_pages})
        source_integrity = {'source_blocks': len(source_blocks), 'missing_ids': missing_source_ids,
                            'unexpected_ids': unexpected_source_ids, 'changed_source_ids': changed_sources,
                            'pages_needing_review': review_pages}
    translated = 0
    unresolved = 0
    for segment in payload['segments']:
        sid, source, target = segment['id'], segment['source'], segment.get('target')
        if not target or not target.strip():
            findings.append({'type': 'translation_missing', 'segment_id': sid})
            continue
        translated += 1
        if UNRESOLVED.search(normalize(target)):
            unresolved += 1
            findings.append({'type': 'unresolved_translation', 'segment_id': sid})
        for name, diff in [('number_mismatch', number_difference(source, target)),
                           ('citation_mismatch', token_difference(source, target, CITATION, True)),
                           ('latex_mismatch', token_difference(source, target, FORMULA, True)),
                           ('quantity_not_identical', token_difference(source, target, QUANTITY, True))]:
            if diff['missing'] or diff['added']:
                findings.append({'type': name, 'segment_id': sid, **diff})
        for item in check_terms(source, target, glossary):
            findings.append({'segment_id': sid, **item})
        for item in negation_review(source, target):
            findings.append({'segment_id': sid, **item})
    if not payload['segments']:
        findings.append({'type': 'no_segments'})
    return {'status': 'needs_review' if findings else 'no_automated_findings',
            'coverage': {'segments_provided': len(payload['segments']), 'segments_with_target': translated,
                         'segments_with_unresolved_markers': unresolved,
                         'expected_count': len(expected) if expected is not None else None,
                         'missing_expected_ids': missing_ids, 'unexpected_ids': unexpected_ids},
            'source_integrity': source_integrity, 'findings': findings,
            'limitations': ['Findings are review prompts, not automatic judgments. No findings do not establish translation accuracy.',
                            'The source map covers extracted blocks only; it cannot establish whether original PDF text was missed.',
                            'Simple English/Chinese negation cues are incomplete and may flag valid translations; negation, units, relationships and term meaning still need source-aware review.']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--source-map', type=Path, help='Independently prepared source-map JSON for coverage and source-text checks.')
    args = parser.parse_args()
    try:
        if args.input.resolve() == args.out.resolve() or (args.source_map and args.source_map.resolve() == args.out.resolve()):
            raise ValueError('Output must not overwrite the input JSON or source map.')
        payload = json.loads(args.input.read_text(encoding='utf-8'))
        source_map = None
        source_hash = None
        if args.source_map:
            import hashlib
            raw = args.source_map.read_bytes()
            source_map = json.loads(raw.decode('utf-8'))
            source_hash = hashlib.sha256(raw).hexdigest()
        result = audit(payload, source_map, source_hash)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    except (ValueError, OSError) as exc:
        sys.exit(f'Audit failed: {exc}')
    print(f"Audit: {result['status']}; {len(result['findings'])} review finding(s); {args.out}")


if __name__ == '__main__':
    main()
