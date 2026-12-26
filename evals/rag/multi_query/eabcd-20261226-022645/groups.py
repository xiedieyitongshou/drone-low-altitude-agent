from analyze import *
base=Path("evals/rag/retrieval_experiments")
items=[c for file in ["rag-bcde-20261220/frozen.json","rag-e1-20261220/numeric.json"] for c in json.loads((base/file).read_bytes())]
assert {c["id"] for c in items}==set(ids)
groups=header('分组 指标 E-A E-B E-C E-D')
for key,name in zip('replay direct paraphrase hard_positive hard_negative negative_extra negative_replay numeric_positive numeric_contrast business'.split(),'历史可答 直接问法 口语改写 困难正样本 困难负样本 补充负样本 历史负样本 数值正样本 数值负样本 业务'.split()):
 ks=[c['id'] for c in items if c['group']==key]
 marker='业务命中' if key=='business' else '核心命中' if d[ks[0],'A']['expected'] else '误放'
 groups.append([name,marker,*[str(sum(cls(d[k,g])==marker for k in ks))+'/'+str(len(ks)) for g in 'ABCD']])
print(table(groups))
save('分组结果',groups)
facts=header('题号 分片 命中问法 正文重排 问法重排 均值 是否进入最终列表 E-B判断 E-D判断')
for r in aux:
 for chunk,(bs,qs,phrase) in r['aux'].items():
  facts.append([r['id'],chunk,phrase,round(bs,5),round(qs,5),round((bs+qs)/2,5),chunk in r['returned'],cls(d[r['id'],'B']),cls(r)])
save('辅助复核明细',facts)
for k in ids:
 if cls(d[k,'A'])!=cls(d[k,'D']):
  print(k,cls(d[k,'A']),cls(d[k,'D']),[x[2:6] for x in facts[1:] if x[0]==k and x[6]])
new=report.replace('## 逐题差异','## 按问法和样本类型拆分\n\n'+table(groups)+'\n\n[分组结果](分组结果.csv) · [辅助复核明细](辅助复核明细.csv)\n\n## 逐题差异')
(root/'实验报告.md').write_text(new,encoding='utf8')
