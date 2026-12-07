"""Local-only retrieval features for screenshots; no chat text or network I/O."""
from collections import Counter, defaultdict
from functools import cached_property
import re
import unicodedata

# Chinese short phrases survive wrapping; Latin words and unit-qualified
# quantities are stronger anchors when a report has been reworded.
HAN = re.compile(r'[\u3400-\u9fff]+')
ANCHOR = re.compile(
    r'(?<![a-z0-9])(?:[@]?[a-z][a-z0-9_]{2,}|'
    r'\d+(?:\.\d+)?\s*(?:多\s*)?(?:美元|小时|分钟|个月|天|万|%))(?![a-z0-9])'
)
RARE_DF = 15
TOP = 3


def clean_lines(lines):
    normalized = [' '.join(''.join(
        c if c.isprintable() else ' ' for c in unicodedata.normalize('NFKC', line)
    ).casefold().split()) for line in lines]
    return '\n'.join(line for line in normalized if any(c.isalnum() for c in line))


def terms(text):
    joined = text.replace('\n', '')
    return frozenset(
        ['p:'+word[i:i+3] for word in HAN.findall(joined) for i in range(len(word)-2)]
        + ['a:'+re.sub(r'\s|多', '', word) for word in ANCHOR.findall(text)]
    )


class Features:
    """Per-document features cached on decoded history items, not persisted twice."""

    @cached_property
    def shingles(self):
        return frozenset(self.fp['ocr']) if self.fp else frozenset()

    @cached_property
    def keywords(self):
        return terms(self.ocr_text or '')


def content_matches(image, history):
    """Find low-frequency overlap with rolling corpus DF, including UI templates.

    The two outputs are recall channels, not proof of identity. Term matches
    require multiple independent anchors or several shared text fragments.
    """
    shingles, keywords = image.shingles, image.keywords
    sh_df, kw_postings = Counter(), defaultdict(list)
    for i, old in enumerate(history):
        sh_df.update(shingles.intersection(old.shingles))
        for keyword in keywords.intersection(old.keywords):
            kw_postings[keyword].append(i)
    rare = {sh for sh, freq in sh_df.items() if freq <= RARE_DF}
    kw = defaultdict(Counter)
    for keyword, hits in kw_postings.items():
        if len(hits) <= RARE_DF:
            for i in hits:
                kw[i][keyword[:1]] += 1
    for i, old in enumerate(history):
        match = len(rare.intersection(old.shingles))
        # Divide by all shingles on the shorter side, not just the surviving
        # shared features (which would overstate coverage for generic layouts).
        coverage = match / max(1, min(len(shingles), len(old.shingles)))
        votes = kw.get(i, {})
        anchors, phrases = votes.get('a', 0), votes.get('p', 0)
        channels = {}
        if match >= 42 and coverage >= .30:
            channels['containment'] = (coverage, match)
        if (anchors >= 3 and phrases >= 6) or (anchors >= 1 and phrases >= 22) or phrases >= 38:
            channels['keywords'] = (min(anchors, 8)*4+phrases, anchors)
        if channels:
            yield old, channels
