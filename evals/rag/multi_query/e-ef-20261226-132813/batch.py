from pathlib import Path
exec(Path('/exp/run.py').read_text('utf8').split("print(suite,len(cases)")[0])
raw=rank
calls=[]
def record(pairs):
 scores=raw(pairs)
 calls.append((pairs[:],scores.copy()))
 return scores
rank=record
case=next(c for c in cases if c['id']=='NA4')
k='policy-guangzhou-controlled-airspace-001::chunk-1'
records={}
for g in 'EF':
 calls=[]
 r=one(g,case)
 records[g]=calls[:]
 print(g,len(calls),[len(p) for p,_ in calls],r['aux'][k],r['returned'],flush=True)
target=[]
for idx in range(2):
 e,es=records['E'][idx]
 f,fs=records['F'][idx]
 assert e[0]==f[0]
 index=[e.index(pair) for pair in f]
 alt=[e[i] for i in index]
 assert alt==f
 score=raw(alt)[0]
 alone=raw([e[0]])[0]
 assert abs(score-fs[0])<1e-6
 target.append(dict(input=e[0],E_batch=len(e),F_batch=len(f),E_score=es[0],F_score=fs[0],E_with_F_batch=score,singleton=alone,F_positions_in_E=index))
print('NA4',[(name, sum(a[name] for a in target)/2) for name in ('E_score','F_score','E_with_F_batch','singleton')],flush=True)
Path('/out/batch.json').write_text(json.dumps(target,ensure_ascii=False,indent=2),encoding='utf8')
