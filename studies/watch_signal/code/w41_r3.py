"""W41 preregistered fixed regime, clock, horizon and ATR exit rules."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path

import w41_data as w
from w41_signals import difference, ge, gt, pack

STUDY = Path(__file__).resolve().parents[1]
NOTES = STUDY / 'notes'
CONFIG = NOTES / 'W41_FROZEN_R3_CONFIG.json'
FAMILIES = ('BW', 'BF', 'SW', 'SF', 'SX')
SIDES = (1, 1, -1, -1, -1)
PRIORITY = (3, 4, 1, 2, 0)
TIMES = ('10:30:00', '14:30:00')
NAMES = {
    'BW': ('机构 Put 墙托底', '三日 Put 相对 Call 净沉淀，趋势回踩后重回 VWAP 上方'),
    'BF': ('回踩资金与低波 Call 共振', '主力及超大单净流入，Call 持仓两日增长且隐波折价'),
    'SW': ('高位备兑与退保破位', '震荡高位 Call 墙或非牛市 Call 退保并增持 Put，午后转弱'),
    'SF': ('空头资金出逃与 Put 增仓', '弱市跌破均线，主力与超大单流出且 Put 增仓'),
    'SX': ('交割前夕结算脉冲', '震荡市午后备兑压力或空头市早盘近端 Put 放量'),
}


def signal_code(family, grade):
    code = family + str(grade)
    if family not in FAMILIES or len(code) != 3 or code[0] not in 'BS' or code[1] not in 'WFX' or code[2] not in '12':
        raise ValueError(f'Unknown R3 code {code}')
    return code


def configuration(merged=()):
    clocks = (TIMES[0], TIMES[0], TIMES[1], TIMES[0], {'DOWN': TIMES[0], 'RANGE': TIMES[1]})
    return {k:dict(side=SIDES[i], horizon_sessions=4 if i < 2 else 3, stop='ATR_12',
                   checkpoint=clocks[i], merged=i in merged,
                   codes=[signal_code(k,g) for g in ((1,) if i in merged else (1,2))])
            for i,k in enumerate(FAMILIES)}


def options(rows, obs, baseline):
    if len(rows) != 4 or any(r is None for r in rows):
        return (0,)*5
    old, prev2, prev, row = rows
    iv,hv = obs.get('iv'),obs.get('hv')
    if not ge(row.get('tot_vol'),100) or iv is None or not gt(hv,0) or baseline.get('otm_cv') is None:
        return (0,)*5
    cv,pv = row.get('otm_cv'),row.get('otm_pv')
    c,p = row.get('tot_oi_c'),row.get('tot_oi_p')
    pc = prev.get('tot_oi_c')
    c3,p3 = difference(c,old.get('tot_oi_c')),difference(p,old.get('tot_oi_p'))
    pmc = (p3-c3)/(c+p+100.) if c3 is not None and p3 is not None else None
    skew = difference(row.get('iv_c5'),row.get('iv_p5'))
    ds = difference(skew,difference(prev.get('iv_c5'),prev.get('iv_p5')))
    c2 = gt(c,prev2.get('tot_oi_c'))
    put_growth = gt(p,prev.get('tot_oi_p'))
    def above(key,index):
        band = baseline.get(key)
        return band is not None and gt(row.get(key),band[index])
    c50,c75,p50 = above('otm_cv',0),above('otm_cv',1),above('otm_pv',0)
    bw = ge(pmc,.025) and iv-hv <= 2 and ge(ds,0)
    bf = c2 and c50 and iv <= hv and ge(ds,0)
    wall = c2 and c75 and pv is not None and ge(cv,1.3*pv) and iv >= hv and ge(0,ds)
    unwind = (prev.get('has_1dte') == 0 and gt(pc,0) and gt(-.01*pc,difference(c,pc))
              and gt(0,row.get('tot_cd')) and put_growth and p50)
    sf = gt(row.get('tot_pd'),0) and put_growth and p50 and ge(0,skew) and iv <= 1.15*hv
    expiry = row.get('has_1dte') == 1
    sx_range = expiry and c75 and gt(cv,pv) and iv >= hv and ge(0,ds)
    sx_down = expiry and above('s_otm_pv',1) and gt(row.get('s_otm_pd'),0) and gt(pv,cv)
    return (pack(bw,upgrade_a=bw and ge(pmc,.04) and iv<=hv,upgrade_b=bw and iv<hv),
            pack(bf,upgrade_a=bf and c75 and iv<=.90*hv),
            pack(wall,unwind,unwind,wall and cv>=2*max(1,pv)),
            pack(sf,upgrade_a=sf and iv<hv and ge(-1,ds)),
            pack(sx_range,sx_down,sx_range and cv>=1.5*pv,sx_down and pv>=1.5*cv))


@dataclass(frozen=True, slots=True)
class Spot:
    day: str
    prior: str
    close: float
    ma20: float | None
    atr: float
    pullback: float | None
    near: bool
    rally: bool
    main: float | None
    super_flow: float | None
    regime: str
    breadth: float


def context(day,calendar,i,daily,atr,features,hk,market):
    prior = calendar[i-1]
    w.require_available(prior,day+' 09:30:00',calendar)
    obs = features.get(prior,{})
    rows = [hk.get(d) for d in calendar[i-4:i]]
    opt = (options(rows,obs,w.hkex_baselines(prior,calendar,hk)) if all(rows) else (0,)*5)
    if market.label is None or prior not in daily or not gt(atr,0):
        return opt,atr,None
    close = daily[prior].close
    hist = [daily.get(d) for d in calendar[max(0,i-20):i]]
    ma = sum(b.close for b in hist)/20 if len(hist)==20 and all(hist) else None
    five = hist[-5:]
    pull,near,rally = None,False,False
    if len(five)==5 and all(five):
        pull = max(b.high for b in five)-close
        near = close >= max(b.close for b in five)-.4*atr
        rally = close-min(b.low for b in five) >= 1.5*atr
    return opt,atr,Spot(day,prior,close,ma,atr,pull,near,rally,obs.get('main_in_flow'),
                        obs.get('super_in_flow'),market.label,market.breadth)


def spot_masks(a,bar,vwap,calendar):
    w.require_available(a.prior,bar.ts,calendar)
    if bar.ts[:10] != a.day or bar.ts[11:] not in TIMES:
        raise ValueError('Invalid R3 checkpoint')
    px,prev,reg = bar.close,a.close,a.regime
    neg,pos = gt(0,a.main),gt(a.main,0)
    weak = px<vwap and px<prev
    if bar.ts[11:] == TIMES[0]:
        long = ((reg=='UP' or (reg=='RANGE' and ge(a.breadth,.50))) and gt(prev,a.ma20)
                and px>vwap and px<=prev*1.025)
        bw = long and ge(a.pullback,.6*a.atr)
        bf = long and ge(a.pullback,.5*a.atr) and pos and gt(a.super_flow,0)
        sf = reg=='DOWN' and weak and gt(a.ma20,prev) and neg and gt(0,a.super_flow)
        sx = reg=='DOWN' and weak
        return (pack(bw,upgrade_a=bw,upgrade_b=bw and pos),pack(bf,upgrade_a=bf),0,
                pack(sf,upgrade_a=sf),pack(False,sx,False,sx and neg))
    wall = reg=='RANGE' and a.near and gt(prev,a.ma20) and weak
    unwind = reg!='UP' and a.rally and weak
    sx = reg=='RANGE' and a.near and px<vwap
    return (0,0,pack(wall,unwind,unwind,wall and neg),0,pack(sx,upgrade_a=sx and (px<prev or neg)))


def digest(spec):
    content = {k:v for k,v in spec.items() if k!='config_sha256'}
    return hashlib.sha256(json.dumps(content,ensure_ascii=False,sort_keys=True,
                                    separators=(',',':')).encode('utf-8')).hexdigest()


def sources():
    paths = ('notes/W41_PREREG_R3_CN.md','code/w41_data.py','code/w41_signals.py',
             'code/w41_system.py','code/w41_r3.py','code/w41_validate.py','code/w41_discovery_proto.py',
             'code/signal_verify_v2.py')
    return {p:hashlib.sha256((STUDY/p).read_bytes()).hexdigest() for p in paths}


R3_PIN = 'ba994c9a10ea5706263c1ea6cd3fd6f87ef2aacb19560e44de68298131d83d21'
AUDIT_SOURCES = NOTES/'W41_R3_AUDIT_SOURCES.json'


def verify_sources(spec):
    audit = json.loads(AUDIT_SOURCES.read_text(encoding='utf-8'))
    if audit['r3_config_sha256']!=R3_PIN:
        raise w.StageIsolationError('Unknown audit source manifest')
    for name,original in spec['source_sha256'].items():
        change = audit['replacements'].get(name)
        if change and change['original']!=original:
            raise w.StageIsolationError(f'Unknown original source: {name}')
        expected = change['corrected'] if change else original
        if hashlib.sha256((STUDY/name).read_bytes()).hexdigest()!=expected:
            raise w.StageIsolationError(f'Frozen source mismatch: {name}')


def frozen():
    spec = json.loads(CONFIG.read_text(encoding='utf-8'))
    if digest(spec)!=R3_PIN or spec['config_sha256']!=R3_PIN:
        raise w.StageIsolationError('Frozen R3 config mismatch')
    verify_sources(spec)
    return spec


if __name__ == '__main__':
    from w41_validate import discover
    discover()
