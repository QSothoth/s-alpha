"""Read-only adapters for frozen recognition models; date-sized feature blocks."""
from collections import Counter
import importlib.util
import mmap

import numpy as np

from studies.martin_luk import rflow_likelihood as L


def profile(values, model):
    profiles = model.get('profiles', [model])
    scores = np.zeros((len(profiles), len(next(iter(values.values())))))
    for k, dim in enumerate(model['dimensions']):
        x = values[dim['name'], dim['offset']]
        bins = np.searchsorted(dim['edges'], x, side='left')
        for p, part in enumerate(profiles):
            scores[p] += np.where(np.isfinite(x), np.log(np.asarray(part['dimensions'][k]['ratio'])[bins]), 0.)
    for p, part in enumerate(profiles):
        scores[p] += part.get('prior', 0.)
    return scores.max(axis=0)


def build(context, capacity, read):
    """Fit-year models stay fixed on both sides of the annual parameter transfer."""
    root = capacity/'studies/martin_luk'
    cap1, cap2 = root/'flow/rounds/CAP1', root/'flow/rounds/CAP2'
    old = np.load(context['flow']/'rounds/R028/work/likelihood-features.npy', mmap_mode='r')
    extra = np.load(cap1/'work/features.npy', mmap_mode='r')
    membership = np.load(cap1/'work/membership.npy', mmap_mode='r')
    new = np.load(cap2/'work/features.npy', mmap_mode='r')
    first = read(cap1/'inputs.json'); second = read(cap2/'inputs.json')
    ei = {n:i for i,n in enumerate(first['extra_names'])}
    ni = {n:i for i,n in enumerate(second['new_names'])}
    base = read(context['flow']/'rounds/R028/parameters.json')['models']['crossfit']
    one = read(cap1/'selected-models.json')['C063']
    two = read(cap2/'work/L010-full-models.json')
    cluster = read(cap1/'cluster-models.json')['C063']
    cluster2 = read(cap2/'work/L010-cluster-model.json')
    rank_cluster = read(cap2/'work/B000-cluster-model.json')['legacy']
    spec = importlib.util.spec_from_file_location('js1_frozen_cap2_models', root/'cap2_models.py')
    models = importlib.util.module_from_spec(spec); spec.loader.exec_module(models)
    A = context['A']; n,m = A['close'].shape
    assert old.shape[:2] == membership.shape == (n,m) and extra.shape[1:] == new.shape[1:] == (n,m)
    result = {}
    for fold in ('2024','2025','cluster'):
        legacy = base['2025' if fold=='2024' else '2024']['10'] if fold!='cluster' else rank_cluster
        p1 = one[fold] if fold!='cluster' else cluster
        p2 = two[fold] if fold!='cluster' else cluster2
        ranks = np.full((n,m),np.nan,np.float32)
        legacy_scores = np.full((n,m),np.nan,np.float32)
        basic = np.zeros((n,m),bool)
        for d in range(1,n):
            if str(A['days'][d])[:4] not in ('2024','2025'):
                continue
            s = L.score_rows(old[d],old[d-1],legacy)
            ids = np.flatnonzero(old[d,:,L.FI['basic']]==1)
            ordered = ids[np.lexsort((ids,-s[ids]))]
            ranks[d,ordered] = np.arange(1,len(ordered)+1)
            legacy_scores[d] = s
            basic[d,ids] = True
            old._mmap.madvise(mmap.MADV_DONTNEED)
        grids = dict(likelihood=legacy_scores,C063=np.full((n,m),np.nan,np.float32),
                     CAP2_L010=np.full((n,m),np.nan,np.float32))
        for d in range(1,n):
            ids = np.flatnonzero(basic[d])
            if not len(ids):
                continue
            top = np.flatnonzero(ranks[d]<=10)
            counts = Counter(map(int,membership[d,top]))
            def values(name, offset):
                if name in L.FI:
                    return np.asarray(old[d+offset,ids,L.FI[name]])
                if name=='cap_rank_improvement':
                    return ranks[d-5,ids]-ranks[d,ids] if d>=5 else np.full(len(ids),np.nan)
                if name=='cap_cluster_top':
                    return np.array([counts[int(k)] for k in membership[d,ids]])
                if name in ni:
                    return np.asarray(new[ni[name],d,ids])
                return np.asarray(extra[ei[name],d,ids])
            v = {(c['name'],c['offset']):values(c['name'],c['offset']) for c in p1['dimensions']}
            grids['C063'][d,ids] = profile(v,p1)
            info = p2['info']
            raw = np.column_stack([values(*second['views'][i]) for i in info['columns']])
            pp = {k:np.asarray(v) for k,v in info['preprocess'].items()}
            z = models.transform(pp,raw)
            # Runtime admission never knows a future positive's group label. Strictly prior
            # training anchors are the only kNN references, as on a deployment date.
            if info['drop']!='similarity':
                neighbors = models.knn(z,np.full(len(ids),d),np.asarray(info['refs']),np.asarray(info['refds']))
                z = np.column_stack((z,neighbors)).astype(np.float32)
            pm = dict(p2,beta=np.asarray(p2['beta']))
            grids['CAP2_L010'][d,ids] = models.predict(pm,z)
            for a in (old,extra,new,membership):
                a._mmap.madvise(mmap.MADV_DONTNEED)
        result[fold] = dict(scores=grids,basic=basic)
        print('scores',fold,flush=True)
    return result
