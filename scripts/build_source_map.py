#!/usr/bin/env python3
"""Create a source-located inventory from extracted PDF lines or UTF-8 text.

PDF blocks and labels are conservative candidates, not verified paragraphs.
The map covers extracted lines only; scanned, excluded and garbled content
still needs inspection or OCR. Coordinates are in PDF points from top-left.
"""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
import re
import statistics
import sys
from pathlib import Path


CAPTION = re.compile(r'^\s*(?:(fig(?:ure)?\.?|table)\s*\d+|([图表])\s*\d+)', re.IGNORECASE)
HEADINGS = re.compile(r'^\s*(abstract|introduction|methods|materials and methods|results|discussion|conclusions?|references|摘要|引言|结论|参考文献)\s*[:：.]?\s*$', re.IGNORECASE)
NUMBERED_HEADING = re.compile(r'^\s*\d+(?:\.\d+){0,3}\.?\s+\S.{0,85}$')


def _bbox(lines):
    boxes = [line.get('bbox') for line in lines]
    if not boxes or any(not isinstance(box, list) or len(box) != 4 for box in boxes):
        return None
    return [round(min(b[0] for b in boxes), 1), round(min(b[1] for b in boxes), 1),
            round(max(b[2] for b in boxes), 1), round(max(b[3] for b in boxes), 1)]


def _heading(text):
    text = text.strip()
    return bool(HEADINGS.fullmatch(text) or (NUMBERED_HEADING.fullmatch(text) and len(text.split()) <= 12))


def _margin_fingerprint(text):
    return re.sub(r'\s+', ' ', re.sub(r'\d+', '#', text.casefold())).strip()


def _is_margin(page, line):
    height, box = page.get('height'), line.get('bbox')
    return (isinstance(height, (int, float)) and height > 0 and isinstance(box, list)
            and len(box) == 4 and (box[1] <= height * .09 or box[3] >= height * .91))


def _repeated_margins(pages):
    pages_by_text = defaultdict(set)
    for page in pages:
        for line in page.get('lines', []):
            if _is_margin(page, line):
                key = _margin_fingerprint(line.get('text', ''))
                if key:
                    pages_by_text[key].add(page.get('page'))
    return {key for key, seen in pages_by_text.items() if len(seen) >= 2}


def _kind(line):
    text = line.get('text', '')
    caption = CAPTION.match(text)
    if caption:
        label = (caption.group(1) or caption.group(2)).casefold()
        return 'table_caption_candidate' if label.startswith('table') or label == '表' else 'figure_caption_candidate'
    if _heading(text):
        return 'heading_candidate'
    if line.get('candidate_tables'):
        return 'table_text_candidate'
    return 'text'


def _groups(lines):
    heights = [max(0.0, line['bbox'][3] - line['bbox'][1]) for line in lines
               if isinstance(line.get('bbox'), list) and len(line['bbox']) == 4]
    typical_height = statistics.median(heights) if heights else 10
    max_gap = max(3.0, typical_height * .95)
    groups = []
    for line in lines:
        if not groups:
            groups.append([line])
            continue
        previous = groups[-1][-1]
        before, after = previous.get('bbox'), line.get('bbox')
        gap = after[1] - before[3] if (isinstance(before, list) and len(before) == 4
                                        and isinstance(after, list) and len(after) == 4) else None
        previous_kind = _kind(groups[-1][0])
        line_kind = _kind(line)
        same_tables = set(previous.get('candidate_tables', [])) == set(line.get('candidate_tables', []))
        same_column = previous.get('column') == line.get('column')
        new_label = line_kind in ('heading_candidate', 'figure_caption_candidate', 'table_caption_candidate')
        if (gap is not None and -2 <= gap <= max_gap and same_column and same_tables
                and not new_label and previous_kind != 'heading_candidate'):
            groups[-1].append(line)
        else:
            groups.append([line])
    return groups


def from_layout(layout, selected_pages=None):
    if not isinstance(layout, dict) or not isinstance(layout.get('pages'), list):
        raise ValueError('Input layout must contain a pages array.')
    page_count = layout.get('page_count')
    if selected_pages is None and layout.get('selected_pages') is not None:
        selected_pages = layout['selected_pages']
    if selected_pages is not None:
        if (not selected_pages or any(not isinstance(n, int) or n < 1 for n in selected_pages)
                or (isinstance(page_count, int) and any(n > page_count for n in selected_pages))):
            raise ValueError('Selected pages must be valid positive PDF page numbers.')
        selected_pages = sorted(set(selected_pages))
    pages = [page for page in layout['pages']
             if selected_pages is None or page.get('page') in selected_pages]
    margin_repeats = _repeated_margins(pages)
    blocks, page_items, all_ids = [], [], []
    for page in pages:
        page_no = page.get('page')
        if not isinstance(page_no, int) or page_no < 1 or not isinstance(page.get('lines'), list):
            raise ValueError('Each page needs a positive page number and a lines array.')
        lines = page['lines']
        for line in lines:
            if not isinstance(line.get('id'), str) or not isinstance(line.get('text'), str):
                raise ValueError(f'Page {page_no}: every line needs a text and ID.')
            all_ids.append(line['id'])
        ids = []
        for index, group in enumerate(_groups(lines), 1):
            block_id = f'p{page_no}-b{index:04d}'
            flags = []
            if any(_is_margin(page, line) and _margin_fingerprint(line['text']) in margin_repeats for line in group):
                flags.append('repeated_margin_candidate')
            if any(line.get('small_glyph_candidates') for line in group):
                flags.append('small_glyph_requires_visual_review')
            table_ids = sorted({tid for line in group for tid in line.get('candidate_tables', [])})
            if table_ids:
                flags.append('overlaps_table_candidate')
            if page.get('sparse_text'):
                flags.append('sparse_page_requires_review')
            ids.append(block_id)
            blocks.append({'id': block_id, 'type': _kind(group[0]),
                           'text': '\n'.join(line['text'] for line in group),
                           'locator': {'page': page_no, 'bbox': _bbox(group),
                                       'line_ids': [line['id'] for line in group]},
                           'candidate_tables': table_ids, 'flags': flags,
                           'verification': 'unverified'})
        page_items.append({'page': page_no, 'block_ids': ids,
                           'needs_visual_review': bool(page.get('sparse_text') or page.get('error')
                                                       or page.get('replacement_characters')
                                                       or page.get('rotated_characters_excluded')),
                           'sparse_text': bool(page.get('sparse_text')),
                           'error': page.get('error'),
                           'excluded_rotated_characters': page.get('rotated_characters_excluded', 0),
                           'replacement_characters': page.get('replacement_characters', 0)})
    duplicate_lines = sorted(k for k, count in Counter(all_ids).items() if count > 1)
    duplicate_pages = sorted(k for k, count in Counter(p['page'] for p in page_items).items() if count > 1)
    if duplicate_lines or duplicate_pages:
        raise ValueError('Duplicate page or line IDs prevent a reliable source map.')
    present_pages = {p['page'] for p in page_items}
    expected_pages = (selected_pages if selected_pages is not None else
                      list(range(1, page_count + 1)) if isinstance(page_count, int) and 0 <= page_count <= 100000 else [])
    unprocessed = [n for n in expected_pages if n not in present_pages]
    review_pages = sorted(set(unprocessed) | {p['page'] for p in page_items if p['needs_visual_review']})
    return {'schema_version': 'evidence-source-map/v1', 'source_type': 'pdf_layout',
            'source_name': layout.get('source'), 'source_sha256': layout.get('source_sha256'),
            'extraction_status': layout.get('status'), 'page_count': page_count,
            'scope': {'selected_pages': selected_pages},
            'pages': page_items, 'blocks': blocks,
            'coverage': {'extracted_line_count': len(all_ids),
                         'mapped_line_count': sum(len(b['locator']['line_ids']) for b in blocks),
                         'unprocessed_pages': unprocessed, 'pages_needing_review': review_pages},
            'warnings': list(layout.get('warnings', [])) + [
                'Blocks and labels are candidates; all extracted lines remain present.',
                'This inventory does not establish that the PDF text layer is complete or correct.']}


def from_text(source, source_name):
    if not isinstance(source, str):
        raise ValueError('Text source must be a string.')
    blocks = []
    for match in re.finditer(r'(?m)\S[^\r\n]*(?:\r?\n(?![ \t]*\r?\n)[^\r\n]+)*', source):
        number = len(blocks) + 1
        blocks.append({'id': f's{number:05d}', 'type': 'text', 'text': match.group(),
                       'locator': {'char_start': match.start(), 'char_end': match.end()},
                       'flags': [], 'verification': 'unverified'})
    return {'schema_version': 'evidence-source-map/v1', 'source_type': 'text',
            'source_name': source_name,
            'source_sha256': hashlib.sha256(source.encode('utf-8')).hexdigest(),
            'pages': [], 'blocks': blocks, 'coverage': {'segment_count': len(blocks)},
            'warnings': ['Blank separators and surrounding whitespace are not translation segments.']}


def parse_pages(value):
    result = set()
    for piece in value.split(','):
        piece = piece.strip()
        if re.fullmatch(r'\d+', piece):
            result.add(int(piece))
        elif re.fullmatch(r'\d+-\d+', piece):
            start, end = map(int, piece.split('-'))
            if end < start or end - start > 10000:
                raise ValueError('Invalid page range.')
            result.update(range(start, end + 1))
        else:
            raise ValueError('Use page numbers such as 1-3,5.')
    if not result or min(result) < 1 or max(result) > 100000:
        raise ValueError('Page numbers must be positive.')
    return sorted(result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('--type', choices=('layout', 'text'), required=True)
    parser.add_argument('--pages', help='For PDF layout, limit to PDF page indices such as 1-3,5.')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.input.resolve() == args.out.resolve():
            raise ValueError('Output must not overwrite input.')
        text = args.input.read_bytes().decode('utf-8')
        if args.pages and args.type != 'layout':
            raise ValueError('--pages applies only to PDF layouts.')
        result = (from_layout(json.loads(text), parse_pages(args.pages) if args.pages else None)
                  if args.type == 'layout' else from_text(text, args.input.name))
        args.out.parent.mkdir(parents=True, exist_ok=True)
        temporary = args.out.with_name(args.out.name + '.tmp')
        temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
        temporary.replace(args.out)
    except (ValueError, OSError, UnicodeError) as exc:
        sys.exit(f'Source map failed: {exc}')
    print(f"Source map: {len(result['blocks'])} candidate blocks; {args.out}")


if __name__ == '__main__':
    main()
