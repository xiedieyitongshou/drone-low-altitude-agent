"""Validate frozen inputs, branch semantics and per-repeat results. Offline aggregation only."""
import argparse, csv, json, hashlib, statistics, math
from pathlib import Path
from collections import Counter
root=Path(__file__).resolve().parent
a=argparse.ArgumentParser()
a.add_argument('--folder',default='results')
a.add_argument('--storage',choices=['tmpfs','bind'],default='tmpfs')
args=a.parse_args()
out=root/args.folder
kind=args.storage
def read(f):return json.loads(Path(f).read_text('utf8'))
def sha(f):return hashlib.sha256(f.read_bytes()).hexdigest()
def data(k):return read(out/(kind+'-'+k+'.json'))
def csvfile(name,headers,rows):
    with (out/(kind+'-'+name+'.csv')).open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.writer(f);w.writerow(headers);w.writerows(rows)
prior=root.parent/'rag-abc-reranker-20261220'
cases=read(root/'frozen.json')
old=read(prior/'cases.json')
assert len(cases)==100 and len(old)==50
for x,y in zip(old,cases[:50]):
    assert all(x[k]==y[k] for k in x)
C={c['id']:c for c in cases}
qa=[k for k in C if C[k]['payload'].get('query')]
business=[k for k in C if k not in qa]
orig=[k for k in qa if not k.startswith('H')]
hard=[k for k in qa if k.startswith('H')]
assert (len(qa),len(business),len(orig),len(hard))==(94,6,44,50)
groups={'all':qa,'original':orig,'hard':hard}
modes='BCDE'
catalog=read(root/'catalog.json')
name={x['chunk']:x['no'] for x in catalog}
records=data('cases')
R={(r['mode'],r['id']):r for r in records}
assert len(R)==len(records)==400 and len(C)==100 and len(name)==24
prev=read(prior/'results/tmpfs-cases.json')
for r in prev:
    if r['mode'] in 'BC':
        cur=R[r['mode'],r['id']]
        for k in ['payload','expected','first_rank','final_rank','returned','status','pairs','batches']:
            assert cur[k]==r[k],(k,r['mode'],r['id'])
        assert [at['raw'] for at in cur['attempts']]==[at['raw'] for at in r['attempts']]
def ret(r):return [h['chunk'] for h in r['returned']]
def possible(r):return {h for at in r['attempts'] for h in at['review']['input']}
def hit(r):return bool(set(r['evidence']) & set(ret(r)))
def scores(r):return {x:v for j in r['reranking'] for x,v in j['scores'].items()}
def truth(r):return bool(r['expected'])
for k in C:
    b,c,d,e=[R[m,k] for m in modes]
    assert d['returned']==(b['returned'] or c['returned'][:1])
    assert [a['raw'] for a in d['attempts']]==[a['raw'] for a in b['attempts']]
    assert b['attempts'][0]['raw']==c['attempts'][0]['raw']
    if e['effective']==d['effective']:
        assert e['returned']==d['returned'] and e['pairs']==d['pairs']
    for r in (b,c,d,e):
        assert all(r[field]==v for field,v in C[k].items())
        assert len(ret(r))==len(set(ret(r)))<=3 and set(ret(r))<=name.keys()
        assert r['status'] in ['success','rewritten_success','fallback']
        if k in qa:
            assert set(ret(r))<=possible(r)
            assert bool(r['final_rank'])==any(v['id']==r['expected'] for v in r['returned'])
            if r['route'].startswith('supplement'):
                assert len(ret(r))<=1 and not any(a['review']['rule_hits'] for a in r['attempts'])
            if r['route'] in ['bge','supplement','supplement_1','supplement_2']:
                for h in ret(r): assert scores(r)[h]>=0.5
        else:assert r['returned']==b['returned'] and not r['pairs']
def ratio(x,y):return round(100*x/y,4) if y else None
def matrix(tp,fn,fp,tn):
    assert min(tp,fn,fp,tn)>=0
    return dict(tp=tp,fn=fn,fp=fp,tn=tn,precision=ratio(tp,tp+fp),recall=ratio(tp,tp+fn),fnr=ratio(fn,tp+fn),fpr=ratio(fp,fp+tn),f1=ratio(2*tp,2*tp+fp+fn))
def quality(m,keys):
    rs=[R[m,k] for k in keys]
    positive=[r for r in rs if truth(r)]
    negative=[r for r in rs if not truth(r)]
    p,n=len(positive),len(negative)
    yes=sum(bool(ret(r)) for r in positive)
    fp=sum(bool(ret(r)) for r in negative)
    docs=sum(bool(r['final_rank']) for r in positive)
    strict=sum(hit(r) for r in positive)
    foil=sum(r['foil'] in ret(r) for r in rs)
    cnt=sum(len(ret(r)) for r in rs)
    strict_fp=cnt-strict
    # Metrics on exactly one true target per positive query, one explicit foil for every query.
    scoped_neg=sum(len(possible(r)-set(r['evidence'])) for r in rs)
    scoped_pos=sum(bool(possible(r)&set(r['evidence'])) for r in positive)
    return dict(question=matrix(yes,p-yes,fp,n-fp),
        benchmark_pairs=matrix(strict,p-strict,foil,len(rs)-foil),
        full_pairs=matrix(strict,p-strict,strict_fp,len(rs)*24-p-strict_fp),
        reviewed_pairs=matrix(strict,scoped_pos-strict,strict_fp,scoped_neg-strict_fp),
        document_hits=docs,first_document=sum(bool(r['first_rank']) for r in positive),
        first_evidence=sum(bool(set(r['evidence'])&set(r['attempts'][0]['review']['input'])) for r in positive),
        doc_top1=sum(r['final_rank']==1 for r in positive),no_doc_returned=[r['id'] for r in positive if ret(r) and not r['final_rank']],
        evidence_top1=sum(bool(ret(r)) and ret(r)[0] in r['evidence'] for r in positive),
        missing_evidence=[r['id'] for r in positive if not hit(r)],
        wrong_only=[r['id'] for r in positive if ret(r) and not hit(r)],
        unsupported=[r['id'] for r in negative if ret(r)],
        missed_doc=[r['id'] for r in positive if not r['final_rank']],
        foil_pass=[r['id'] for r in rs if r['foil'] in ret(r)],returned=cnt,
        queries_with_extra=[r['id'] for r in positive if hit(r) and len(ret(r))>1],
        complete_pairs=[i for i in range(1,26) if hit(R[m,'HP%02d'%i]) and not ret(R[m,'HN%02d'%i])] if keys==hard else [],
        reranked=sum(bool(r['pairs']) for r in rs),pairs=sum(r['pairs'] for r in rs),attempts=sum(len(r['attempts']) for r in rs),
        normalized=[r['id'] for r in rs if r['effective']!=r['payload']['query']])
Q={g:{m:quality(m,keys) for m in modes} for g,keys in groups.items()}
for g in Q:
    for m,x in Q[g].items():
        print(g,m,list(x['question'].values())[:4],x['document_hits'],x['wrong_only'],x['full_pairs']['tp'],x['returned'],x['first_evidence'],x['pairs'])

times=data('timings')
runtime=data('runtime')
turns=runtime['timed_rounds']
assert runtime['script_sha256']==sha(root/'run_bcde.py')
assert runtime['cases_sha256']==sha(root/'frozen.json') and runtime['dictionary_sha256']==sha(root/'aliases.json')
assert runtime['offline'] and not runtime['query_cache'] and not runtime['llm_review']
assert len(times)==400*turns==len({(t['mode'],t['id'],t['turn']) for t in times})
for t in times:
    r=R[t['mode'],t['id']]
    assert 1<=t['turn']<=turns and t['ms']>0 and t['pairs']==r['pairs'] and t['batches']==r['batches'] and t['attempts']==len(r['attempts'])
assert sum(t['pairs'] for t in times)==runtime['timed_reranker_pairs']
def speed(ts):
    l=sorted(t['ms'] for t in ts)
    avg=lambda field:round(statistics.mean(t[field] for t in ts),3)
    return dict(n=len(l),mean=avg('ms'),p50=round(statistics.median(l),3),p95=round(l[math.ceil(len(l)*.95)-1],3),
                encode=avg('encode_ms'),rerank=avg('rerank_ms'),pairs=avg('pairs'),attempts=avg('attempts'))
scopes={**groups,'business':business,'100':list(C),'50':list(C)[:50]}
T={k:{m:speed([t for t in times if t['id'] in ks and t['mode']==m]) for m in modes} for k,ks in scopes.items()}
for m in modes:print('speed',m,T['all'][m])
summary=dict(quality=Q,timing=T,business={m:sum(bool(R[m,k]['final_rank']) for k in business) for m in modes},rounds=turns)
(out/f'{kind}-metrics.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf8')
def fmt(x):return '—' if x is None else f'{x:.1f}%'
def matrix_row(x):
    return [x[k] for k in ('tp','fn','fp','tn')]+[fmt(x[k]) for k in ('precision','recall','fnr','fpr','f1')]
labels={'all':'全部问答','original':'原问答','hard':'困难问答','business':'无原问业务','100':'100 条全量','50':'原 50 条'}
mlabels={'question':'问答放行','reviewed_pairs':'实际入审分片','benchmark_pairs':'预选正例与干扰项','full_pairs':'全库分片'}
csvfile('矩阵汇总',['范围','口径','组','TP','FN','FP','TN','查准率','查全率','误杀率','误放行率','F1'],[
 [labels[g],label,m]+matrix_row(Q[g][m][level]) for g in groups for level,label in mlabels.items() for m in modes])
csvfile('速度汇总',['范围','组','次数','平均ms','P50ms','P95ms','平均向量编码ms','平均重排ms','平均新算对数','平均检索次数'],[
 [labels[g],m,*T[g][m].values()] for g in scopes for m in modes])
def ids(keys):return '、'.join(keys) or '无'
def desc(r):
    if r['id'] in business:return '业务命中' if r['final_rank'] else '业务未命中'
    if not r['expected']:return '误放' if ret(r) else '正确拒答'
    if hit(r):return '核心命中'
    if not ret(r):return '空返回误杀'
    return '同文档无核心证据' if r['final_rank'] else '仅错误文档'
csvfile('逐题对照',['题号','题组','原始问题','E 实际问题','目标文档','核心分片','指定干扰项','负例缺少的信息']+
   [m+' '+title for m in modes for title in ['结果','路径','返回分片按排名','平均ms','重排对数']],[
   [k,c['group'],c['payload'].get('query'),R['E',k]['effective'],c['expected'],ids(c.get('evidence',[])),c.get('foil'),c.get('missing')]+
   [value for m in modes for r in [R[m,k]] for value in [desc(r),r['route'],ids(ret(r)),speed([t for t in times if t['id']==k and t['mode']==m])['mean'],r['pairs']]] for k,c in C.items()])
csvfile('分片审计',['题号','组别','原始问题','分片','证据标签','指定干扰项','进入复核','是否返回','名次','结果','BGE分数'],[
   [k,m,r['payload']['query'],h,int(h in r['evidence']),int(h==r['foil']),int(h in possible(r)),int(h in ret(r)),ret(r).index(h)+1 if h in ret(r) else None,
    ('TP' if h in ret(r) else 'FN') if h in r['evidence'] else ('FP' if h in ret(r) else 'TN'),scores(r).get(h)]
   for k in qa for m in modes for r in [R[m,k]] for h in name])
csvfile('困难样本',['配对编号','主题','任务','地区','正例提问','核心分片','核心正文','负例提问','资料所缺','正例指定干扰项','负例指定干扰项']+[m+' '+s for m in modes for s in ['正例','负例']],[
   [i,h['topic'],h['payload']['task_type'],h['payload'].get('city'),h['payload']['query'],h['evidence'][0],catalog[name[h['evidence'][0]]-1]['content'].splitlines()[1],
    n['payload']['query'],n['missing'],h['foil'],n['foil']]+[desc(R[m,k]) for m in modes for k in (h['id'],n['id'])]
   for i in range(1,26) for h,n in [(C['HP%02d'%i],C['HN%02d'%i])]])

lines=[]
def w(s=''):lines.append(s)
def tbl(columns,rows):
    w('| '+' | '.join(columns)+' |')
    w('|'+'|'.join(['---']+['---:']*(len(columns)-1))+'|')
    for row in rows:
        assert len(row)==len(columns)
        w('| '+' | '.join(map(str,row))+' |')
    w()
def ratios(t):return ' / '.join(f'{v:.1f}' for v in (t['mean'],t['p50'],t['p95']))
def matrix_table(level,g):
    tbl(['组','TP','FN','FP','TN','查准率','查全率','误杀率','误放行率','F1'],[[m,*matrix_row(Q[g][m][level])] for m in modes])
def compact(y):return f"{y['tp']} / {y['tp']+y['fn']}"
def changed(a,b):
    return [k for k in qa if hit(R[b,k]) and not hit(R[a,k])]
def raw3(g,m):
    x=Q[g][m];q=x['question'];s=x['reviewed_pairs']['tp']
    return [m,s,q['tp']-s,q['fn'],q['fp'],q['tn'],fmt(ratio(s,q['tp']+q['fp'])),fmt(ratio(s,q['tp']+q['fn'])),fmt(ratio(q['tp']-s+q['fn'],q['tp']+q['fn'])),fmt(q['fpr'])]
w('# 无人机知识检索 · 四组 Docker 对照')
w()
w('2026 年 12 月 20 日　|　17 篇真实文档，24 个已发布分片　|　原 50 条请求及新增 25 对困难样本')
w()
allq=Q['all']
e=allq['E']
d=allq['D']
hneg=Q['hard']['E']['unsupported']
e_leaks=Counter('词面规则' if R['E',k]['route']=='rules' else 'BGE 补漏' for k in e['unsupported'])
w(f"**E 找回最多核心证据，但对缺少明确事实的问题仍然过度放行。** 相比 D，E 多找回 {len(changed('D','E'))} 题，丢掉 {len(changed('E','D'))} 题。新增 25 道无答案题里，C、D、E 放行了相同的 {len(hneg)} 题。E 的误放中有 {e_leaks['词面规则']} 题来自词面规则，{e_leaks['BGE 补漏']} 题来自重排补漏。建议保留默认配置。")
w()
w('## 1　先看是否返回了足以支持回答的核心分片')
w()
w('每题最多取 3 个分片。正例按预先指定的正文分片计分。返回同文档的提示性附注，或只返回其他内容，记作“仅错片”。严格查准率为命中核心证据的题数除以所有有返回的题数。严格查全率为命中核心证据的题数除以有答案题数。严格漏证率包含仅错片与空返回。无答案误放率的分母仅为无答案题数。')
w()
for g in groups:
    w('### '+labels[g]);w()
    tbl(['组','含核心','仅错片','有答案却空','无答案有返回','正确拒答','严格查准','严格查全','严格漏证','无答案误放'],[raw3(g,m) for m in modes])
w('原样本有 36 道可答、8 道无答案。6 道没有原始问题的业务请求单独核对，四组均命中目标文档 6/6。新增正负各 25 道，同一题对共享主题。配对同时正确要求正例包含核心分片、负例空返回。')
w()
tbl(['组','原 36 题核心命中','其中口语 15 题','新增 25 题核心命中','新增负题正确拒答','正负同时正确','61 题文档命中','61 题首条核心命中'],[
 [m,compact(Q['original'][m]['reviewed_pairs']),sum(hit(R[m,k]) for k in orig if k.startswith('P')),compact(Q['hard'][m]['reviewed_pairs']),Q['hard'][m]['question']['tn'],len(Q['hard'][m]['complete_pairs']),allq[m]['document_hits'],allq[m]['evidence_top1']] for m in modes])
w('## 2　标准二分类混淆矩阵')
w()
w('下表以题为单位。第一行实际有答案，第二行实际无答案。左列返回了至少一条片段，右列没有返回。它衡量放行决策，即使返回内容有误也会计为放行。第 1 节另算了核心证据，避免错误内容掩盖漏答。')
w()
for g in groups:
    w('### '+labels[g]+' · '+str(len(groups[g]))+' 题');w()
    keys=('tp','fn','fp','tn')
    tbl(['真实情况与输出',*modes],[[text]+[Q[g][m]['question'][k] for m in modes] for k,text in zip(keys,['有答案、返回 TP','有答案、空 FN','无答案、返回 FP','无答案、空 TN'])])
    matrix_table('question',g)
w('查准率 = TP / (TP + FP)　·　查全率 = TP / (TP + FN)　·　误杀率 = FN / (TP + FN)　·　误放行率 = FP / (FP + TN)。零分母记作 —。重复计时不扩大质量样本数。')
w()
w('## 3　哪些片段通过了复核')
w()
w('每题把两轮实际送入复核的候选按分片 ID 去重，最终 Top 3 视为放行。只将预先指定的核心正文判作正例。非核心内容可能提供背景，严格口径的 FP 不等于全部内容都有事实错误。四组的 61 条核心证据均在首轮进入复核。负分片的入审数量可能随重试、词语归一化而变化。')
w()
for g in groups:
    w('### '+labels[g]+' · 实际入审的问句与分片对');w()
    matrix_table('reviewed_pairs',g)
w('### 固定的 155 对问句与分片');w()
w('以 61 条核心正例和每道问答事先指定的 1 条易混分片为固定集合，其他分片不参加此表。指定易混项可能在业务过滤时被排除。这个子集可对比同一批边界案例，不能替代对所有返回的检查。')
w()
matrix_table('benchmark_pairs','all')
w('另将全库 94 × 24 对的矩阵保存在矩阵汇总 CSV 中。全库含大量从未入选的负例，容易稀释误放行率。')
w()
w('## 4　热请求耗时')
w()
storage='容器内存盘 tmpfs' if kind=='tmpfs' else 'Windows 绑定目录副本'
w(f"Docker Desktop，{storage}，2 vCPU，内存上限 3 GiB。先完整诊断 400 次，再逐题轮换组别，串行计时 {turns} 轮，共 {len(times)} 次。每次核验结果顺序、状态、路径、检索次数、重排对数与批次。P50 取中位数，P95 取排序后第 ceil(0.95 × n) 项。单位为毫秒。")
w()
for g in ['all','original','hard','50','100','business']:
    w('### '+labels[g]);w()
    tbl(['组','计时次数','平均','P50','P95','平均向量编码','平均重排','每轮新算重排对数'],[
     [m,t['n'],*[f"{t[field]:.1f}" for field in ['mean','p50','p95','encode','rerank']],sum(R[m,k]['pairs'] for k in scopes[g])] for m in modes for t in [T[g][m]]])
w('耗时含查询归一化、检索器创建、索引读取、查询向量编码、规则、复核及必要重试。模型在进程内常驻，不跨请求复用分数，同一请求内只为相同问题与片段组合计算一次。计时不含启动、建索引、HTTP、DeepSeek、生成答案或并发。存储位置会改变时延，不能把内存盘耗时直接与旧 Windows 挂载目录耗时相比。')
w()
w('## 5　逐题变化和反例');w()
tbl(['对照','新增核心命中','丢失核心命中','新增无答案误放','减少无答案误放'],[
 [f'{u} → {v}',ids(changed(u,v)),ids(changed(v,u)),ids(sorted(set(allq[v]['unsupported'])-set(allq[u]['unsupported']))),ids(sorted(set(allq[u]['unsupported'])-set(allq[v]['unsupported'])))] for u,v in [('B','C'),('C','D'),('D','E')]])
w('E 有返回却漏掉核心分片的两题。HP07 问能否换成其他任务，只返回了等待平稳窗口的建议。HP17 问测绘是否需要连续时段，命中了正确文档的附注，缺少说明连续窗口的正文。')
w()
w('E 误放的困难负例。分数为实际放行分片的 BGE 分，词面直接命中时未打分。')
w()
def leakrow(k):
    r=R['E',k];h=ret(r)[0];v=scores(r).get(h)
    return [k,r['payload']['query'],r['missing'],name[h],'词面规则' if v is None else f'{v:.4f}']
tbl(['编号','原问题','库内缺少的信息','分片号','来源或分数'],[leakrow(k) for k in hneg])
w('E 仍未取到核心证据的题目。')
w()
tbl(['编号','原问题','实际归一化后','目标分片号','目标分数','结果'],[[k,r['payload']['query'],r['effective'],name[h],round(scores(r).get(h,-1),4),desc(r)] for k in e['missing_evidence'] for r in [R['E',k]] for h in r['evidence']])
w('## 6　实验设置与解释边界');w()
w('- 使用上次同一 Docker 镜像和项目检索逻辑。对照旧记录逐题验证 B、C 的候选顺序、返回、状态和推理对数。复用线上只读快照的 BM25 文件，实验目录单独建立 512 维 BGE 索引。四组混合召回的 BM25、向量、元数据权重为 45%、45%、10%。')
w('- B 采用现有词面与对象检查。C 以 BGE-reranker-base 取代词面复核，保留明确型号与业务约束，分数至少 0.50 时放行，最多取 3 条。')
w('- D 完整执行 B，规则两轮都空时，按顺序对已保留的首轮和重试候选做 C 复核，第一轮有结果即停，仅补首条。逐题验证 D 等于 B 有结果就保留，否则取 C 第一条。该路径避免重复检索。C 到 D 同时改变了路由和补漏输出条数。')
w(f"- E 在 D 前增加 21 组、70 个词形的最长匹配归一化。仅改实验输入副本，召回、词面检查及 BGE 都使用归一化文本，原问留档。共改写 {len(e['normalized'])}/94 题。词表参考了历史口语样例，未在看到此次结果后调参。")
w('- 四组均断网，关闭 DeepSeek。无双阈值、无模型微调。B 与启用 DeepSeek 的线上服务有差异。词面覆盖率和模型分数都不能证明缺失的金额、时限或操作步骤存在。')
w('- 原 50 条包括 8 条历史工具输入和 42 条构造请求。新增 50 条为依据真实文档编写的压力测试，正题多用口语，负题刻意保留专业术语并要求未收录事实。两种措辞分布不均衡。标签在推理前固定，未经独立双人标注，不能把压力测试的错误率外推为线上发生率。')
w('- 建议继续保留默认配置。优先验证每个返回片段能否给出请求的具体数值、单位、时间或条款，并同时约束词面与重排两条路径。再补充确有明确事实的正例，防止按问法一概拒答。')
w()
w('同目录包含困难样本、逐题对照、分片审计、矩阵汇总、速度汇总及三份原始 JSON。父目录包含冻结输入、真实分片目录、归一化词表和回放脚本。')
(out/(kind+'-四组对照报告.md')).write_text('\n'.join(lines)+'\n',encoding='utf8')
print('validated',len(records),len(times),'wrote',out)
