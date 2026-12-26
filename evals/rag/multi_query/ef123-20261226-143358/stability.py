from analyze import *
stress=sum([read(root/'run2'/(s+'-stress.jsonl')) for s in suites],[])
test={(r['id'],r['mode'],r['layout']):r for r in stress}
assert len(test)==len(stress)==1184
for r in rows:test[r['id'],r['mode'],'normal']=r
layouts=['normal','four','mixed']
labels=['常规8','交错4','混批8']
def predictions(k,g):return [test[k,g,l] for l in layouts]
def span(x):return max(x)-min(x)
def flip(x):return min(x)<.5<=max(x)
def vary(x):return len(set(x))>1
common=[]
for k in qa:
 sets=[set(test[k,g,l]['trace']) for l in layouts for g in names]
 assert all(test[k,g,l]['candidates']==d[k,g]['candidates'] for g in names for l in layouts)
 for i in sorted(set.intersection(*sets)):
  assert len({test[k,g,l]['trace'][i]['hit'] for l in layouts for g in names})==1
  common.append((k,i))
print('common',len(common),'of',sum(len(d[k,'F']['trace']) for k in qa),'questions',len(set(k for k,i in common)))
stability=['方案 均值极差 P95极差 最大极差 跨阈值候选 跨阈值题数 首条变化 最终列表变化 放行变化 判断变化'.split()]
scores=[['题号','分片','匹配问法']+[g+'-'+x for g in names for x in labels+['极差','跨阈值']]]
def values(k,i,g):return [r['trace'][i]['score'] for r in predictions(k,g)]
for k,i in common:
 line=[k,i,d[k,'F']['trace'][i]['hit']]
 for g in names:
  x=values(k,i,g)
  line.extend([*[round(v,7) for v in x],round(span(x),7),flip(x)])
 scores.append(line)
outcomes=[['方案','题号','问题']+[a+b for a in labels for b in ['结论','返回']]]
perturb=['方案 批次 核心命中 误杀 误放 相对常规列表变化'.split()]
for g in names:
 x=[span(values(k,i,g)) for k,i in common]
 crossings=[k for k,i in common if flip(values(k,i,g))]
 def changes(fn):return [k for k in qa if vary([fn(r) for r in predictions(k,g)])]
 changed=changes(lambda r:tuple(r['returned']))
 stability.append(['E-'+g,*[round(v,6) for v in (st.mean(x),p95(x),max(x))],len(crossings),len(set(crossings)),len(changes(lambda r:tuple(r['returned'][:1]))),len(changed),len(changes(lambda r:bool(r['returned']))),len(changes(cls))])
 print(g,'decisions',changes(cls),'flips',changes(lambda r:bool(r['returned'])))
 for k in changed:outcomes.append([g,k,old[k]['query']]+[v for r in predictions(k,g) for v in (cls(r),'、'.join(r['returned']))])
 for l,lab in zip(layouts,labels):
  rs=[test[k,g,l] for k in qa];c=collections.Counter(map(cls,rs))
  perturb.append(['E-'+g,lab,c['核心命中'],c['误杀'],c['误放'],sum(r['returned']!=d[r['id'],g]['returned'] for r in rs)])
for name,x in [('评分稳定性',stability),('候选分数',scores),('批次引起的变化',outcomes),('扰动实验',perturb)]:save(name,x)
print(table(stability),table(perturb),sep='\n')
for g in names:print(g,values('NA4','policy-guangzhou-controlled-airspace-001::chunk-1',g))
