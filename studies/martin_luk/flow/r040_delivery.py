"""Report already-validated R040 failures without replacing the selected candidates."""
import gc
import resource

from studies.martin_luk.flow import r040_fit as F

Q, OUT = F.Q, F.OUT


def main():
    result = Q.read(OUT/'results.json')
    validation = Q.read(OUT/'validation.json')
    ordered = [r for r in validation['checks'] if r['train'] in ('2024','2025') and r['id'] not in result['cases']]
    ordered.sort(key=lambda r:(-r['normalized_improvement'],r['id']))
    selected = ordered[:max(0,3-len(result['cases']))]
    if not selected:
        Q.write('diagnostic_results.json',dict(cases={},note='No failed delivery controls needed'))
        return
    context = F.prepare(Q.setup())
    cases, prefixes = {}, []
    for candidate in selected:
        profiles = {}
        for lev in ('L1','L2','L2.8'):
            levels = {}
            for level in (1,2):
                ac,rules,book,_ = F.run_account(context,candidate['theta'],lev,level)
                row = F.detailed(context['A'],context['snap'],context['cfg'],ac,rules,book)
                if lev=='L2.8' and level==2:
                    for cut in ('2025-09-30','2025-10-15'):
                        prefixes.append(dict(candidate=candidate['id'],**F.prefix(context,candidate['theta'],ac,cut)))
                del ac,book
                levels[str(level)] = row
            levels['0'] = F.zero_account(context,candidate['theta'],lev)
            profiles[lev] = levels
            gc.collect()
        cases[candidate['id']] = dict(theta=candidate['theta'],validation=candidate,profiles=profiles,
            qualified=False,rejection=result['rejected'].get(candidate['id'],dict(reason='sealed cross-year validation failed')))
        Q.write('diagnostic_results.json',dict(cases=cases,prefixes=prefixes,
            peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))
        print('diagnostic delivery',candidate['id'],profiles['L2.8']['2']['score']['score'],flush=True)


if __name__=='__main__':
    main()
