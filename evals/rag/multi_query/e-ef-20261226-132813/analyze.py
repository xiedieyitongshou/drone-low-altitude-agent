import csv,json,statistics as st,math,hashlib,zipfile
from pathlib import Path
root=Path(__file__).resolve().parent
prev=root.parent/'e-e-20261226-115557'
def read(p):return list(map(json.loads,p.read_bytes().splitlines()))
def save(title,data):
 with (root/(title+'.csv')).open('w',encoding='utf-8-sig',newline='') as f:csv.writer(f).writerows(data)
def table(t):return '\n'.join('| '+' | '.join(map(str,r))+' |' for r in [t[0],['---']*len(t[0]),*t[1:]])
def pct(x,n):return f'{x/n:.1%}'
def rank(r):
 return next((i for i,s in enumerate(r['candidates'][0],1) if s in r['gold']),None)
def core(r):return bool(set(r['gold'])&set(r['returned']))
def cls(r):
 if not r['query']:return '业务命中' if r['expected'] in [c.split('::')[0] for c in r['returned']] else '业务漏答'
 if not r['expected']:return '误放' if r['returned'] else '正确拒答'
 return '核心命中' if core(r) else ('仅非核心' if r['returned'] else '误杀')
suites=['original','numeric']
rows=sum([read(root/'run2'/(s+'.jsonl')) for s in suites],[])
old={r['id']:r for s in suites for r in read(prev/'run2'/(s+'.jsonl')) if r['mode']=='E'}
d={(r['id'],r['mode'],r['turn']):r for r in rows}
assert len(rows)==len(d)==592 and len(old)==148
ids=sorted(old)
for k in ids:
 for g in 'EF':
  a=d[k,g,1];b=d[k,g,2]
  assert all(v==b[j] for j,v in a.items() if j not in ['ms','turn'])
  assert a['candidates'] and a['query']==old[k]['query'] and a['expected']==old[k]['expected']
  if g=='F':assert not a['hits']
  else:assert all(a[j]==v for j,v in old[k].items() if j!='ms')
 for c in d[k,'E',1]['aux'].keys()&d[k,'F',1]['aux'].keys():
  assert d[k,'E',1]['aux'][c][2]==d[k,'F',1]['aux'][c][2]
m=['范围 组别 TP FN FP TN 查准率 查全率 误杀率 误放行率 核心命中 严格查准率 严格查全率'.split()]
t=['范围 组别 次数 均值ms P50ms P95ms 第一轮均值 第二轮均值'.split()]
rec=['范围 组别 可答题 首轮Top1 首轮Top3 首轮候选命中 最终核心命中 触发问法复核题数含负题'.split()]
for name,ks in [('全部问答',[k for k in ids if old[k]['query']]),('原库问答',[k for k in ids if old[k]['query'] and old[k]['suite']=='original']),('数值扩展',[k for k in ids if old[k]['suite']=='numeric']),('业务',[k for k in ids if not old[k]['query']]),('全部请求',ids)]:
 for g in 'EF':
  rs=[d[k,g,1] for k in ks]
  times=[[d[k,g,i]['ms'] for k in ks] for i in [1,2]]
  v=sorted(sum(times,[]))
  t.append([name,'E-'+g,len(v),*[round(x,2) for x in (st.mean(v),st.median(v),v[math.ceil(.95*len(v))-1],*map(st.mean,times))]])
  if name=='业务':
   print(g,sum(cls(r)=='业务命中' for r in rs),'/',len(rs))
   continue
  if name=='全部请求':continue
  pos=[r for r in rs if r['expected']]
  tp,fn,fp,tn=[sum((bool(r['expected']),bool(r['returned']))==pair for r in rs) for pair in [(1,1),(1,0),(0,1),(0,0)]]
  n=tp+fn;hits=sum(map(core,pos))
  m.append([name,'E-'+g,tp,fn,fp,tn,pct(tp,tp+fp),pct(tp,n),pct(fn,n),pct(fp,fp+tn),hits,pct(hits,tp+fp),pct(hits,n)])
  rec.append([name,'E-'+g,n,*[sum((rank(r) or 999)<=i for r in pos) for i in [1,3,100]],hits,sum(bool(r['aux']) for r in rs)])
detail=[['题号','原问','目标文档','目标分片']+[g+x for g in ('E-E','E-F') for x in ['结论','首轮核心排名','首轮候选','返回','辅助复核','耗时1ms','耗时2ms']]]
changed=[['题号','原问','E-E','E-F']]
for k in ids:
 a=old[k]
 line=[k,a['query'],a['expected'],'、'.join(a['gold'])]
 for g in 'EF':
  r=d[k,g,1]
  line.extend([cls(r),rank(r),'、'.join(r['candidates'][0]),'、'.join(r['returned']),bool(r['aux']),r['ms'],d[k,g,2]['ms']])
 detail.append(line)
 if d[k,'E',1]['returned']!=d[k,'F',1]['returned']:changed.append([k,a['query'],cls(d[k,'E',1]),cls(d[k,'F',1])])
for label,data in [('混淆矩阵',m),('速度',t),('初筛命中',rec),('逐题对比',detail),('返回变化',changed)]:save(label,data)
print(*[table(x) for x in [m,t,rec,changed]],sep='\n')
qa=[k for k in ids if old[k]['query']]
print('first list changed',sum(d[k,'E',1]['candidates'][0]!=d[k,'F',1]['candidates'][0] for k in qa))
print('first set changed',sum(set(d[k,'E',1]['candidates'][0])!=set(d[k,'F',1]['candidates'][0]) for k in qa))
print('business',[[k for k in ids if cls(d[k,g,1])=='业务命中'] for g in 'EF'])
for k in qa:
 if cls(d[k,'F',1]) in ['仅非核心','误杀','误放']:print(k,cls(d[k,'F',1]))
