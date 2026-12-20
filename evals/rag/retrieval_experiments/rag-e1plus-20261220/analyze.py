"""Audit both Docker runs and generate the comparison. No calls to models or databases."""
from pathlib import Path
from collections import Counter
import csv,hashlib,json,math,statistics as st
import sys
root=Path(__file__).resolve().parent
old=root.parent/'rag-e1-20261220'
baseline=root.parent/'rag-bcde-20261220'
project=root.parents[2]
out=root/'results'
sys.path.insert(0,str(old))
from bound_evidence import missing, requirements
def read(f):return json.loads(f.read_text('utf-8-sig'))
def sha(f):return hashlib.sha256(f.read_bytes()).hexdigest()
def table(name,header,rows):
    with (out/(name+'.csv')).open('w',encoding='utf-8-sig',newline='') as file:
        wr=csv.writer(file)
        wr.writerow(header)
        for row in rows:
            assert len(header)==len(row)
            wr.writerow(row)
R={};T={};meta={}
modes=['E1','E1+']
samples=read(baseline/'frozen.json')+read(old/'numeric.json')
C={c['id']:c for c in samples}
assert len(C)==len(samples)==148
docs=read(out/'numeric-documents.json')
assert docs==read(old/'results/numeric-documents.json')
catalog={x['id']:x['content'] for x in docs}
assert len(catalog)==42
for item in read(baseline/'catalog.json'):
    assert catalog[item['chunk']]==item['content']
for name,digest in read(old/'provenance.json')['sources'].items():assert sha(project/name)==digest
def ret(r):return [h['chunk'] for h in r['returned']]
def hit(r):return bool(set(ret(r))&set(r['evidence']))
def pool(r):return {s for a in r['attempts'] for s in a['review']['input']}
for suite,n in [('original',100),('numeric',48)]:
    prev={r['id']:r for r in read(old/'results'/(suite+'-cases.json')) if r['mode']=='E1'}
    rows=read(out/(suite+'-cases.json'))
    ts=read(out/(suite+'-timings.json'))
    rt=meta[suite]=read(out/(suite+'-runtime.json'))
    historic=read(old/'results'/(suite+'-runtime.json'))
    for field in ['model','reranker','sources','weights','chunk_sha256','cases_sha256','source_version','corpus_sha256',
                  'gate_sha256','reranker_files','files','dictionary_sha256','storage','image','run_source_hash',
                  'cpu_max','experiment_threshold','rerank_batch','device','threads','providers','timed_rounds']:
        assert rt[field]==historic[field],(suite,field)
    assert rt['script_sha256']==sha(root/'run_binding.py') and rt['improved_sha256']==sha(root/'bound_evidence.py')
    assert rt['gate_sha256']==sha(old/'evidence.py')
    assert rt['cases_sha256']==sha(baseline/'frozen.json' if suite=='original' else old/'numeric.json')
    assert rt['corpus_sha256']==sha(project/'data/knowledge/advice_rules.json')
    assert rt['timed_rounds']==3 and rt['offline'] and not rt['llm_review'] and not rt['query_cache']
    assert len(rows)==2*n and len(ts)==6*n==len({(t['turn'],t['id'],t['mode']) for t in ts})
    assert sum(t['pairs'] for t in ts)==rt['timed_reranker_pairs']
    assert sum(t['batches'] for t in ts)==rt['timed_batches']
    for r in rows:
        k,m=r['id'],r['mode']
        assert k in prev and (m,k) not in R and all(r[f]==v for f,v in C[k].items())
        R[m,k]=r
        tms=T[m,k]=[t for t in ts if t['id']==k and t['mode']==m]
        assert {t['turn'] for t in tms}=={1,2,3}
        assert all(t['pairs']==r['pairs'] and t['attempts']==len(r['attempts']) and t['batches']==r['batches'] and t['ms']>0 for t in tms)
        if m=='E1':assert r==prev[k]
        else:assert all(r[f]==prev[k][f] for f in ['before','route','effective','attempts','reranking','pairs','batches'])
        assert r['returned']==[h for h in r['before'] if h['chunk'] not in {j['chunk'] for j in r['removed']}]
        if r['payload'].get('query'):
            assert set(ret(r))<=pool(r)
            if k.startswith('NP'):assert r['fact'] in catalog[r['evidence'][0]].split('片段:',1)[1].split('知识类型:')[0]
assert len(R)==296 and meta['original']['finished']<=meta['numeric']['started']
groups={
    '原库问答':[c['id'] for c in samples[:100] if c['payload'].get('query')],
    '原库基础题':[c['id'] for c in samples[:50] if c['payload'].get('query')],
    '原库困难题':[c['id'] for c in samples[50:100]],
    '数值扩展':[c['id'] for c in samples[100:]],
    '数值正题':[k for k in C if k.startswith('NP')],
    '数值干扰题':[k for k in C if k.startswith('NN')],
    '合计问答':[k for k in C if C[k]['payload'].get('query')]}
biz=[k for k in C if k not in groups['合计问答']]
assert len(biz)==6 and all(R[m,k]['final_rank'] for k in biz for m in modes)
def ratio(a,b):return round(100*a/b,6) if b else None
def pct(a):return '—' if a is None else f'{a:.1f}%'
def matrix(tp,fn,fp,tn):
    assert min(tp,fn,fp,tn)>=0
    return dict(tp=tp,fn=fn,fp=fp,tn=tn,precision=ratio(tp,tp+fp),recall=ratio(tp,tp+fn),
                fnr=ratio(fn,tp+fn),fpr=ratio(fp,fp+tn))
def quality(m,keys):
    rows=[R[m,k] for k in keys]
    pos=[x for x in rows if x['expected']]
    neg=[x for x in rows if not x['expected']]
    yp=sum(bool(ret(x)) for x in pos)
    fp=sum(bool(ret(x)) for x in neg)
    core=sum(hit(x) for x in pos)
    n=sum(len(ret(x)) for x in rows)
    p0=sum(bool(set(x['evidence'])&pool(x)) for x in pos)
    n0=sum(len(pool(x)-set(x['evidence'])) for x in rows)
    return dict(question=matrix(yp,len(pos)-yp,fp,len(neg)-fp),passage=matrix(core,p0-core,n-core,n0-(n-core)),
        positive=len(pos),negative=len(neg),core=core,first_evidence=sum(bool(ret(x)) and ret(x)[0] in x['evidence'] for x in pos),
        strict_precision=ratio(core,yp+fp),strict_recall=ratio(core,len(pos)),strict_miss=ratio(len(pos)-core,len(pos)),
        wrong_only=[x['id'] for x in pos if ret(x) and not hit(x)],no_core=[x['id'] for x in pos if not hit(x)],
        unsupported=[x['id'] for x in neg if ret(x)],triggered=[x['id'] for x in pos if x['gate_requirements']],
        triggered_hits=[x['id'] for x in pos if hit(x) and x['gate_requirements']])
def diff(keys):
    a=lambda k:R['E1',k]
    b=lambda k:R['E1+',k]
    pos=[k for k in keys if C[k]['expected']]
    neg=[k for k in keys if not C[k]['expected']]
    return dict(fixed=[k for k in neg if ret(a(k)) and not ret(b(k))],
        new_fp=[k for k in neg if not ret(a(k)) and ret(b(k))],
        new_fn=[k for k in pos if hit(a(k)) and not hit(b(k))],
        new_empty=[k for k in pos if ret(a(k)) and not ret(b(k))],
        rescued=[k for k in pos if not hit(a(k)) and hit(b(k))],
        changed=[k for k in keys if ret(a(k))!=ret(b(k))])
def speed(m,keys):
    samples=[t for k in keys for t in T[m,k]]
    v=sorted(t['ms'] for t in samples)
    return dict(n=len(v),mean=round(st.mean(v),4),p50=round(st.median(v),4),
        p95=round(v[math.ceil(.95*len(v))-1],4),gate_us=round(st.mean(t['gate_ms'] for t in samples)*1000,3),
        rounds=[round(st.mean(t['ms'] for t in samples if t['turn']==i),4) for i in (1,2,3)])
Q={g:{m:quality(m,ks) for m in modes} for g,ks in groups.items()}
D={g:diff(ks) for g,ks in groups.items()}
Tgroups={**groups,'原100条':[c['id'] for c in samples[:100]],'无原问业务':biz,'全148条':list(C)}
S={g:{m:speed(m,ks) for m in modes} for g,ks in Tgroups.items()}
oracle={k:missing(catalog[c['evidence'][0]],requirements(c['payload']['query'])) for k,c in C.items() if c['expected'] and k not in biz}
(out/'summary.json').write_text(json.dumps(dict(quality=Q,paired=D,speed=S,business=biz,direct_gold=oracle),
                              ensure_ascii=False,indent=2),encoding='utf8')
for g in ['原库问答','数值扩展','合计问答']:
    print(g,D[g])
    for m in modes:print(m,Q[g][m]['question'],Q[g][m]['core'],S[g][m])

def outcome(r):
    if r['id'] in biz:return '业务命中' if r['final_rank'] else '业务未命中'
    if r['expected']:
        return '命中核心' if hit(r) else ('仅返回非核心' if ret(r) else '空返回')
    return '误放' if ret(r) else '正确拒答'
def ids(seq):return '、'.join(seq) or '无'
def text(h):return catalog[h].split('片段:',1)[-1].split('\n知识类型:',1)[0].strip()
def reasons(r):return ids([x['missing'] for x in r['removed']])
table('逐题对照',['编号','样本组','原问','实际检索问题','目标文档','所缺事实或标注值','复核前来源','共同输入分片']+
    [m+' '+s for m in modes for s in ['要求','结论','返回分片','过滤原因','平均ms','校验μs']]+['结果是否变化'],[
    [k,c['group'],c['payload'].get('query'),a['effective'],c['expected'],c.get('fact',c.get('missing')),a['route'],
     ids([x['chunk'] for x in a['before']])]+[v for m in modes for r in [R[m,k]] for v in [ids(r['gate_requirements']),outcome(r),ids(ret(r)),
     reasons(r),speed(m,[k])['mean'],speed(m,[k])['gate_us']]]+[int(ret(a)!=ret(b))]
    for k,c in C.items() for a,b in [(R['E1',k],R['E1+',k])]])
table('误放复核',['题号','原问','缺失信息','旧版通过的知识正文','新版指标','新版过滤原因','新版结论'],[
    [k,C[k]['payload']['query'],C[k].get('missing'),ids([text(h) for h in ret(R['E1',k])]),ids(b['gate_requirements']),reasons(b),outcome(b)]
    for k in Q['合计问答']['E1']['unsupported'] for b in [R['E1+',k]]])
table('分片审计',['题号','是否核心证据','分片ID','E1放行','E1+放行','正文'],[
    [k,int(h in C[k]['evidence']),h,int(h in ret(R['E1',k])),int(h in ret(R['E1+',k])),text(h)]
    for k in groups['合计问答'] for h in sorted(pool(R['E1',k]))])
table('数值正题',['编号','原问','目标值','来源','原文','基线要求','新要求','E1','E1+','新版单独检查目标正文'],[
    [k,C[k]['payload']['query'],C[k]['fact'],C[k]['reference'],text(C[k]['evidence'][0]),ids(a['gate_requirements']),
     ids(b['gate_requirements']),outcome(a),outcome(b),'未触发' if not b['gate_requirements'] else (oracle[k] or '通过')]
    for k in groups['数值正题'] for a,b in [(R['E1',k],R['E1+',k])]])
def row(v):return [v[k] for k in ('tp','fn','fp','tn')]+[pct(v[f]) for f in ('precision','recall','fnr','fpr')]
table('混淆矩阵',['范围','单位','版本','TP','FN','FP','TN','查准率','查全率','误杀率','误放行率'],[
    [g,unit,m]+row(Q[g][m][lvl]) for g in groups for lvl,unit in [('question','问题放行'),('passage','入审分片')] for m in modes])
table('速度',['范围','版本','次数','均值ms','P50ms','P95ms','检查均值μs','第1轮均值ms','第2轮均值ms','第3轮均值ms'],[
    [g,m,t['n'],t['mean'],t['p50'],t['p95'],t['gate_us'],*t['rounds']] for g in S for m,t in S[g].items()])
lines=[]
def w(s=''):lines.append(s)
def md(header,rows):
    w('| '+' | '.join(header)+' |')
    w('|'+'|'.join(['---']+['---:']*(len(header)-1))+'|')
    for cells in rows:
        assert len(cells)==len(header)
        w('| '+' | '.join(str(s).replace('|','／').replace('\n',' ') for s in cells)+' |')
    w()
def confusion(g,lvl):
    md(['版本','TP','FN','FP','TN','查准率','查全率','误杀率','误放行率'],[[m]+row(Q[g][m][lvl]) for m in modes])
def delta(g):
    a,b=(Q[g][m]['question'] for m in modes)
    return f"{a['fp']} → {b['fp']}，下降 {a['fpr']-b['fpr']:.1f} 个百分点"
def timing(g):
    return [[g,m,v['n'],*[f'{n:.2f}' for n in (v['mean'],v['p50'],v['p95'],v['gate_us'],*v['rounds'])]] for m,v in S[g].items()]
w('# 无人机知识检索 · 指标与数值绑定验证')
w()
w('2026 年 12 月 20 日　|　同一批 148 条请求　|　Docker CPU　|　每组预热一遍、计时三轮')
w()
q=Q['合计问答']
w(f"**按问题统计的误放次数 {delta('合计问答')}。** 逐题比较，原先命中核心正文的 {q['E1']['core']} 题中，新丢失 {len(D['合计问答']['new_fn'])} 题。原库与数值扩展库分开运行，合计只描述本批请求。")
w()
w('## 1　问题级混淆矩阵')
w()
w('每题只计一次。正类为知识库有答案，预测正类为最终返回任一分片。每张表中 TP、FN 对应有答案行，FP、TN 对应无答案行。查准率 = TP / (TP + FP)，查全率 = TP / (TP + FN)，误杀率 = FN / (TP + FN)，误放行率 = FP / (FP + TN)。无对应样本时显示 —。')
w()
for g in ('原库问答','原库困难题','数值扩展','合计问答'):
    w('### '+g+' · '+str(len(groups[g]))+' 题');w()
    confusion(g,'question')
    w(f"误放次数 {delta(g)}。新增误放 {ids(D[g]['new_fp'])}。新增空返回误杀 {ids(D[g]['new_empty'])}。");w()
w('## 2　逐题核查是否丢失核心证据')
w()
w('严格命中要求返回集合包含预先标注的目标正文。将 E1 命中而 E1+ 未命中的题单独计为新增误杀，不能用其他题找回的数量抵消。严格查准率的分母为有返回的问题数。严格查全率的分母为全部可答问题数。')
w()
md(['范围','版本','可答数','命中核心','严格查准','严格查全','仅非核心','命中且触发校验'],[
    [g,m,v['positive'],v['core'],pct(v['strict_precision']),pct(v['strict_recall']),ids(v['wrong_only']),len(v['triggered_hits'])]
    for g in ('原库问答','数值扩展','合计问答') for m,v in Q[g].items()])
w('原库有返回但未含核心证据的 HP07 和 HP17 分别为未回答换任务和只找到测绘附注。数值正题 NP34 在最初重排时未过线。它们不能计为新版校验新增的误杀。6 条无原问的业务请求单独统计，两组都命中目标文档 6/6。')
w()
w(f"新增核心证据误杀 {ids(D['合计问答']['new_fn'])}。被找回的核心命中 {ids(D['合计问答']['rescued'])}。变更返回列表的题号 {ids(D['合计问答']['changed'])}。")
w()
w(f"数值正题中，E1 触发 {len(Q['数值正题']['E1']['triggered'])}/40，E1+ 触发 {len(Q['数值正题']['E1+']['triggered'])}/40。绕过检索，另行给新版检查器输入已标注的 40 条真值正文，被拦截的题号为 {ids([k for k in groups['数值正题'] if oracle[k]])}。直接核验不计入端到端命中。")
w()
w('NP12 中“下雨，这个几率”跨越逗号，E1+ 识别出百分比，未明确关联降水概率。该题原本返回的正文正确，但对其他百分比的排除能力尚未得到验证。')
w()
w('## 3　逐个复核 E1 的误放')
w()
md(['编号','用户实际询问','缺失信息','E1 放行正文','E1+ 判断'],[
    [k,C[k]['payload']['query'],C[k].get('missing',''),ids([text(h) for h in ret(R['E1',k])]),outcome(R['E1+',k])]
    for k in Q['合计问答']['E1']['unsupported']])
w('## 4　实际入审分片混淆矩阵')
w()
w('每题两轮复核按分片 ID 去重，入审的指定核心分片为正类，最终列表为预测正类。非核心分片可能提供背景。这里的误放率分母为非核心候选数量，不能与无答案问题数混用。')
w()
for g in ('原库问答','数值扩展','合计问答'):
    w('### '+g);w()
    confusion(g,'passage')
w('## 5　速度')
w()
md(['范围','版本','次数','平均 ms','P50 ms','P95 ms','校验 μs','第 1 轮 ms','第 2 轮 ms','第 3 轮 ms'],
    [r for g in ('原库问答','原100条','数值扩展','合计问答','全148条') for r in timing(g)])
w('同一镜像，2 vCPU、3 GiB、tmpfs，两个库顺序执行。先预热 296 次并记录诊断，再交替组别次序串行计时 888 次。逐轮核验分片、路径、过滤原因、检索轮数与重排计算量。P50 用中位数，P95 取升序第 ceil(0.95 × n) 项。均值含归一化、索引读取、向量计算、检索、词面复核、必要的重排与重试、数值校验，不含建库、模型初始化、HTTP、LLM 或并发。')
w()
w('两组均对同样的候选执行模型推理，不能将整体时延的小幅差异归因于这一条规则。校验列单独统计代码执行时间，单位为微秒。')
w()
w('## 6　边界与复现')
w()
w('- 原 100 条在原始 17 篇、24 片上复跑，其中 94 条有 query。另 48 条在上次同一份扩展副本上运行，包含由项目内置配置生成的 18 条评测 FAQ，共 35 篇、42 片。这些数值只用于验证软件配置，不能作为真实飞行限制。')
w('- 两组都采用原 E 的归一化、BM25 与 BGE-small-zh-v1.5 混合召回、词面规则优先、空结果才用 BGE-reranker-base 补首条，重排门槛维持 0.50。断网，未调用 DeepSeek。E1 直接读取旧版校验代码。E1+ 将用户所问的量、单位及部分参数限定词与分片正文局部的数值关联。仅过滤最终列表，没有调整上游。')
w('- 已逐例核对原 E1 和历史 E1 的记录完全一致，新旧两组在校验前返回的分片、重排分数、次数和路径一致。脚本及输入摘要见各组 runtime 文件。原始 status 是过滤前状态，最终放行看 returned，过滤结果看 gate_decision。')
w('- 这是针对已见错题的回归。指标词表和数词解析仍有覆盖边界，特别是跨句省略、多指标并列及陌生别名。8 道扩展负题不能代表线上流量。独立规则单测不混入这 148 条。')
w()
w('[逐题对照](逐题对照.csv) · [误放复核](误放复核.csv) · [数值正题](数值正题.csv) · [矩阵](混淆矩阵.csv) · [计时](速度.csv) · [复跑说明](../README.md)')
(out/'对照报告.md').write_text('\n'.join(lines)+'\n',encoding='utf8')
