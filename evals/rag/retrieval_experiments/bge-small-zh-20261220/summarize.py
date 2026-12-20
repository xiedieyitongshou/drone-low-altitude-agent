"""Check timed rounds against saved sample traces. Generate offline review files from the two runs."""
import csv
import hashlib
import json
import math
import statistics as st
import sys
from pathlib import Path

base=Path(__file__).resolve().parent
out=base/'results' if len(sys.argv)<2 else Path(sys.argv[1]).resolve()
def read(p): return json.loads(p.read_text(encoding='utf-8-sig'))
def sha(p): return hashlib.sha256(p.read_bytes()).hexdigest()
def load(p): return read(out/p)
cases=read(base/'cases.json')
rows=load('tmpfs-cases.json')
assert rows==load('bind-cases.json')
assert len(cases)==50 and len(rows)==150
modes=['bm25','embedding','hybrid']
titles=['BM25','BGE','BM25 + BGE']
subsets={'replay':'历史有答案问题','direct':'直接问法','paraphrase':'口语改写','negative_replay':'历史无答案问题','negative_extra':'新增无答案问题','business':'业务触发'}
stats={}
timings={}
index={(r['mode'],r['id']):r for r in rows}
assert len(index)==150
for storage,n in [('tmpfs',9),('bind',6)]:
    stats[storage]=load(storage+'-summary.json')
    timings[storage]=load(storage+'-timings.json')
    info=stats[storage]['info']
    assert info['cases_sha256']==sha(base/'cases.json') and info['script_sha256']==sha(base/'benchmark.py')
    assert len(timings[storage])==150*n
    assert info['timed_rounds']==n and info['timed_query_encodes']==146*n
    assert all(info[k]==stats['tmpfs']['info'][k] for k in ['source_version','files','corpus_sha256','cases_sha256','script_sha256','weights','chunk_sha256'])
    for mode in modes:
        ts=[r for r in timings[storage] if r['mode']==mode]
        assert len(ts)==50*n
        assert {(r['round'],r['id']) for r in ts}=={(i,c['id']) for i in range(1,n+1) for c in cases}
        for r in ts:
            assert r['ms']>0 and (r['encoder_ms']>0)==(mode!='bm25')
            assert r['attempts']==len(index[mode,r['id']]['attempts'])
        metrics=stats[storage]['metrics'][mode]
        assert metrics['all']['latency_ms']['mean']==round(st.mean(x['ms'] for x in ts),3)
        assert metrics['all']['latency_ms']['p95']==round(sorted(x['ms'] for x in ts)[math.ceil(.95*len(ts))-1],3)
        assert all(r['expected'] in r['advice_ids'] for r in rows if r['mode']==mode and r['group']=='business')
        for group in ['replay','direct','paraphrase','business','questions','negative']:
            selected=[r for r in rows if r['mode']==mode and (r['group']==group or
                      (group=='questions' and r['expected'] and r['group']!='business') or
                      (group=='negative' and not r['expected']))]
            for stage in ['first_rank','final_rank']:
                for k in [1,3]:
                    assert metrics[group][stage]['top'+str(k)]==sum(
                        r['expected'] is not None and r['expected'] in [v['id'] for v in
                        (r['returned'] if stage=='final_rank' else r['attempts'][0]['candidates'])[:k]]
                        for r in selected)
            if group=='negative':
                assert all(not r['returned'] and r['status']=='fallback' and r['attempts'][0]['candidates'] for r in selected)
            if group=='paraphrase':
                assert all(not r['returned'] and r['status']=='fallback' for r in selected)
                assert sum(any(any(e.get('reason')=='insufficient_relevance' for e in a['target_rejected']) for a in r['attempts']) for r in selected)==10

def reason(r):
    if r['expected'] is None: return '正确兜底' if not r['returned'] else '返回了非目标片段'
    if r['final_rank']: return '命中'
    rejected=[j for a in r['attempts'] for j in a['target_rejected']]
    if any(j.get('reason')=='insufficient_relevance' for j in rejected):return '词覆盖不足，关闭模型复核'
    if rejected and all(j.get('reason')=='no_topic_match' for j in rejected):return '主题词零匹配'
    if not r['first_rank']:return '目标未进入首轮候选'
    return '未返回'
def text(c): return c['payload'].get('query') or index['bm25',c['id']]['attempts'][0]['query']
def target(c):return c['expected'] or '应兜底'
def delay(kind,mode,c):
    return round(st.mean(r['ms'] for r in timings[kind] if r['id']==c['id'] and r['mode']==mode),2)
with (out/'逐题对照.csv').open('w',encoding='utf-8-sig',newline='') as fp:
    writer=csv.writer(fp)
    writer.writerow(['编号','分组','问题或实际检索串','场景','任务类型','城市','目标知识ID']+
                    [name+' '+suffix for name in titles for suffix in ['首轮名次','首轮第一条','最终名次','状态','返回片段','原因','挂载平均ms','内存盘平均ms']])
    for c in cases:
        p=c['payload']
        row=[c['id'],subsets[c['group']],text(c),p.get('scene','knowledge'),p['task_type'],p.get('city',''),target(c)]
        for m in modes:
            r=index[m,c['id']]
            cs=r['attempts'][0]['candidates']
            row.extend([r['first_rank'] or '',cs[0]['chunk'] if cs else '',r['final_rank'] or '',r['status'],
                        ' | '.join(x['chunk'] for x in r['returned']),reason(r),delay('bind',m,c),delay('tmpfs',m,c)])
        writer.writerow(row)
def metric(m,g,kind='bind'): return stats[kind]['metrics'][m][g]
def rankline(m,g):
    v=metric(m,g)
    return f"{v['first_rank']['top1']} / {v['first_rank']['top3']} / {v['final_rank']['top3']}"
def performance_table(kind,group):
    lines=['| 检索方式 | 调用次数 | 平均 ms | P50 ms | P95 ms | 平均每次请求用于编码 ms |','|---|---:|---:|---:|---:|---:|']
    for m,title in zip(modes,titles):
        v=metric(m,group,kind)
        t=v['latency_ms']
        lines.append(f"| {title} | {t['n']} | {t['mean']:.2f} | {t['median']:.2f} | {t['p95']:.2f} | {v['encoder_per_request_ms']['mean']:.2f} |")
    return '\n'.join(lines)
def rows_table():
    outrows=[]
    for group,caption in [('replay','历史有答案问题'),('direct','直接问法'),('paraphrase','口语改写'),('questions','全部有答案问答'),('business','业务触发的依据片段')]:
        outrows.append('| '+caption+' | '+str(metric('bm25',group)['answerable'])+' | '+' | '.join(rankline(m,group) for m in modes)+' |')
    return '\n'.join(outrows)

def preview(c):
    m=metric(c,'all')
    return f"{m['latency_ms']['mean']:.1f}"
meta=stats['bind']['info']
base_ms=metric('bm25','all')['latency_ms']['mean']
extra_ms=metric('hybrid','all')['latency_ms']['mean']-base_ms
report=f"""# 无人机知识检索实测 · BGE 中文小模型

2026 年 12 月 20 日 · 本机 Docker Desktop · 50 条固定请求 · 17 篇知识、24 个分片

**建议继续使用 BM25 作为默认检索器。** 在 36 道有答案的问答中，混合检索把首轮前三命中从 34 提至 35，三种方式在首轮前 10 都找齐了 36 个目标。关闭大模型复核后，最终各返回 21 个目标。当前挂载方式下，混合检索每次请求平均比 BM25 多用 {extra_ms:.1f} ms。业务场景的依据片段有改善，尤其是检索串只剩任务类型时。建议先定位相关性审核和业务检索串的问题，再决定是否引入向量模型。

## 如何读这次对照

每格依次是**首轮第 1 命中数 / 首轮前 3 命中数 / 最终前 3 命中数**。只要预先标注的目标知识 ID 出现在前 K 个分片，记为命中一次。同一知识的多个片段占用实际名次。该指标无法衡量答案完整性。

| 题组 | 题数 | BM25 | BGE | BM25 + BGE |
|---|---:|---:|---:|---:|
{rows_table()}

- 8 道无答案题单独计数。三组首轮全部出现候选，最终均正确兜底 8/8。不能用原始向量分数直接判断文档能否作答。
- 用项目现有的 6 道有答案、2 道无答案回放题复用工具入参。新增 15 道直接问法、15 道同主题口语改写、6 道无答案题及 6 个业务请求。新增题由本次评测设计，覆盖现有条目，未经独立标注。没有往知识库加合成文档。
- 三种方式都通过项目的 retrieve_knowledge_by_request 执行。每次先做可见性与业务过滤，取最多 10 个候选，做置信度与相关性审核，必要时改写一次，最终返回至多 3 片。统计对象是依据片段 snippets。业务规则独立产生的 advice 另行核对。
- 运行中的 API 已配置 DeepSeek。测试统一断网、停用 LLM 复核，便于分离检索器效果。未测真实 DeepSeek 调用、自然语言解析、HTTP、答复生成或并发吞吐。这里的最终命中仅指该离线条件下的返回片段。

## 差异发生在哪一步

**口语改写**　15 道题只有 BM25 的 1 道首轮排名落在前三之外。三个检索器最终都返回空。逐片检查两次检索，5 题目标片段完全没有匹配到主题词，按规则直接排除。其余 10 题至少有一个目标片段词覆盖率大于 0 且低于 60%，具备进入 LLM 复核的条件，本次未调用。这个分组专门测试低词面重合，不能推算线上失败比例。

| 例子 | 首轮目标排名（BM25 / BGE / 混合） | 后续处理 |
|---|---|---|
| P02　要做高精度航测，碰上电闪雷鸣，这一趟还该硬着头皮做吗？ | 4 / 1 / 3 | 三组都找到了雷暴下取消高敏感任务的目标条目，审核判为主题词零匹配 |
| P05　外面一直在下雨，原来定的那一趟要不要推迟？ | 2 / 1 / 1 | “下雨、推迟”与“降水、改期”的对应关系没有通过词面审核 |
| WIND　大风情况下测绘 SOP 怎么处理？ | 5 / 4 / 4 | 审核会检查前 10，目标最后都升至第 1 位 |
| NA4　广州无人机禁飞区的精确经纬度边界是什么？ | 无目标 | BGE 排首位的广州管控提示得分 0.691，文中没有坐标，三组最终都正确兜底 |

**业务场景**　BM25 漏掉的 3 个目标分别是橙色暴雨预警的取消提示、窗口推荐、多地比选。后两题经场景和决策过滤后各仅余一篇适用知识，检索文本都只有 cruise。向量能把该文档的分片带回，首位却是简短备注。三组规则建议均命中 6/6。目标片段的提升不能直接换算为决策改善。

## 速度

每个存储环境先执行全套预热和逐例采集，再轮换顺序串行计时。每轮 50 条请求，模型在进程中常驻，不缓存查询向量。计时包含索引读取、查询编码、过滤、审核和改写重试。每组每轮有 23 条请求重试，向量组各执行 73 次查询编码。P95 取第 ceil(0.95 × n) 个有序值。不同存储环境分别计量，耗时随机器负载波动。

### Windows 挂载目录副本 · 全部 50 条 × 6 轮

{performance_table('bind','all')}

### Windows 挂载目录副本 · 仅 36 道有答案的问答 × 6 轮

{performance_table('bind','questions')}

### Docker 容器内存盘 · 全部 50 条 × 9 轮

{performance_table('tmpfs','all')}

挂载目录这轮，导入推理库约 {meta['import_ms']/1000:.2f} 秒，读取模型和分词器约 {meta['load_ms']/1000:.2f} 秒，首次构建 24 个片段的向量索引约 {meta['build_ms']/1000:.2f} 秒。上述一次性步骤未计入热请求耗时。单次查询编码平均 {meta['per_encoding_ms']['mean']:.2f} ms，已计入请求耗时。内存盘与 Windows 挂载使用相同数据和相同检索代码，两组 150 条逐例记录完全一致。

## 实验条件与复现

- 模型为 [BAAI/bge-small-zh-v1.5](https://huggingface.co/BAAI/bge-small-zh-v1.5)，中文短查询按模型卡添加检索指令，文档不加指令。取 CLS 并做 L2 归一化，512 维，CPU FP32。权重、分词器与配置已核对，最长文档 {meta['doc_max_tokens']} tokens，最长查询 {meta['query_max_tokens']} tokens，未截断。
- CPU 为 {meta['cpu_model']}，每个容器限 2 CPU、3 GiB 内存，推理线程 2。PyTorch {meta['torch']}，Transformers {meta['transformers']}。独立镜像以无人机 API 镜像为基础，仅补充本机已有的推理依赖。运行时挂载权重与知识库为只读，临时构建 BGE 索引，复用发布版 BM25 文件。默认服务、环境文件与线上索引不参与写入。
- 单独 BGE 最低余弦相似度 0.25。混合模式向量最低分 0，按各路最高分归一化后以 BM25 45%、BGE 45%、元数据 10% 合并。通用置信度 0.2。全部沿用项目参数，未对测试样本调参。
- 语料版本 `{meta['source_version']}`。语料 SHA-256 为 `{meta['corpus_sha256']}`。权重 SHA-256 为 `{meta['files']['model.safetensors']}`。
- 运行 [replay.ps1](../replay.ps1) 可在本机原始版本和镜像仍可用时生成独立复测目录，默认不覆盖这些数据。用 Python 执行 [summarize.py](../summarize.py) 并传入该目录可重新核算。脚本对语料、样本、索引与运行结果做一致性检查。

[逐题对照 CSV](逐题对照.csv) · [固定样本](../cases.json) · [评测程序](../benchmark.py) · [挂载目录汇总](bind-summary.json) · [逐次耗时](bind-timings.json) · [逐例候选和过滤原因](bind-cases.json) · [内存盘汇总](tmpfs-summary.json)
"""
(out/'检索对照报告.md').write_text(report,encoding='utf8')
print('Cross-checked 50 cases, 150 recorded traces per condition, 2250 timed retrievals.')
print(performance_table('bind','all'))
print(performance_table('tmpfs','all'))
