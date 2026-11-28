#!/usr/bin/env python3
"""Extract page-located lines, using conservative two-column ordering when supported."""
import argparse
import hashlib
import json
import re
import statistics
import sys
from pathlib import Path


def source_hash(path):
    digest = hashlib.sha256()
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def parse_page_ranges(value):
    selected = set()
    for piece in value.split(','):
        piece = piece.strip()
        if re.fullmatch(r'\d+', piece):
            selected.add(int(piece))
        elif re.fullmatch(r'\d+-\d+', piece):
            start, end = map(int, piece.split('-'))
            if end < start or end - start > 10000:
                raise ValueError('Invalid page range.')
            selected.update(range(start, end + 1))
        else:
            raise ValueError('Use page numbers such as 1-3,5.')
    if not selected or min(selected) < 1 or max(selected) > 100000:
        raise ValueError('Page numbers must be positive.')
    return sorted(selected)


def make_lines(words, tolerance=3):
    rows = []
    for word in sorted(words, key=lambda w: (w['top'], w['x0'])):
        if rows and abs(word['top'] - rows[-1][0]['top']) <= tolerance:
            rows[-1].append(word)
        else:
            rows.append([word])
    return rows


def order_page(page):
    horizontal = page.filter(lambda o: o.get('object_type') != 'char' or o.get('upright', True))
    words = horizontal.extract_words(keep_blank_chars=False, use_text_flow=False, x_tolerance=1)
    rows = make_lines(words)
    # Locate a stable empty gutter, which may not coincide with page centre.
    candidates = []
    for x in range(int(page.width * .35), int(page.width * .65), 2):
        crossing = sum(w['x0'] < x < w['x1'] for w in words)
        bins_left = {int(w['top'] // 20) for w in words if w['x1'] < x - 4}
        bins_right = {int(w['top'] // 20) for w in words if w['x0'] > x + 4}
        overlap = len(bins_left & bins_right)
        candidates.append((crossing, abs(x - page.width / 2), x, overlap))
    crossing, _, mid, overlap = min(candidates, default=(0, 0, page.width / 2, 0))
    two_columns = overlap >= 6 and crossing <= max(2, len(words) * .015)
    lines = []
    for row in rows:
        left = [w for w in row if w['x1'] < mid]
        right = [w for w in row if w['x0'] > mid]
        cross = [w for w in row if w['x0'] <= mid <= w['x1']]
        parts = [row]
        gap = min((w['x0'] for w in right), default=mid) - max((w['x1'] for w in left), default=mid)
        if two_columns and left and right and not cross and gap >= 10:
            parts = [left, right]
        for part in parts:
            part.sort(key=lambda w: w['x0'])
            x0 = min(w['x0'] for w in part)
            x1 = max(w['x1'] for w in part)
            lines.append({'text': ' '.join(w['text'] for w in part),
                          'bbox': [round(x0, 1), round(min(w['top'] for w in part), 1),
                                   round(x1, 1), round(max(w['bottom'] for w in part), 1)],
                          'column': ('left' if x1 < mid else 'right' if x0 > mid else 'spanning') if two_columns else 'unknown'})
    if two_columns:
        # Spanning material divides the page into bands. Order each band left then
        # right; preserve full-width text in place. Split only on supported lines.
        spans = sorted([l for l in lines if l['column'] == 'spanning'], key=lambda l: l['bbox'][1])
        ordered, pending = [], [l for l in lines if l['column'] != 'spanning']
        for span in spans:
            before = [l for l in pending if l['bbox'][1] < span['bbox'][1]]
            ordered.extend(sorted(before, key=lambda l: (l['column'] != 'left', l['bbox'][1], l['bbox'][0])))
            pending = [l for l in pending if l not in before]
            ordered.append(span)
        ordered.extend(sorted(pending, key=lambda l: (l['column'] != 'left', l['bbox'][1], l['bbox'][0])))
        lines = ordered
    else:
        lines.sort(key=lambda l: (l['bbox'][1], l['bbox'][0]))
    for i, line in enumerate(lines, 1):
        line['id'] = f'p{page.page_number}-l{i}'
    return lines, two_columns, round(mid, 1) if two_columns else None


def extract_tables(page):
    """Return unverified table candidates with source coordinates and cells."""
    result = []
    for index, table in enumerate(page.find_tables(), 1):
        text_rows = table.extract(x_tolerance=1) or []
        rows = []
        for row_index, row in enumerate(table.rows):
            text_cells = text_rows[row_index] if row_index < len(text_rows) else []
            cells = []
            for column_index, cell in enumerate(row.cells):
                cells.append({'bbox': [round(v, 1) for v in cell] if cell else None,
                              'text': text_cells[column_index] if column_index < len(text_cells) else None})
            rows.append(cells)
        result.append({'id': f'p{page.page_number}-t{index}',
                       'bbox': [round(v, 1) for v in table.bbox],
                       'rows': rows, 'verified': False})
    return result


def mark_small_glyphs(page, lines):
    """Identify potential super/subscripts; geometry is evidence, not interpretation."""
    chars = [c for c in page.chars if c.get('upright', True) and c.get('text', '').strip()]
    for line in lines:
        x0, top, x1, bottom = line['bbox']
        members = [c for c in chars if x0 - .2 <= (c['x0'] + c['x1']) / 2 <= x1 + .2
                   and top - .2 <= (c['top'] + c['bottom']) / 2 <= bottom + .2]
        if len(members) < 4:
            line['small_glyph_candidates'] = []
            continue
        median_size = statistics.median(c['size'] for c in members)
        main = [c for c in members if c['size'] >= median_size * .9]
        baseline = statistics.median(c['bottom'] for c in main) if main else bottom
        small = []
        for c in members:
            if c['size'] < median_size * .9 and abs(c['bottom'] - baseline) >= median_size * .16:
                small.append({'text': c['text'], 'bbox': [round(c[k], 1) for k in ('x0', 'top', 'x1', 'bottom')],
                              'position': 'raised' if c['bottom'] < baseline else 'lowered'})
        line['small_glyph_candidates'] = small


def write_outputs(output_dir, result):
    """Persist a recoverable first pass, even while a long document is running."""
    target = output_dir / 'layout.json'
    temporary = output_dir / 'layout.json.tmp'
    temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(target)
    raw = []
    for page in result['pages']:
        raw.append(f"--- PAGE {page['page']} ---")
        if page.get('error'):
            raw.append(f"[PAGE EXTRACTION FAILED: {page['error']}]")
        raw.extend(f"[{line['id']}] {line['text']}" for line in page['lines'])
    (output_dir / 'raw_pages.txt').write_text('\n'.join(raw) + '\n', encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('pdf', type=Path)
    parser.add_argument('output_dir', type=Path)
    parser.add_argument('--pages', help='Optional PDF page indices such as 1-3,5; defaults to every page.')
    args = parser.parse_args()
    if not args.pdf.is_file():
        parser.error(f'Input file not found: {args.pdf}')
    try:
        import pdfplumber
    except ImportError:
        sys.exit('Missing dependency: install pdfplumber for Python 3.')
    args.output_dir.mkdir(parents=True, exist_ok=True)
    try:
        selected_pages = parse_page_ranges(args.pages) if args.pages else None
    except ValueError as exc:
        parser.error(str(exc))
    result = {'source': args.pdf.name, 'source_sha256': source_hash(args.pdf),
              'selected_pages': selected_pages, 'status': 'in_progress', 'pages': [], 'warnings': [
        'Line order, table candidates and text require visual verification; sparse or garbled text may need OCR. Rotated characters are excluded and require inspection.']}
    try:
        with pdfplumber.open(args.pdf) as pdf:
            result['page_count'] = len(pdf.pages)
            if selected_pages and selected_pages[-1] > result['page_count']:
                raise ValueError('Requested page exceeds the PDF page count')
            for page in pdf.pages:
                if selected_pages is not None and page.page_number not in selected_pages:
                    continue
                try:
                    lines, columns, gutter = order_page(page)
                    mark_small_glyphs(page, lines)
                    text_length = sum(len(line['text']) for line in lines)
                    replacement_count = sum(line['text'].count('\ufffd') for line in lines)
                    rotated_count = sum(not char.get('upright', True) for char in page.chars)
                    tables = []
                    try:
                        tables = extract_tables(page)
                    except Exception as exc:
                        result['warnings'].append(f'Page {page.page_number}: table detection failed: {exc}')
                    for line in lines:
                        x0, top, x1, bottom = line['bbox']
                        center_x, center_y = (x0 + x1) / 2, (top + bottom) / 2
                        line['candidate_tables'] = [t['id'] for t in tables
                            if t['bbox'][0] <= center_x <= t['bbox'][2]
                            and t['bbox'][1] <= center_y <= t['bbox'][3]]
                    result['pages'].append({'page': page.page_number, 'width': page.width,
                        'height': page.height, 'two_column_heuristic': columns, 'gutter_x': gutter,
                        'sparse_text': text_length < 80, 'replacement_characters': replacement_count,
                        'rotated_characters_excluded': rotated_count,
                        'rotated_characters': [{'text': c.get('text', ''), 'bbox': [round(c[k], 1) for k in ('x0', 'top', 'x1', 'bottom')]}
                                               for c in page.chars if not c.get('upright', True)],
                        'candidate_tables': tables, 'lines': lines})
                except Exception as exc:
                    reason = str(exc).strip() or type(exc).__name__
                    result['pages'].append({'page': page.page_number, 'error': reason, 'lines': []})
                    result['warnings'].append(f'Page {page.page_number} failed: {reason}')
                if len(result['pages']) % 5 == 0:
                    write_outputs(args.output_dir, result)
    except Exception as exc:
        reason = str(exc).strip() or type(exc).__name__
        inner = exc.__context__ or exc.__cause__
        if type(exc).__name__ in ('PDFPasswordIncorrect', 'PDFEncryptionError') or type(inner).__name__ in ('PDFPasswordIncorrect', 'PDFEncryptionError'):
            reason = 'PDF is encrypted or requires a password'
        sys.exit(f'PDF could not be processed: {reason}')
    result['status'] = 'partial' if any(p.get('error') for p in result['pages']) or len(result['warnings']) > 1 else 'first_pass_complete'
    write_outputs(args.output_dir, result)
    print(f"Extracted {len(result['pages'])} pages to {args.output_dir}; status: {result['status']}")


if __name__ == '__main__':
    main()
