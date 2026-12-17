"""Rerank captured local candidates in memory, keeping human decisions separate."""
import argparse
from collections import Counter, defaultdict
from difflib import SequenceMatcher
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import subprocess
import sys
from time import perf_counter
import unicodedata

import numpy as np


def encode(path):
    started = perf_counter()
    import torch
    from transformers import AutoModel, AutoTokenizer
    torch.set_num_threads(1)
    tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True)
    model = AutoModel.from_pretrained(path, local_files_only=True, use_safetensors=True).eval()
    texts = json.load(sys.stdin)
    with torch.inference_mode():
        def batch(lines):
            inputs = tokenizer(lines, padding=True, truncation=True, max_length=128, return_tensors='pt')
            mask = inputs.attention_mask.unsqueeze(-1)
            pooled = (model(**inputs).last_hidden_state * mask).sum(1) / mask.sum(1)
            return torch.nn.functional.normalize(pooled).numpy()
        batch(texts[:1])
        cold = perf_counter()
        matrix = np.vstack([batch(texts[i:i+32]) for i in range(0,len(texts),32)])
    print(json.dumps(dict(cold_s=cold-started, warm_s=perf_counter()-cold, count=len(matrix),
                          bytes=matrix.nbytes, peak_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)),
          file=sys.stderr)
    sys.stdout.buffer.write(matrix.astype('<f4', copy=False).tobytes())


def normalize(text):
    plain = ''.join(c for c in unicodedata.normalize('NFKD', text.casefold()) if not unicodedata.combining(c))
    return ' '.join(re.findall(r'\w+',plain))


def unique(scores):
    if not scores:
        return None
    best = max(scores)
    return scores.index(best) if scores.count(best)==1 else None


def evaluate(database, path):
    from experiments.audio_lab_tools.audio import encoder_assets
    from yt_playlist.library.local_identification import filename_selection
    from yt_playlist.repos.local_sources import load
    from .recommendation_library import snapshot

    metadata = json.loads(path.with_suffix('.json').read_text())
    if metadata['sha'] != '1110a243fdf4706b3f48f1d95db1a4f5529b4d41':
        raise ValueError('Unexpected text encoder revision')
    files = {item['rfilename']:item for item in metadata['siblings']}
    for name in ('config.json','model.safetensors','tokenizer.json','tokenizer_config.json',
                 'special_tokens_map.json','vocab.txt'):
        item = files[name]
        raw = (path/name).read_bytes()
        valid = (hashlib.sha256(raw).hexdigest() == item['lfs']['sha256'] if item.get('lfs') else
                 hashlib.sha1(f'blob {len(raw)}\0'.encode()+raw).hexdigest() == item['blobId'])
        if not valid:
            raise ValueError('Unexpected encoder file ' + name)
    with snapshot(database) as reader:
        local = load(reader.conn, 0)['files']
    cases, texts, counts = [], [], defaultdict(Counter)
    def add(row):
        texts.append(' '.join(str(row.get(k) or '') for k in ('artist','title','album','disambiguation')).strip())
        return len(texts)-1
    for row in local.values():
        decision = row.get('identification') or {}
        matcher = decision.get('matcher')
        source = {'musicbrainz-confirmed-v1':'confirmed', 'acoustid-musicbrainz-v1':'single_fingerprint'}.get(matcher)
        if not source:
            counts['excluded']['derived' if matcher else 'unresolved'] += 1
            continue
        candidates = (row.get('identity_evidence') or {}).get('candidates', [])
        source_counts = counts[source]
        source_counts['queries'] += 1
        if not candidates:
            source_counts['no_retained_list'] += 1
            continue
        source_counts['candidates'] += len(candidates)
        truth = decision['recording_id']
        if not any(item['recording_id']==truth for item in candidates):
            source_counts['missing_target'] += 1
            continue
        source_counts['retrieved'] += 1
        cases.append((source,row,candidates,truth,add(row),[add(c) for c in candidates]))
    output = subprocess.check_output([encoder_assets.PYTHON, '-B', __file__, '--encode', path],
        input=json.dumps(texts).encode(),env=dict(os.environ, HF_HOME=str(path.parent/'hf-cache'),
           TRANSFORMERS_OFFLINE='1', HF_HUB_OFFLINE='1', TOKENIZERS_PARALLELISM='false'))
    vectors = np.frombuffer(output, '<f4').reshape(len(texts), 384)
    timings = Counter()
    for source,row,candidates,truth,q,ids in cases:
        start = perf_counter()
        current = filename_selection(candidates,row)
        matched = perf_counter()
        text = unique([SequenceMatcher(None,normalize(texts[q]),normalize(texts[i])).ratio() for i in ids])
        compared = perf_counter()
        encoded = unique(list(vectors[ids] @ vectors[q]))
        timings.update(matcher=matched-start, normalized=compared-matched, cached=perf_counter()-compared)
        for name, pick in [('current',current), ('normalized',None if text is None else candidates[text]),
                           ('encoder',None if encoded is None else candidates[encoded])]:
            outcome = 'unresolved' if pick is None else 'correct' if pick['recording_id']==truth else 'incorrect'
            counts[source][name+'_'+outcome] += 1
    return dict(outcomes=counts, seconds=timings)


if __name__=='__main__':
    if sys.argv[1:2] == ['--encode']:
        encode(Path(sys.argv[2]))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument('database',type=Path)
        parser.add_argument('model',type=Path)
        args = parser.parse_args()
        print(json.dumps(evaluate(args.database,args.model)))
