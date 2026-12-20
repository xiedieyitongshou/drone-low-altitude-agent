# -*- coding: utf-8 -*-
"""Recalculate request-level errors, extra snippets, timings and threshold sensitivity."""
import csv, json, math, statistics as st, hashlib, sys
from pathlib import Path
base=Path(__file__).resolve().parent
out=Path(sys.argv[1]).resolve() if len(sys.argv)>1 else base/'results'
def read(path): return json.loads(path.read_text(encoding='utf-8-sig'))
def sha(p): return hashlib.sha256(p.read_bytes()).hexdigest()
def write(name,obj): (out/name).write_text(json.dumps(obj,ensure_ascii=False,indent=2),encoding='utf8')
def table(name,header,values):
    with (out/name).open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.writer(f)
        w.writerow(header)
        w.writerows(values)
cases=read(base/'cases.json')
rows=read(out/'tmpfs-cases.json')
assert rows==read(out/'bind-cases.json') and len(rows)==150
modes='ABC'
idx={(r['mode'],r['id']):r for r in rows}
assert len(idx)==150
prior=base.parent/'bge-small-zh-20261220'
assert sha(base/'cases.json')==sha(prior/'cases.json')
old={(r['mode'],r['id']):r for r in read(prior/'results/bind-cases.json')}
questions=[c for c in cases if c['payload'].get('query')]
pos=[c['id'] for c in questions if c['expected']]
neg=[c['id'] for c in questions if not c['expected']]
biz=[c['id'] for c in cases if not c['payload'].get('query')]
assert (len(pos),len(neg),len(biz))==(36,8,6)
def stats(v):
    return dict(n=len(v),mean=round(st.mean(v),3),p50=round(st.median(v),3),p95=round(sorted(v)[math.ceil(.95*len(v))-1],3))
def did(k): return k.split('::')[0]
def extra_flags(i,docs):
    # Post-hoc checks independent of the expected-document hit. This list is not exhaustive.
    problems=[]
    if (i=='D07' and 'advice-warning-orange-cancel-002' in docs) or (i=='D08' and 'advice-warning-yellow-caution-001' in docs):
        problems.append('预警等级相反')
    if i in ('SZ1','GZ','D11','D12') and 'advice-high-wind-reduce-risk-001' in docs:
        problems.append('政策或登记问题混入大风建议')
    if i=='D09' and 'advice-thunderstorm-cancel-002' in docs:
        problems.append('大风问题混入雷暴取消提示')
    return problems
def targets(r):
    return [r['expected'] in [did(k) for k in a['review']['passed']] for a in r['attempts']]
def outdocs(r):return [v['id'] for v in r['returned']]
def scored(r):
    return {k:v for a in r['attempts'] if a['review'] for k,v in a['review']['scores'].items()}
def score_for(r):
    return max((v for k,v in scored(r).items() if did(k)==r['expected']),default=None)
def outcome(r):
    if r['id'] in biz: return '业务命中' if r['final_rank'] else '业务未召回'
    if not r['expected']: return '误放行' if r['returned'] else '正确兜底'
    if r['final_rank']: return '命中'
    return '排名落在前三外' if any(targets(r)) else '误杀'
assert all(r['payload']==c['payload'] and r['expected']==c['expected'] for c in cases for r in [idx[m,c['id']] for m in modes])
metrics={}
for m in modes:
    group=[idx[m,c['id']] for c in cases]
    for r in group:
        i=r['id']
        if m in 'AB':
            prev=old['bm25' if m=='A' else 'hybrid',i]
            assert r['returned']==prev['returned'] and r['status']==prev['status']
            assert [a['raw'] for a in r['attempts']]==[a['candidates'] for a in prev['attempts']]
        if m=='C':
            assert r['attempts'][0]['raw']==idx['B',i]['attempts'][0]['raw']
        if i in biz:
            assert all(a['review'] is None for a in r['attempts'])
            assert r['expected'] in r['advice_ids']
            continue
        if i in pos:
            assert r['expected'] in {did(k) for k in r['attempts'][0]['review']['input']}
        passed=r['attempts'][-1]['review']['passed']
        assert [x['chunk'] for x in r['returned']]==passed[:3]
        assert (r['status']=='fallback')==(not r['returned'])
    p=[idx[m,i] for i in pos]
    q=p+[idx[m,i] for i in neg]
    rejected=[r['id'] for r in p if not any(targets(r))]
    dropped=[r['id'] for r in p if any(targets(r)) and not r['final_rank']]
    leaks=[i for i in neg if idx[m,i]['returned']]
    def hits(group):return sum(bool(r['final_rank']) for r in p if r['group']==group)
    mixed=[r['id'] for r in p if any(k!=r['expected'] for k in outdocs(r))]
    flags={r['id']:extra_flags(r['id'],outdocs(r)) for r in p if extra_flags(r['id'],outdocs(r))}
    metrics[m]=dict(false_reject_ids=rejected,false_reject_n=len(rejected),false_reject_denominator=len(p),
        false_allow_ids=leaks,false_allow_n=len(leaks),false_allow_denominator=len(neg),outside_top3=dropped,
        raw_top3=sum(0<(r['first_rank'] or 99)<=3 for r in p),top1=sum(r['final_rank']==1 for r in p),
        top3=sum(bool(r['final_rank']) for r in p),replay=hits('replay'),direct=hits('direct'),paraphrase=hits('paraphrase'),
        snippets=sum(len(r['returned']) for r in p),other_ids_in_top3=mixed,flags=flags,
        other_fragments=sum(d!=r['expected'] for r in p for d in outdocs(r)),
        biz_hit=sum(bool(idx[m,i]['final_rank']) for i in biz),advice_hit=6,
        qa_retries=sum(len(r['attempts'])>1 for r in q))
    assert len(p)==metrics[m]['top3']+len(dropped)+len(rejected)
    print(m,metrics[m])
timings={}
meta={}
ts={}
for env in ('bind','tmpfs'):
    ts[env]=read(out/(env+'-timings.json'))
    meta[env]=info=read(out/(env+'-runtime.json'))
    n=info['timed_rounds']
    assert n==3 and len(ts[env])==n*150 and info['script_sha256']==sha(base/'run_abc.py')
    assert info['cases_sha256']==sha(base/'cases.json') and info['base_results_sha256']==sha(prior/'results/bind-cases.json')
    assert info['experiment_threshold']==.5 and info['llm_review']==False
    assert info['timed_reranker_pairs']==sum(t['pairs'] for t in ts[env]) and info['timed_batches']==sum(t['batches'] for t in ts[env])
    assert info['timed_reranker_pairs']>0 and info['providers']==['CPUExecutionProvider']
    assert {(t['mode'],t['id'],t['turn']) for t in ts[env]}=={(m,c['id'],turn) for c in cases for turn in range(1,n+1) for m in modes}
    for t in ts[env]:
        r=idx[t['mode'],t['id']]
        assert t['attempts']==len(r['attempts']) and (t['pairs'],t['batches'])==(r['pairs'],r['batches'])
        assert t['ms']>0 and (t['encode_ms']>0)==(t['mode']!='A')
        assert (t['rerank_ms']>0)==(t['mode']=='C' and t['id'] not in biz)
    timings[env]={}
    for m in modes:
        sample=[t for t in ts[env] if t['mode']==m]
        timings[env][m]={}
        for label,subset in [('all',sample),('qa',[t for t in sample if t['id'] not in biz]),('business',[t for t in sample if t['id'] in biz])]:
            timings[env][m][label]={k:stats([t[k] for t in subset]) for k in ('ms','encode_ms','rerank_ms')}
        timings[env][m]['round_means']=[round(st.mean(t['ms'] for t in sample if t['turn']==j),3) for j in range(1,n+1)]
        print(env,m,timings[env][m]['all']['ms'],timings[env][m]['qa']['ms'])
assert all(meta['tmpfs'][k]==meta['bind'][k] for k in ['cases_sha256','corpus_sha256','sources','reranker_files','chunk_sha256','weights'])
forced=read(out/'threshold-inputs.json')
assert len(forced)==44 and {r['id'] for r in forced}==set(pos+neg)
def replay(cut):
    miss=[]; beyond=[]; leaks=[]; top1=0; extra=[]; flags=[]; keep=[]
    for row in forced:
        i=row['id']
        expected=idx['C',i]['expected']
        for j,pairs in enumerate(row['scores'],1):
            accepted=sorted([p for p in pairs if pairs[p]>=cut],key=pairs.get,reverse=True)
            if accepted:break
        if cut==.50:
            assert j==len(idx['C',i]['attempts'])
            assert accepted[:3]==[v['chunk'] for v in idx['C',i]['returned']]
        docs=[did(k) for k in accepted]
        if i in neg:
            if docs:leaks.append(i)
            continue
        if expected not in docs:miss.append(i)
        elif expected not in docs[:3]:beyond.append(i)
        else:keep.append(i)
        top1+=expected in docs[:1]
        if any(d!=expected for d in docs[:3]): extra.append(i)
        if extra_flags(i,docs[:3]):flags.append(i)
    return dict(cutoff=cut,killed=len(miss),miss=miss,leaks=leaks,top1=top1,top3=len(keep),outside_top3=beyond,
                paraphrase=sum(i.startswith('P') for i in keep),extras=extra,flags=flags)
grid=[replay(c) for c in info['grid']]
table('阈值回放.csv',['阈值','有答案误杀数/36','无答案误放行数/8','口语命中数/15','第1命中数/36','前3命中数/36','混入其他文档题数','三类错配题数','误杀编号','误放行编号','排名漏掉编号'],
      [[g['cutoff'],g['killed'],len(g['leaks']),g['paraphrase'],g['top1'],g['top3'],len(g['extras']),len(g['flags']),','.join(g['miss']),','.join(g['leaks']),','.join(g['outside_top3'])] for g in grid])
lines=[]
for c in cases:
    i=c['id']
    rc=idx['C',i]
    line=[i,c['group'],c['payload'].get('query') or rc['attempts'][0]['query'],c['expected'] or '应兜底']
    for m in modes:
        r=idx[m,i]
        line.extend([r['first_rank'] or '',r['final_rank'] or '',outcome(r),' | '.join(k['chunk'] for k in r['returned']),
                     ' | '.join(extra_flags(i,outdocs(r))),len(r['attempts']),
                     *[round(st.mean(t['ms'] for t in ts[e] if t['id']==i and t['mode']==m),2) for e in ('bind','tmpfs')]])
    line.extend([score_for(rc),max(scored(rc).values(),default=None),rc['pairs'],rc['batches']])
    lines.append(line)
table('逐题对照.csv',['题号','题组','原问或业务检索串','目标文档']+[m+' '+k for m in modes for k in ['首轮名次','最终名次','结论','返回片段','三类错配','检索轮数','挂载平均ms','内存盘平均ms']]+['C 目标最高重排分','C 全部最高重排分','C 实际问句片段对','C 批次'],lines)
write('summary.json',dict(metrics=metrics,timings=timings,threshold_replay=grid,source=meta))
def timing(env,subset):
    lines=['| 组别 | 请求数 | 平均 | P50 | P95 | 平均向量编码 | 平均重排复核 |','|---|---:|---:|---:|---:|---:|---:|']
    for m in modes:
        g=timings[env][m][subset]
        t=g['ms']
        lines.append(f"| {m} | {t['n']} | {t['mean']:.1f} | {t['p50']:.1f} | {t['p95']:.1f} | {g['encode_ms']['mean']:.1f} | {g['rerank_ms']['mean']:.1f} |")
    return '\n'.join(lines)
def quality():
    return '\n'.join(f"| {m} | {g['false_reject_n']}/36（{g['false_reject_n']/36:.1%}） | {g['false_allow_n']}/8 | {g['top1']}/36 | {g['top3']}/36 | {g['paraphrase']}/15 | {g['direct']}/15 | {g['replay']}/6 | {g['biz_hit']}/6 |" for m,g in metrics.items())
def gridtable():
    return '\n'.join(f"| {r['cutoff']:.2f} | {r['killed']}/36 | {len(r['leaks'])}/8 | {r['paraphrase']}/15 | {r['top1']}/36 | {r['top3']}/36 | {len(r['flags'])}/36 |" for r in grid if r['cutoff'] in (0.1,0.4,0.5,0.6,0.8,0.85,0.95))
def missed():
    return '\n'.join(f"| {i} | {idx['C',i]['payload']['query']} | {score_for(idx['C',i]):.4f} | {'原可命中' if idx['B',i]['final_rank'] else '原已漏掉'} |" for i in metrics['C']['false_reject_ids'])
for m in modes:
    assert metrics[m]['top1']==metrics[m]['top3'] and not metrics[m]['outside_top3']
assert metrics['C']['false_reject_ids']==['REG','WIND','P01','P02','P05','P14']
assert metrics['C']['top1']==30 and len(metrics['C']['flags'])==7
assert all(not g['false_allow_n'] for g in metrics.values())
assert all(metrics[m]['false_reject_n']==15 for m in 'AB')
assert all(idx['C',i]['final_rank'] is None and not idx['C',i]['returned'] for i in metrics['C']['false_reject_ids'])
assert all(idx['C',i]['attempts'][0]['review']['scores']=={} for i in ['NA1'])
duration=timings['bind']
delta=duration['C']['qa']['ms']['mean']-duration['B']['qa']['ms']['mean']
report=f"""# 无人机 RAG 复核对照实验

2026 年 12 月 20 日 · Docker Desktop · 真实知识库 17 篇、24 个分片 · 固定 50 条请求

**C 组净找回 9 道有答案问题。** 采用 0.50 实验阈值后，误杀从 15/36 降到 6/36。它找回 11 道口语题，同时丢掉 2 道原本通过的历史题。8 道无答案题均正确兜底，但 C 组的第 2、3 名出现跨预警等级等错配。当前 Windows 挂载环境中，C 相比 B 每次主动问答平均多用 {delta:.1f} ms。建议保留现有默认配置。

## 1　对照设计

| 组别 | 候选生成 | 主动问答复核 |
|---|---|---|
| A | BM25 | 沿用项目现有词面覆盖与对象检查 |
| B | BM25 + BGE-small-zh-v1.5 | 与 A 一致 |
| C | 与 B 一致 | 保留明确型号检查，按舆情项目 BGE-reranker-base 的分数降序排列，分数 ≥ 0.50 才接收 |

三组共用可见性、地区、任务、日期、预警、适用场景和检索置信度检查。B、C 沿用 BM25、向量、元数据 45% / 45% / 10% 的权重。每轮最多 10 个候选。若没有片段通过，按原流程改写一次，仍用原始问题复核。三组均断网并关闭 DeepSeek 复核，便于与上次离线结果对照。C 只替换主动问答的词面复核，未增加答案充分性检查。A、B 对应上次评测的两组，候选、返回片段和状态已逐例对齐。B、C 首轮的候选、分数与顺序也逐题相同。

重排输入是原始问题与同一分片中的标题、正文和关键词。沿用现有复核模块排除索引标签。C 用舆情项目原有 LocalSemanticModels.rerank、ONNX Runtime {info['runtime']}、CPU INT8 权重和原分词器，单批最多 8 对。0.50 是本次测试前选定的分数界线，尚未在独立的无人机语料上校准，不能解释为 50% 正确概率。

## 2　质量

| 组别 | 误杀 | 无答案误放行 | 最终第 1 命中 | 最终前 3 命中 | 口语改写 | 直接问法 | 历史问答 | 业务依据 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
{quality()}

- **误杀**按问题计算。36 道有答案题的目标文档在三组都进入了首轮复核输入。若实际检索及重试均没有任何目标片段通过复核，计一次误杀。另查通过复核后被前三截断的情况，三组均为 0。
- **无答案误放行**是 8 道预期无答案题里错误返回任一片段的题数。NA1 的指定型号在候选里均不存在，按原有对象规则排除，C 未调用重排。另 7 道实际运行了重排。0/8 仅适用于该小样本。
- **业务依据**来自 6 道没有 query 的请求，未触发问答复核。三组独立的规则操作建议均命中 6/6。这 6 道业务题不计入前两项分母。
- 这 50 条输入由上次的 8 条历史工具输入和 42 条构造测试请求组成，知识库没有新增合成文档。标签是目标文档 ID，命中并不保证片段足以支撑完整回答。每道题只计一次，重复请求仅用于计时。

### 有答案时，返回列表里是否混入不适用的片段

逐题核对后，A、B 各有 4/36 题同时返回其他文档，主要为全国通用提示。C 有 10/36 题同时返回其他文档，51 个返回片段中有 16 个来自非目标文档。部分内容能补充目标知识，不能全部归为错误。

按本次复查明确列出的三类错配，C 组有 7/36 题出现问题，均在正确首位之后。A、B 在这三类检查中均为 0/36。该检查是事后补充，未对全部候选做独立人工标注，与 8 题的误放行指标分开报告。

| 错配 | 题号 | 复查结果 |
|---|---|---|
| 预警等级 | D07、D08 | 问黄色时，橙色取消提示得 0.8452。问橙色时，黄色提示得 0.9221。两条都排第 2。请求原文含等级，但未传结构化 warning_levels |
| 政策与大风建议 | SZ1、GZ、D11、D12 | 报备、条例或登记题混入了缩短高风速任务窗口的建议 |
| 天气现象 | D09 | 悬停大风题中混入雷暴取消提示，重排分 0.968 |

在这批样本里，C 组命中的 30 题都排在第 1。回看已保存的列表，若仅展示首位，这 7 个错配会消失，目标文档命中数不变。该结果没有验证多条证据才能回答的问题，也没有节省全量重排成本。

### C 组的 6 道误杀

| 编号 | 原问题 | 目标片段最高分 | 相对 B |
|---|---|---:|---|
{missed()}

## 3　速度

两个环境分别执行。每个环境先完整预热并采集一次逐题结果，然后轮换顺序串行执行 3 轮，每组 150 次请求。两环境共 900 次计时请求，逐轮校验状态、返回分片顺序、检索次数、推理对数与批次。P95 采用升序第 ceil(0.95 × n) 个值。下表时间单位均为毫秒。

### Windows 挂载目录副本 · 每轮 50 条

{timing('bind','all')}

### Windows 挂载目录副本 · 每轮仅 44 条主动问答

{timing('bind','qa')}

### 容器内存盘 · 每轮 50 条

{timing('tmpfs','all')}

模型常驻，两个模型均不跨请求缓存结果。同一请求内，改写重试遇到相同问句和片段时复用重排分数。每个环境 C 组累计实际新算 {info['timed_reranker_pairs']} 对、{info['timed_batches']} 个 ONNX 批次。计时含检索器创建、索引读取、向量编码、审核和重试。两组环境的 ONNX 加载与相关模块初始化分别约 {meta['bind']['reranker_load_ms']/1000:.2f} 秒和 {meta['tmpfs']['reranker_load_ms']/1000:.2f} 秒，均不计入热请求。未包含 HTTP、自然语言解析、DeepSeek、回答生成和并发压力测试。

## 4　阈值回放

单独记录两轮所有可用重排分数，回放时首轮有通过项就停止。0.50 的回放逐个校验通过，与主实验完全一致。其他阈值只计算质量，不参与上面的测速，未据此改动主实验或默认配置。

| 阈值 | 误杀 | 无答案误放行 | 口语命中 | 最终第 1 | 最终前 3 | 三类错配 |
|---|---:|---:|---:|---:|---:|---:|
{gridtable()}

NA4 询问广州禁飞区的具体坐标。召回的管控提示虽然不含坐标，仍得 0.4135。与之相比，确实相关的口语降雨题 P05 仅得 0.1348。单靠一个重排阈值无法同时放行后者、拒绝前者。下一步应优先单独验证对预警等级及明确所求信息的检查，并评估只把原规则难判断的候选交给重排的成本。

## 5　复核材料

- CPU 为 {info['cpu_model']}，每容器上限 2 CPU、3 GiB 内存，推理线程数 2。两种存储条件下的 150 份逐题记录逐项相同。
- 语料版本为 `{info['source_version']}`，SHA-256 为 `{info['corpus_sha256']}`。
- 50 道样本 SHA-256 为 `{info['cases_sha256']}`。ONNX 权重 SHA-256 为 `{info['reranker_files']['onnx/model_quantized.onnx']}`。
- [逐题对照](逐题对照.csv) · [阈值回放](阈值回放.csv) · [结构化汇总](summary.json) · [挂载目录逐题记录](bind-cases.json) · [挂载目录计时](bind-timings.json) · [内存盘计时](tmpfs-timings.json)
- [固定样本](../cases.json) · [评测代码](../run_abc.py) · [复核脚本](../summarize.py) · [本机复测入口](../replay.ps1)。复测需保留原镜像、知识库版本、上次的基线结果及舆情模型路径。脚本将复测结果写到新的子目录。
"""
(out/'复核对照报告.md').write_text(report,encoding='utf8')
