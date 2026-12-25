import time, subprocess, asyncio, collections, sys, traceback, atexit
S=collections.Counter(); N=collections.Counter()
def where(skip=2):
    f=sys._getframe(skip)
    while f and ('/tests/' not in f.f_code.co_filename and 'obsidian_mobile_debug' not in f.f_code.co_filename): f=f.f_back
    return f"{f.f_code.co_filename.rsplit('/',1)[1]}:{f.f_lineno} {f.f_code.co_name}" if f else '?'
_s=time.sleep
def sleep(x):
    k='sleep '+where(); t=time.monotonic(); _s(x); S[k]+=time.monotonic()-t; N[k]+=1
time.sleep=sleep
_r=subprocess.run
def run(*a,**k):
    kk='run '+where(); t=time.monotonic()
    try: return _r(*a,**k)
    finally: S[kk]+=time.monotonic()-t; N[kk]+=1
subprocess.run=run
_a=asyncio.sleep
async def asleep(x,*a):
    k='asleep '+where(); t=time.monotonic(); r=await _a(x,*a); S[k]+=time.monotonic()-t; N[k]+=1; return r
asyncio.sleep=asleep
import obsidian_mobile_debug.terminal as T
_e=T.end_session
def es(*a,**k):
    t=time.monotonic(); r=_e(*a,**k); S['end_session total']+=time.monotonic()-t; N['end_session total']+=1; return r
T.end_session=es
def pytest_terminal_summary(terminalreporter):
    for k,v in S.most_common(25): terminalreporter.write_line(f"{v:7.2f}s n={N[k]:4d} {k}")
