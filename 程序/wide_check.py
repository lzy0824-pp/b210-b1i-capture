"""Blind wide B1I search and held-out verification; SC16 IQ, 8 MS/s, file time."""
from pathlib import Path
import csv
import sys
import json
import time
import numpy as np
from scipy.fft import fft, ifft

from field_code import gen_code_B1I

N = 2000
FS = 8_000_000
T = 12
PRNS = list(range(1,64))
IF_FREQS = (1500000,-1500000,0)
RATE = 2_000_000
DOPPLERS = np.arange(-25000,25001,500)
EPOCHS = (20,40,60,80,100)
# Integrate the code over the same four-sample boxcar used to decimate IQ.
codes = np.array([gen_code_B1I(p)[np.arange(8000)*2046//8000].reshape(-1,4).mean(1) for p in PRNS], np.complex64)
code_f = fft(codes,axis=-1).conj()
index = np.arange(N)[None,:]
dop_bins = np.rint(DOPPLERS/1000).astype(int)
dop_frac = DOPPLERS - dop_bins*1000

def baseband(iq, freq):
    rotor = np.exp(-2j*np.pi*freq*np.arange(iq.shape[1])/FS).astype('complex64')
    return (iq*rotor).reshape(len(iq),N,4).mean(-1)

def load_segment(iq_path, ms):
    count = max(EPOCHS)+T
    a=np.memmap(iq_path,dtype='<i2',mode='r',offset=ms*32000,shape=(count,8000,2))
    return a[:,:,0].astype('float32')+1j*a[:,:,1].astype('float32')

def shift_fft(x, hz):
    frac=hz-np.rint(hz/1000)*1000
    return np.roll(fft(x*np.exp(-2j*np.pi*frac*index/RATE).astype('complex64'),axis=-1),-int(np.rint(hz/1000)),axis=-1)

def blind(x):
    winners=np.zeros((63,3),float)
    for frac in np.unique(dop_frac):
        bins=fft(x[:T]*np.exp(-2j*np.pi*frac*index/RATE).astype('complex64'),axis=-1)
        for fd,k in zip(DOPPLERS[dop_frac==frac],dop_bins[dop_frac==frac]):
            b=np.roll(bins,-k,axis=-1)
            for p in range(0,63,8):
                cor=ifft(b[None,:,:]*code_f[p:p+8,None,:],axis=-1,workers=1)
                power=(cor.real**2+cor.imag**2).mean(1)
                delay=np.argmax(power,axis=-1)
                score=power[np.arange(len(delay)),delay]/power.mean(1)
                w=winners[p:p+8]
                update=score>w[:,0]
                w[update]=np.stack((score,delay,np.full(len(delay),fd)),axis=-1)[update]
    return winners

def evaluate_raw(x,prn,delay,fd):
    local=(int(delay)+np.arange(-3,4))%N
    hit=0; scores=[]; offsets=[]
    for epoch in EPOCHS:
        mat=shift_fft(x[epoch:epoch+T],fd)
        cor=ifft(mat*code_f[prn-1],axis=-1)
        p=(abs(cor)**2).mean(0); local_peak=local[np.argmax(p[local])]
        ratio=p[local_peak]/np.median(p)
        # Local evidence must exceed 4x median (single peak in a pre-specified narrow gate).
        hit+=int(ratio>=4)
        scores.append(round(float(ratio),3)); offsets.append(int(local_peak))
    return hit,scores,offsets

