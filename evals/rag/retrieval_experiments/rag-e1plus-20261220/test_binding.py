"""Additional independent rule checks. These are not included in the 148 benchmark items."""
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'rag-e1-20261220'))
from bound_evidence import requirements, missing, facts

class EvidenceTests(unittest.TestCase):
    def test_local_metric(self):
        rows=[
            ('空气湿度变高了，返航电量至少留百分之几？','湿度上限为80%，电量视情况决定。',False),
            ('空气湿度变高了，返航电量至少留百分之几？','湿度上限为80%，返航电量预留百分之三十。',True),
            ('相对湿度阈值是多少？','湿度和电池电量均需核对。电量剩余50%。',False),
            ('预报的降水概率到百分之几？','相对湿度为六成。',False),
            ('预报的降水概率到百分之几？','降水概率是百分之六十。',True),
            ('镜头透光率是多少？','相对湿度80%。',False),
            ('测绘遇阵风时，返航航速上限是多少公里每小时？','风速上限每小时二十公里。',False),
            ('测绘遇阵风时，返航航速上限是多少公里每小时？','返航航速为 18 km/h。',True),
            ('风速上限是每小时多少公里？','返航航速上限每小时三十公里。',False),
            ('缓存时长是多少小时？','扫描时长为两小时。',False),
            ('缓存时长是多少小时？','缓存时长是半小时。',True),
            ('扫描失败后，重试间隔是多少分钟？','扫描时长10分钟，重试间隔另定。',False),
            ('扫描失败后，重试间隔是多少分钟？','扫描时长10分钟，重试间隔为三分钟。',True),
            ('风速达到多少千米每小时？','标题: 风速30公里每小时\n片段: 风速较高。\n知识类型: faq\n关键词: 30公里每小时',False),
            ('小时雨量达到多少毫米？','雨量显示为零点二五毫米。',True),
            ('扫描时长上限是多少小时？','扫描时长默认值为8小时。',False),
            ('扫描时长上限是多少小时？','扫描时长默认值为8小时，上限为24小时。',True),
            ('数量默认取几，最大能配到几？','默认取三。',False),
            ('数量默认取几，最大能配到几？','默认取三，最大为十。',True),
            ('数量默认取几，最大能配到几？','请保留Top-K备选地点。',False),
        ]
        for q,doc,answer in rows:
            with self.subTest(q=q,doc=doc):
                needs=requirements(q)
                self.assertTrue(needs)
                self.assertEqual(missing(doc,needs) is None,answer)
    def test_count_boundaries(self):
        for s in ('备选地点','默认地点','Top-K备选地点','数量为点','默认三点','取值为一点点','默认半径'):
            with self.subTest(s=s): self.assertFalse(list(facts(s,'count')))
        for s in ('默认零','默认取十','最大为两万','数量为三点五','取值为0.25','默认取二十五个'):
            with self.subTest(s=s): self.assertTrue(list(facts(s,'count')))
    def test_qualitative(self):
        for q in ('回程留多少电需要重新核对吗？','上次那几个小时已经错开了，能拼起来飞吗？','空气湿度太高了要不要改期？'):
            with self.subTest(q=q):self.assertFalse(requirements(q))
if __name__=='__main__': unittest.main()
