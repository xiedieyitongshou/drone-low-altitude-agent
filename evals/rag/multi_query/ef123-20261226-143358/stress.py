from pathlib import Path
exec(Path('/exp/run.py').read_text('utf8').split('for g in modes:')[0])
out=Path('/out')
rows=list(map(json.loads,(out/(suite+'.jsonl')).read_bytes().splitlines()))
assert len(rows)==len(cases)*4
# Collect real query/document and query/alias pairs. No synthetic negatives.
byid={k:body for body,k in bybody.items()}
original_one=one
rawrank=rank
allpairs=[{},{}]
for r in rows:
 for group in r['calls']:
  for k in group['keys']:
   a=r['trace'][k]
   allpairs[0][r['id'],k]=(group['q'],byid[k])
   if a['hit']:allpairs[1][r['id'],k]=(group['q'],a['hit'])
print('pair counts',list(map(len,allpairs)),flush=True)
mixed={}
for i,pool in enumerate(allpairs):
 keys=list(pool)
 random.Random(623+i).shuffle(keys)
 values=rawrank([pool[k] for k in keys])
 mixed.update({(k,i):x for k,x in zip(keys,values)})
print('regrouped',suite,flush=True)
single={}
four={}
def calculate(data,is_single):
 if not data:return []
 # Match by candidate position rather than text alone for repeated question texts.
 idx=0 if data[0][1] in bybody else 1
 if is_single:
  for pair in data:
   if pair not in single:single[pair]=rawrank([pair])[0]
  return [single[pair] for pair in data]
 if layout=='four':
  key=tuple(data)
  if key not in four:
   scores=[None]*len(data)
   for j in range(2):
    ii=list(range(j,len(data),2))
    for start in range(0,len(ii),4):
     block=ii[start:start+4]
     for u,v in zip(block,rawrank([data[i] for i in block])):scores[u]=v
   four[key]=scores
  return four[key][:]
 assert layout=='mixed'
 # All IDs inside a query that share a given text must use the same question.
 result=[]
 for pair in data:
  ids=lookup[idx].get((cid,pair),[])
  assert len(ids)==1,(cid,idx,pair,ids)
  result.append(mixed[((cid,ids[0]),idx)])
 return result
lookup=[{},{}]
for i,pool in enumerate(allpairs):
 for (cid,k),pair in pool.items():lookup[i].setdefault((cid,pair),[]).append(k)
# Single scores are measured again, independently from the timed baseline.
def rank(data):
 assert len(data)==1
 return calculate(data,True)
with (out/(suite+'-stress.jsonl')).open('x') as f:
 for j,c in enumerate(cases):
  cid=c['id']
  for layout in ['four','mixed']:
   for g in modes:
    r=original_one(g,c)
    r.pop('ms')
    r['layout']=layout
    print(json.dumps(r,ensure_ascii=False),file=f,flush=True)
  if (j+1)%20==0:print('stress',suite,j+1,flush=True)
print('complete',suite,flush=True)
