"""Source-backed excerpts for Dynamic authors, never a new POI predicate."""
import re
import json
from copy import deepcopy

from task_module.task_types.region_aware.stage3_candidate_builder import _phrase_matches


# Recognize complete UI enumerations, not service words such as "rooms" or
# "check-in" in prose (which may be factual C). Keep original source offsets.
_UI_ENUMERATION = re.compile(
    r'\bDay:\s*Day\s+' + r'\s+'.join(map(str, range(1, 32))) + r'\b'
    r'|\bMonth:\s*Month\s+January\s+February\s+March\s+April\s+May\s+June'
    r'\s+July\s+August\s+September\s+October\s+November\s+December\b'
    r'|\bYear:\s*Year\s+\d{4}(?:\s+\d{4})*\b'
    r'|\bRoom1\s+Adults\s+Children(?:\s+Room\d+\s+Adults\s+Children)+\b'
    r'|\bUse arrow keys to navigate calendar, Enter or Space to select, Escape to close\b',
    re.IGNORECASE,
)


def project_service_evidence(evidence):
    """Remove recognized controls only; never summarize or truncate evidence.

    Retained fragments share the original source records. Their offsets are
    relative to each source's start_char; gaps are omitted UI, not joined prose.
    """
    result = deepcopy(evidence)
    excerpts = []
    for row in result.get('excerpts') or []:
        if 'fragments' in row:
            excerpts.append(row)
            continue
        text = row.get('quote') or ''
        sources = row.get('sources') or []
        # Old evidence without offsets cannot be safely rebound.
        if not sources or not all(isinstance(s.get('start_char'), int)
                                  and s.get('end_char', -1) - s['start_char'] == len(text)
                                  for s in sources):
            excerpts.append(row)
            continue
        cursor = 0
        ranges = []
        for match in _UI_ENUMERATION.finditer(text):
            ranges.append((cursor, match.start()))
            cursor = match.end()
        ranges.append((cursor, len(text)))
        if len(ranges) == 1:
            excerpts.append(row)
            continue
        fragments = []
        for start, end in ranges:
            raw = text[start:end]
            start += len(raw) - len(raw.lstrip())
            end -= len(raw) - len(raw.rstrip())
            if start >= end:
                continue
            fragments.append({'quote': text[start:end],
                              'source_relative_start': start, 'source_relative_end': end})
        if fragments:
            piece = {k: v for k, v in row.items() if k != 'quote'}
            piece['fragments'] = fragments
            if 'matched_phrases' in piece:
                piece['matched_phrases'] = [p for p in piece['matched_phrases']
                    if any(_phrase_matches(p, f['quote']) for f in fragments)]
            # Small controls may cost less than the offset metadata needed to
            # remove them faithfully. In that case retain the original quote,
            # rather than inflate context or discard its source coordinates.
            wire_size = lambda v: len(json.dumps(v, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
            excerpts.append(piece if wire_size(piece) < wire_size(row) else row)
    result['excerpts'] = excerpts
    return result


def service_excerpts(item, documents):
    """Keep matching sentences with adjacent context and exact frozen offsets.

    Recall belongs to the static builder. This projection cannot admit a new
    candidate or infer a service from a keyword. Duplicate passages across pages
    share one quote with all their source references.
    """
    phrases = (item.get('retrieval_matches') or {}).get('service_detail') or []
    excerpts = {}
    for index, document in enumerate(documents):
        text = str(document.get('visible_text') or '')
        spans = [(m.start(), m.end()) for m in re.finditer(r'[^.!?。！？\n]+(?:[.!?。！？]+|\n|$)', text)]
        ranges = []
        for i, (start, end) in enumerate(spans):
            if not any(_phrase_matches(p, text[start:end]) for p in phrases):
                continue
            left, right = spans[max(0, i - 1)][0], spans[min(len(spans) - 1, i + 1)][1]
            if ranges and left <= ranges[-1][1]:
                ranges[-1] = (ranges[-1][0], max(right, ranges[-1][1]))
            else:
                ranges.append((left, right))
        for start, end in ranges:
            raw = text[start:end]
            start += len(raw) - len(raw.lstrip())
            end -= len(raw) - len(raw.rstrip())
            quote = text[start:end]
            if not quote:
                continue
            entry = excerpts.setdefault(quote, {'quote': quote,
                'matched_phrases': [p for p in phrases if _phrase_matches(p, quote)], 'sources': []})
            entry['sources'].append({'document_index': index, 'source_url': document.get('source_url'),
                                     'start_char': start, 'end_char': end})
    return {'retrieval_matches': item.get('retrieval_matches') or {},
            'name_evidence': item.get('name_evidence') or '', 'excerpts': list(excerpts.values())}
