import csv,json,math,statistics,sys,collections
from pathlib import Path
root=Path(__file__).resolve().parent
p=root/'run2'
def load(s):
 return [json.loads(x) for x in (p/(s+'.jsonl')).read_text('utf8').splitlines()]
def save(f,rows):
 with (root/(f+'.csv')).open('w',encoding='utf-8-sig',newline='') as fp:csv.writer(fp).writerows(rows)
def cls(r):
 if not r['query']:return '业务命中' if r['expected'] in [s.split('::')[0] for s in r['returned']] else '业务未命中'
 if not r['expected']:return '误放' if r['returned'] else '正确拒答'
 if not r['returned']:return '误杀'
 return '核心命中' if set(r['gold'])&set(r['returned']) else '仅非核心'
def pct(a,b):return f'{a/b:.1%}'
def table(rows):return '\n'.join('| '+' | '.join(map(str,r))+' |' for r in [rows[0],['---']*len(rows[0]),*rows[1:]])
def header(x):return [x.split()]
m=header("范围 组别 TP FN FP TN 查准率 查全率 误杀率 误放行率 核心命中 严格查准率 严格查全率")
t=header("范围 组别 次数 均值ms P50ms P95ms")
rows=load('original')+load('numeric')
assert len(rows)==592
d={(r['id'],r['mode']):r for r in rows}
assert len(d)==592
ids=sorted(set(r['id'] for r in rows))
assert len(ids)==148
prev=root.parent/'eabcd-20261226-022645'/'run2'
for suite in ('original','numeric'):
 for ln in (prev/(suite+'.jsonl')).read_bytes().splitlines():
  x=json.loads(ln)
  if x['mode']=='B':continue
  y=d[x['id'],x['mode']]
  assert {k:v for k,v in x.items() if k!='ms'}=={k:v for k,v in y.items() if k!='ms'},(x['id'],x['mode'])

for k in ids:
 assert d[k,'C']['hits']==d[k,'E']['hits']
 for g in 'ACDE':
  r=d[k,g]
  assert r['expected']==d[k,'A']['expected'] and r['gold']==d[k,'A']['gold']
  assert (r['status']=='fallback')==(not r['returned'])
  assert g in 'DE' or not r['aux']
  if g=='A':assert not r['hits']
for name in ('全部问答','原库问答','数值扩展','业务','全部请求'):
 for g in 'ACDE':
  rs=[r for r in rows if r['mode']==g and {'全部问答':bool(r['query']),'原库问答':r['query'] and r['suite']=='original','数值扩展':r['suite']=='numeric','业务':not r['query'],'全部请求':True}[name]]
  values=sorted(r['ms'] for r in rs)
  n=len(rs)
  t.append([name,'E-'+g,n,*[round(x,2) for x in (statistics.mean(values),statistics.median(values),values[math.ceil(.95*n)-1])]])
  c=collections.Counter(map(cls,rs))
  if name=='业务':
   print(name,g,c);continue
  if name=='全部请求':continue
  core=c['核心命中'];tp=core+c['仅非核心'];fn=c['误杀'];fp=c['误放'];tn=c['正确拒答']
  assert (tp+fn,fp+tn)=={'全部问答':(101,41),'原库问答':(61,33),'数值扩展':(40,8)}[name]
  m.append([name,'E-'+g,tp,fn,fp,tn,pct(tp,tp+fp),pct(tp,tp+fn),pct(fn,tp+fn),pct(fp,tn+fp),core,pct(core,tp+fp),pct(core,tp+fn)])
save('混淆矩阵',m);save('速度',t)
detail=[['题号','问题','目标文档','核心分片']+[f'E-{g} {k}' for g in 'ACDE' for k in ['判断','返回','相关性方法','耗时ms']]]
changed=[['题号','原问','E-A','E-C','E-D','E-E']]
for k in ids:
 a=d[k,'A'];line=[k,a['query'],a['expected'],'、'.join(a['gold'] or [])]
 labels=[]
 for g in 'ACDE':
  r=d[k,g];labels.append(cls(r))
  line.extend([cls(r),'、'.join(r['returned']),'、'.join(x or '' for x in r['route']),r['ms']])
 detail.append(line)
 if len(set(labels))>1:changed.append([k,a['query'],*labels])
save('逐题对照',detail);save('变化题目',changed)
delta=header("比较 新增核心 丢失核心 纠正误放 新增误放 返回列表变化")
for a,b in ['AE','CE','DE','AC','AD']:
 def diff(label,x,y):return '、'.join(k for k in ids if cls(d[k,x])==label and cls(d[k,y])!=label) or '无'
 delta.append([a+'→'+b,diff('核心命中',b,a),diff('核心命中',a,b),diff('误放',a,b),diff('误放',b,a),sum(d[k,a]['returned']!=d[k,b]['returned'] for k in ids)])
aux=[r for r in rows if r['aux']]
assert aux
print(table(m),table(t),table(delta),table(changed),len(aux),sep='\n')
questions=json.loads((root/'questions.json').read_bytes())
save('问法清单',[['知识分片','口语问法']]+[[k,s] for k,v in questions.items() for s in v])
meta=[json.loads((p/(s+'-meta.json')).read_bytes()) for s in ['original','numeric']]
report=f"""# 无人机 E-E 三项增强联合验证

固定 148 条，每组 142 道主动问答和 6 条业务请求。问题级放行按是否返回至少一条记录计。严格口径要求返回列表中含标注正文，严格查准率分母为有返回的问答。误杀率分母为可答题，误放行率分母为无答案题。

## 混淆矩阵

{table(m)}

## 逐题差异

箭头表示从左侧方案切换至右侧，返回列表变化包含顺序和业务请求。核心命中只统计主动问答。

{table(delta)}

{table(changed) if len(changed)>1 else '无判断变化'}

业务目标文档命中 {'，'.join('E-'+g+' '+str(sum(cls(d[k,g])=='业务命中' for k in ids))+'/6' for g in 'ACDE')}。

## 延迟

{table(t)}

每个数据集各用一台断网临时容器，串行执行。镜像 drone-agent-rag-bge:release-20261221-1255，CPU 限额 2 核，内存 3 GiB。按固定种子打乱题目，逐题轮换四组顺序。每组每库先预热两题，每个请求计时一次，含检索、必要重试、重排和数值校验，不含冷启动、建索引、HTTP 和回答生成。P95 取上整秩。单轮时间受系统负载影响，微小差距应重测。

## 实验设计

- E-A 使用已部署的 E1+ 逻辑，启用同义词，不加问法。对照归档逐题断言返回分片、顺序、分数、复核方法和状态。
- E-C 保留同义词，给每个核心分片增加五个独立向量。正文与问法取最高余弦分，按原分片参加混合评分，返回原文。
- E-D 使用多问法召回及问法辅助复核，关闭同义词。
- E-E 在 E-C 上加入与 E-D 相同的辅助复核。两轮规则失败后，用首轮查询向量（E-E 已做同义词归一化）找该分片最相近的预设问法，BGE 分别给正文和问法打分，等权平均后沿用 0.50 阈值。无问法分片保留正文分。E-D 有 {sum(r['mode']=='D' for r in aux)} 条，E-E 有 {sum(r['mode']=='E' for r in aux)} 条请求实际执行了辅助评分。预设问法不能作为数值证据。
- 四组均保持原来的权限、适用条件、混合权重、规则优先及 E1+ 数值校验。采用本地 BGE 与量化 ONNX 重排器，不调用 DeepSeek。仅在容器进程中替换实验函数，无业务卷写入。
- 发布快照 {meta[0]['version']}。100 条使用 17 篇、24 个分片。48 条数值题使用另加 18 篇评测 FAQ 的临时副本。两库分别增加 85 条向量至 109 和 127 条，扩展 FAQ 不新增问法。向量编码额外用时 {meta[0]['expansion_ms']:.1f} 和 {meta[1]['expansion_ms']:.1f} ms。
- 问法根据正文编写，未扩展附注。先冻结再加载题集，去标点后完全重复 0 条。按 difflib.SequenceMatcher 字符相似度最高 {max(x['near'][0] for x in meta):.3f}，只用于检查文字重合。前期讨论已接触过部分题目，不能视为独立盲测。

[问法清单](问法清单.csv) · [逐题对照](逐题对照.csv) · [混淆矩阵](混淆矩阵.csv) · [速度](速度.csv) · [实验实现](run.py) · [容器参数](launch.ps1)
"""
(root/'实验报告.md').write_text(report,encoding='utf8')
