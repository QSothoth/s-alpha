"""Completed daily-close selling signals, without ledger or segment inputs."""
import numpy as np


def signals(A):
    close, ema9, adr = A['close'], A['e9'], A['adr']
    turnover = A['_stage_panel']['turnover']
    volume_high = np.zeros(close.shape,dtype=bool)
    stretched = np.zeros(close.shape,dtype=bool)
    # Bounded slices keep working memory independent of the universe squared.
    for d in range(1,len(close)):
        with np.errstate(all='ignore'):
            stretched[d] = (np.isfinite(adr[d-1]) & (adr[d-1]>0) &
                ((close[d]/ema9[d]-1)*100 >= 3*adr[d-1]) & (close[d]>close[d-1]))
        if d<252:
            continue
        for start in range(0,close.shape[1],64):
            end=start+64
            history=turnover[d-252:d,start:end]
            prices=close[d-20:d,start:end]
            volume_high[d,start:end]=(np.isfinite(history).all(axis=0) &
                np.isfinite(prices).all(axis=0) &
                (turnover[d,start:end]>np.max(history,axis=0)) &
                (close[d,start:end]>=np.max(prices,axis=0)) &
                (close[d,start:end]>ema9[d,start:end]))
    return dict(strength_volume=volume_high,strength_stretch=stretched)
