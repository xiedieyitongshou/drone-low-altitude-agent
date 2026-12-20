"""Compute the question, evidence and paired error reports from immutable Docker traces."""
from pathlib import Path
from collections import Counter
import csv,hashlib,json,math,statistics as st
root=Path(__file__).resolve().parent
project=root.parents[2]
published=project/'data/knowledge'
base=root.parent/'rag-bcde-20261220'
out=root/'results'
read=lambda p:json.loads(p.read_text(encoding='utf-8-sig'))
sha=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
def table(name,head,rows):
    with (out/(name+'.csv')).open('w',encoding='utf-8-sig',newline='') as f:
        writer=csv.writer(f)
        writer.writerow(head)
        for row in rows:
            assert len(row)==len(head)
            writer.writerow(row)
traces={}
timing={}
meta={}
modes=['E','E1']
prev={x['id']:x for x in read(base/'results/tmpfs-cases.json') if x['mode']=='E'}
cases=read(base/'frozen.json')+read(root/'numeric.json')
C={x['id']:x for x in cases}
catalog={x['id']:x['content'] for x in read(out/'numeric-documents.json')}
assert len(C)==len(cases)==148 and len(catalog)==42
assert all(catalog[x['chunk']]==x['content'] for x in read(base/'catalog.json'))
for k,f in read(root/'provenance.json')['sources'].items():assert sha(project/k)==f
post=read(out/'postcheck.json')
for suite,n in [('original',100),('numeric',48)]:
    rows=read(out/(suite+'-cases.json'))
    sample=read(out/(suite+'-timings.json'))
    runtime=read(out/(suite+'-runtime.json'))
    meta[suite]=runtime
    assert runtime['cases_sha256']==sha(base/'frozen.json' if suite=='original' else root/'numeric.json')
    assert runtime['script_sha256']==sha(root/'run_e1.py') and runtime['gate_sha256']==sha(root/'evidence.py')
    assert runtime['corpus_sha256']==sha(published/'advice_rules.json')
    assert runtime['timed_rounds']==3 and runtime['offline'] and not runtime['query_cache'] and not runtime['llm_review']
    assert len(rows)==2*n and len(sample)==6*n
    assert len({(x['turn'],x['id'],x['mode']) for x in sample})==len(sample)
    assert sum(t['pairs'] for t in sample)==runtime['timed_reranker_pairs']
    for r in rows:
        k,m=r['id'],r['mode']
        assert (m,k) not in traces and all(r[f]==v for f,v in C[k].items())
        traces[m,k]=r
        timing[m,k]=[t for t in sample if t['mode']==m and t['id']==k]
        assert {t['turn'] for t in timing[m,k]}=={1,2,3}
        assert all(t['pairs']==r['pairs'] and t['attempts']==len(r['attempts']) and t['ms']>0 for t in timing[m,k])
        if k in prev:
            assert prev[k]['returned']==r['before'] and prev[k]['attempts']==r['attempts']
        if k.startswith('NP'):
            assert r['fact'] in catalog[r['evidence'][0]].split('片段:')[1].split('知识类型:')[0]
        if m=='E1':
            e=traces['E',k]
            assert all(e[q]==r[q] for q in ['before','effective','route','reranking','attempts','pairs','batches'])
            assert e['returned']==r['before']
            assert [v for v in e['returned'] if v['chunk'] not in {x['chunk'] for x in r['removed']}]==r['returned']
assert len(traces)==296 and len(timing)==296
assert meta['original']['finished']<=meta['numeric']['started']
def answer(r):return [t['chunk'] for t in r['returned']]
def hit(r):return bool(set(answer(r)) & set(r['evidence']))
def candidate(r):return {s for a in r['attempts'] for s in a['review']['input']}
def percent(x,n):return round(100*x/n,6) if n else None
def pct(x):return '—' if x is None else f'{x:.1f}%'
def mat(tp,fn,fp,tn):
    assert min(tp,fn,fp,tn)>=0
    return dict(tp=tp,fn=fn,fp=fp,tn=tn,precision=percent(tp,tp+fp),recall=percent(tp,tp+fn),fnr=percent(fn,tp+fn),fpr=percent(fp,fp+tn))
groups={'原库问答':[k for k in prev if C[k]['payload'].get('query')],
        '原始问答':[k for k in prev if C[k]['payload'].get('query') and not k.startswith('H')],
        '原库困难题':[k for k in prev if k.startswith('H')],
        '数值扩展':[k for k in C if k not in prev],
        '新增数值正题':[k for k in C if k.startswith('NP')],
        '新增干扰负题':[k for k in C if k.startswith('NN')]}
biz=[k for k in prev if not C[k]['payload'].get('query')]
def timing_stats(m,keys):
    ts=[t for k in keys for t in timing[m,k]]
    raw=sorted(t['ms'] for t in ts)
    return dict(n=len(raw),mean=round(st.mean(raw),4),median=round(st.median(raw),4),
      p95=round(raw[math.ceil(.95*len(raw))-1],4),gate_us=round(1000*st.mean(t['gate_ms'] for t in ts),3),
      rounds=[round(st.mean(t['ms'] for t in ts if t['turn']==j),4) for j in [1,2,3]])
def assess(m,keys):
    rs=[traces[m,k] for k in keys]
    pos=[r for r in rs if r['expected']]
    neg=[r for r in rs if not r['expected']]
    yes=sum(bool(answer(r)) for r in pos)
    fp=sum(bool(answer(r)) for r in neg)
    ok=sum(hit(r) for r in pos)
    total=sum(len(answer(r)) for r in rs)
    possible_pos=sum(bool(set(r['evidence'])&candidate(r)) for r in pos)
    neg_pairs=sum(len(candidate(r)-set(r['evidence'])) for r in rs)
    return dict(question=mat(yes,len(pos)-yes,fp,len(neg)-fp),
        passages=mat(ok,possible_pos-ok,total-ok,neg_pairs-(total-ok)),
        positive=len(pos),negative=len(neg),in_pool=possible_pos,correct=ok,returns=total,
        strict_recall=percent(ok,len(pos)),strict_precision=percent(ok,yes+fp),
        misses=[r['id'] for r in pos if not hit(r)],
        wrong_only=[r['id'] for r in pos if not hit(r) and answer(r)],
        unsupported=[r['id'] for r in neg if answer(r)],
        hit_first=sum(bool(answer(r)) and answer(r)[0] in r['evidence'] for r in pos))
def delta(keys):
    e=lambda k:traces['E',k]
    f=lambda k:traces['E1',k]
    true=[k for k in keys if C[k]['expected']]
    false=[k for k in keys if not C[k]['expected']]
    return dict(fixed=[k for k in false if answer(e(k)) and not answer(f(k))],
        lost=[k for k in true if hit(e(k)) and not hit(f(k))],
        newly_empty=[k for k in true if answer(e(k)) and not answer(f(k))],
        triggered=[k for k in true if f(k)['gate_requirements']],
        checked_hits=[k for k in true if hit(e(k)) and f(k)['gate_requirements']],
        pruned=[k for k in keys if f(k)['removed']],
        removed_supplemental=[k for k in true if hit(f(k)) and f(k)['removed']])
quality={g:{m:assess(m,keys) for m in modes} for g,keys in groups.items()}
paired={g:delta(keys) for g,keys in groups.items()}
speed={g:{m:timing_stats(m,keys) for m in modes} for g,keys in {**groups,'原100条':list(prev),'无原问业务':biz}.items()}
assert all(traces[m,k]['final_rank'] for k in biz for m in modes)
summary=dict(quality=quality,paired=paired,speed=speed,business=biz)
(out/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf8')
for g in ['原库问答','原库困难题','数值扩展','新增数值正题']:
    print(g,quality[g]['E']['question'],quality[g]['E1']['question'])
    print('hits',*[quality[g][m]['correct'] for m in modes],'lost',paired[g]['lost'],'fixed',paired[g]['fixed'],'checked',len(paired[g]['checked_hits']))
    print(speed[g])

ids=lambda v:'、'.join(v) or '无'
def status(r):
    if not r['payload'].get('query'):return '业务命中' if r['final_rank'] else '业务未命中'
    if r['expected']:
        return '命中核心' if hit(r) else ('仅错片' if answer(r) else '空返回')
    return '误放' if answer(r) else '正确拒答'
def showreq(r):return ids(r['gate_requirements'])
table('逐题对照',['编号','数据组','原始问题','归一化问题','目标文档','具体数值或缺失项','E 路径','E1 类型','E 结论','E1 结论','E 返回','E1 返回','拦下分片及原因','E 平均ms','E1 平均ms','校验平均μs'],[
 [k,c['group'],c['payload'].get('query'),f['effective'],c['expected'],c.get('fact',c.get('missing')),f['route'],showreq(f),status(r),status(f),ids(answer(r)),ids(answer(f)),
 ids([x['chunk']+' '+x['missing'] for x in f['removed']]),timing_stats('E',[k])['mean'],timing_stats('E1',[k])['mean'],timing_stats('E1',[k])['gate_us']]
 for k,c in C.items() for r,f in [(traces['E',k],traces['E1',k])]])
table('数值正例与干扰题',['编号','原问题','适用任务','标注数值','正文依据','项目来源','缺失信息','E','E1','数值检查','指定正文单独通过'],[
 [k,c['payload']['query'],c['payload']['task_type'],c.get('fact'),catalog[c['evidence'][0]].splitlines()[1] if c['expected'] else None,c.get('reference'),c.get('missing'),status(traces['E',k]),status(traces['E1',k]),showreq(traces['E1',k]),
 post['original']['bench']['numeric'][k]['oracle']] for k,c in C.items() if k not in prev])
table('混淆矩阵',['范围','单位','方案','TP','FN','FP','TN','查准率','查全率','误杀率','误放行率'],[
 [g,unit,m,v['tp'],v['fn'],v['fp'],v['tn'],*[pct(v[f]) for f in ('precision','recall','fnr','fpr')]] for g in groups for key,unit in [('question','问题放行'),('passages','入审分片')] for m in modes for v in [quality[g][m][key]]])
table('速度',['范围','方案','次数','平均ms','P50ms','P95ms','校验平均μs','第一轮ms','第二轮ms','第三轮ms'],[
 [g,m,t['n'],t['mean'],t['median'],t['p95'],t['gate_us'],*t['rounds']] for g in speed for m in modes for t in [speed[g][m]]])
table('分片审计',['编号','真实核心','分片','E','E1','正文'],[
 [k,int(h in c['evidence']),h,int(h in answer(r)),int(h in answer(traces['E1',k])),catalog[h].split('片段:',1)[-1].split('\n知识类型:',1)[0]]
 for k,c in C.items() if k not in biz for r in [traces['E',k]] for h in sorted(candidate(r))])

lines=[]
def w(text=''):lines.append(text)
def md(head,rows):
    w('| '+' | '.join(head)+' |')
    w('|'+'|'.join(['---']+['---:']*(len(head)-1))+'|')
    for row in rows:
        assert len(row)==len(head)
        w('| '+' | '.join(str(x).replace('|','／') for x in row)+' |')
    w()
def matrix(g,unit):
    md(['组','TP','FN','FP','TN','查准率','查全率','误杀率','误放行率'],[
      [m,v['tp'],v['fn'],v['fp'],v['tn'],*[pct(v[k]) for k in ('precision','recall','fnr','fpr')]] for m in modes for v in [quality[g][m][unit]]])
def mdtime(g):
    md(['组','请求数','均值 ms','P50 ms','P95 ms','检查耗时 μs','第一轮 ms','第二轮 ms','第三轮 ms'],[
       [m,t['n'],*[f"{v:.2f}" for v in (t['mean'],t['median'],t['p95'],t['gate_us'],*t['rounds'])]] for m in modes for t in [speed[g][m]]])
def stats(g):
    p=paired[g]
    w('### '+g)
    w()
    matrix(g,'question')
    q=quality[g]
    md(['组','含核心证据','仅返回非目标分片','有答案却空','无答案有返回','正确拒答','严格查准','严格查全'],[
     [m,x['correct'],len(x['wrong_only']),x['question']['fn'],x['question']['fp'],x['question']['tn'],pct(x['strict_precision']),pct(x['strict_recall'])] for m in modes for x in [q[m]]])
    w(f"纠正误放 {ids(p['fixed'])}。新增核心证据误杀 {ids(p['lost'])}。新增有答案空返回 {ids(p['newly_empty'])}。")
    w()
w('# 无人机知识检索 · E 与 E1 对照')
w()
w('2026 年 12 月 20 日　|　两个隔离 Docker 实验　|　148 条请求，296 次诊断，888 次独立计时')
w()
w('**原库 33 道无答案题里，误放从 21 道降至 9 道，减少 12 道，误放行率下降 36.4 个百分点。** E 原有的 53 道核心命中全部保留。在独立数值扩展集上，E 和 E1 都找到了 40 道正题中的 39 道。E1 仍把其他指标的同单位数字当成了答案。建议保留原默认配置。')
w()
w('## 1　对照设计')
w()
w('- **原库**沿用上次发布版本的 17 篇文档和 24 个分片。原 100 条输入完全不变，其中 61 道可答，33 道无答案，6 条无原始问题的业务请求只参与业务核对和计时。原文没有直接支持本轮具体数值问题的条目。')
w('- **独立数值扩展**在临时副本中追加 18 条评测专用 FAQ，共 35 篇、42 片。保留原 24 片并逐条比对正文。新增 40 道正题覆盖 4 种任务的降水量、降水概率、相对湿度、风速，以及推荐参数的默认值、上限。另设 8 道问其他量的负题。输入在数值实验前冻结，不将两个库的指标合并。')
w('- 数值取自 [任务规则模板](../../../../app/rules/mission_profiles.py)、[规则比较逻辑](../../../../app/rules/cruise.py) 和 [推荐接口定义](../../../../app/schemas/recommendation.py)，以源码行号与哈希留档。FAQ 与问法为构造测试数据。数值仅说明项目内置配置，不能作为实际飞行限制。')
w('- **E** 沿用 21 组归一化、BM25 与 BGE-small-zh-v1.5 混合召回、规则优先、两轮都空时 BGE-reranker-base 补首条，阈值 0.50。**E1** 在 E 的最终列表后，只用原始问题和分片正文核对明确的数值需求、单位及部分指标。标题、关键词、版本、来源网址不充当数值证据。E1 只删不补，无额外重排。未识别出明确数值需求则保持 E 的结果。')
w('- 使用同一镜像，断网，两个实验均关闭 DeepSeek。E 的原 100 条候选、两次尝试路径与最终返回均对齐上次 E 记录。E1 的过滤前结果逐题与 E 一致。未修改运行配置、数据库或已发布索引。')
w()
w('## 2　问题级混淆矩阵')
w()
w('标准矩阵以有答案为真实正类，以有任何返回为预测正类。TP 为有答案且有返回，FN 为有答案却空返回，FP 为无答案却有返回，TN 为正确拒答。每条请求只计一次。')
w()
w('查准率 = TP / (TP + FP)，查全率 = TP / (TP + FN)，误杀率 = FN / (TP + FN)，误放行率 = FP / (FP + TN)。严格查准率要求返回结果含指定正文，分母为有返回的题数。严格查全率以所有可答题为分母。空分母记作 —。')
w()
for g in ['原库问答','原库困难题','原始问答','数值扩展']:stats(g)
w('原库 HP07 返回了悬停等待窗口的内容，未回答换任务的问题。HP17 只返回测绘文档的附注。两题在 E 与 E1 均未命中核心证据。故有返回 55/61，严格命中 53/61，严格漏答 8/61。6 条无原问业务请求均为 6/6。')
w()
w('## 3　新增误杀检查')
w()
w('逐题检查 E 取到的目标正文经过 E1 是否丢失。分母同时列出 E 命中及确实执行了数值检查的命中，避免把未触发检查算成规则验证成功。')
w()
md(['范围','正题','E 核心命中','E1 核心命中','正题触发','命中且触发','新增误杀'],[
 [g,quality[g]['E']['positive'],quality[g]['E']['correct'],quality[g]['E1']['correct'],len(p['triggered']),len(p['checked_hits']),len(p['lost'])] for g in ['原库问答','新增数值正题'] for p in [paired[g]]])
w('NP08、NP24 的风速口语问法未触发检查。NP34 询问默认扫描时长，E 和 E1 都未命中，目标分片的重排分只有 0.3462。另将指定正文直接送给规则检查，38 道触发检查的数值正题均保留。该诊断绕过召回，不算作额外端到端命中。NP19 在保留降水概率证据的同时排除了错误的降水量分片。')
w()
w('数值正题共享 18 条 FAQ，样本间存在相关性。E1 的规则设计参考了原 100 题，特别保护了询问是否需要重新评估及描述已有时段的问法。因此原库属于回归测试，结果不能外推为线上零误杀。')
w()
w('## 4　误放变化与限制')
w()
def example(k):
    r,f=traces['E',k],traces['E1',k]
    reason='词面' if r['route']=='rules' else '重排'
    return [k,C[k]['payload']['query'],C[k].get('missing',''),reason,showreq(f),status(f)]
for g in ('原库问答','数值扩展'):
    w('### '+g+' · E 误放的全部问题')
    w()
    md(['编号','原问','实际缺少','放行来源','E1 类型','E1 结果'],[example(k) for k in quality[g]['E']['unsupported']])
w('新增干扰题 NN02、NN05、NN06、NN07、NN08 仍误放。以 NN02 为例，问题叙述了湿度条件，要求的是返航电量比例。E1 先匹配到湿度，误把同为百分数的湿度阈值当成依据。余下的同单位错配包括扫描时长与重试间隔、窗口时长与缓存时长、湿度与透光率、风速与返航航速。下一步应先定位问句实际索取的指标，再核对与数值的对应关系。')
w()
w('HN19 的计数规则将“Top-K 备选地点”中的“点”误识别为数字。实测保留原错误。事后只修正数词格式，要求中文小数点两侧有数字，再对锁定的 E 返回做离线回放。只有 HN19 的决定改变，原库误放变为 8/33。此项不计入本轮成绩或计时。')
w()
w('## 5　分片级矩阵')
w()
w('每题对两轮实际进入复核的片段按 ID 去重，最终返回为预测正类，预先标注的核心正文为真实正类。非核心分片有时包含背景信息。此处误放行率分母是所有非核心候选，不等于无答案问题数。')
w()
for g in ('原库问答','数值扩展'):
    w('### '+g);w()
    matrix(g,'passages')
w('## 6　速度')
w()
w('Docker Desktop，2 vCPU，内存上限 3 GiB，tmpfs。每组每题预热一次，再交替顺序串行计时三轮。P50 取中位数，P95 取第 ceil(0.95 × n) 项。包含查询归一化、检索器创建、索引读取、编码、复核、重试和 E1 检查。无跨请求得分缓存。不含模型和索引初始化、HTTP、生成及并发。')
w()
for g in ['原库问答','原100条','数值扩展','新增数值正题']:
    w('### '+g);w();mdtime(g)
w('E1 没有减少检索或重排计算。两组均值的微小差异受 CPU 和调度波动影响，新增规则的直接开销看“检查耗时”列。')
w()
w('[逐题结果](逐题对照.csv) · [数值正负例](数值正例与干扰题.csv) · [混淆矩阵](混淆矩阵.csv) · [分片审计](分片审计.csv) · [速度](速度.csv) · [复查方法](../README.md)')
(out/'对照报告.md').write_text('\n'.join(lines)+'\n',encoding='utf8')
