import csv,json,math,statistics as st,hashlib,collections,zipfile
from pathlib import Path
root=Path(__file__).resolve().parent
prev=root.parent/'e-ef-20261226-132813'
def read(p):return list(map(json.loads,p.read_bytes().splitlines()))
def save(name,table):
 with (root/(name+'.csv')).open('w',encoding='utf-8-sig',newline='') as f: csv.writer(f).writerows(table)
def table(t):return '\n'.join('| '+' | '.join(map(str,r))+' |' for r in [t[0],['---']*len(t[0]),*t[1:]])
def pct(a,b):return f'{a/b:.1%}'
def p95(v):return sorted(v)[math.ceil(.95*len(v))-1]
def core(r):return bool(set(r['gold'])&set(r['returned']))
def cls(r):
 if not r['query']:return '业务命中' if r['expected'] in [c.split('::')[0] for c in r['returned']] else '业务漏答'
 if not r['expected']:return '误放' if r['returned'] else '正确拒答'
 return '核心命中' if core(r) else ('仅非核心' if r['returned'] else '误杀')
names=['F','F1','F2','F3']
suites=['original','numeric']
old={r['id']:r for s in suites for r in read(prev/'run2'/(s+'.jsonl')) if r['mode']=='F' and r['turn']==1}
rows=sum([read(root/'run2'/(s+'.jsonl')) for s in suites],[])
ids=sorted(old);qa=[k for k in ids if old[k]['query']]
d={(r['id'],r['mode']):r for r in rows}
assert len(d)==len(rows)==592 and len(qa)==142
for k in ids:
 a=d[k,'F']
 for key in ['query','expected','gold','status','route','candidates','returned','reason']:assert old[k][key]==a[key],(k,key)
 assert {u:[v['base'],v['question'],v['hit']] for u,v in a['trace'].items() if v['hit']}==old[k]['aux']
 for g in names:
  r=d[k,g]
  assert r['candidates']==a['candidates']
  for i,v in r['trace'].items():
   if g in ['F2','F3'] and i in a['trace']:assert v['raw']==a['trace'][i]['score']
   if v['redo'] and i in d[k,'F1']['trace']:assert v['score']==d[k,'F1']['trace'][i]['score']
m=['范围 方案 TP FN FP TN 查准率 查全率 误杀率 误放行率 核心命中 严格查准率 严格查全率'.split()]
t=['范围 方案 次数 均值ms P50ms P95ms'.split()]
usage=['组别 重排题数 重排候选数 追加复核题数 追加复核候选数 业务命中'.split()]
for name,ks in [('全部问答',qa),('原库问答',[k for k in qa if old[k]['suite']=='original']),('数值扩展',[k for k in qa if old[k]['suite']=='numeric']),('业务',[k for k in ids if not old[k]['query']]),('全部请求',ids)]:
 for g in names:
  rs=[d[k,g] for k in ks];v=[r['ms'] for r in rs]
  t.append([name,'E-'+g,len(v),*[round(x,2) for x in (st.mean(v),st.median(v),p95(v))]])
  if name=='全部请求':
   count=[sum(s['redo'] for s in r['trace'].values()) for r in rs]
   usage.append(['E-'+g,sum(bool(r['trace']) for r in rs),sum(len(r['trace']) for r in rs),sum(bool(x) for x in count),sum(count),sum(cls(r)=='业务命中' for r in rs)])
  if name in ['业务','全部请求']:continue
  tp,fn,fp,tn=[sum((bool(r['expected']),bool(r['returned']))==pair for r in rs) for pair in [(1,1),(1,0),(0,1),(0,0)]]
  n=tp+fn;h=sum(core(r) for r in rs if r['expected'])
  m.append([name,'E-'+g,tp,fn,fp,tn,pct(tp,tp+fp),pct(tp,n),pct(fn,n),pct(fp,tn+fp),h,pct(h,tp+fp),pct(h,n)])
detail=[['题号','问题','标注分片']+[g+x for g in names for x in ['分类','分片','ms','追加单条数']]]
delta=[['题号','问题']+names]
for k in ids:
 a=old[k];line=[k,a['query'],'、'.join(a['gold'])]
 for g in names:
  r=d[k,g];line.extend([cls(r),'、'.join(r['returned']),r['ms'],sum(v['redo'] for v in r['trace'].values())])
 detail.append(line)
 if len(set(cls(d[k,g]) for g in names))>1:delta.append([k,a['query'],*[cls(d[k,g]) for g in names]])
for name,x in [('混淆矩阵',m),('耗时',t),('逐题对比',detail),('判断变化',delta),('复核量',usage)]:save(name,x)
print(*[table(x) for x in [m[:5],t[:5],usage,delta]],sep='\n')
