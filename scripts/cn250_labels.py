"""Map source passages before comparing either result. Keep the original test file intact."""
import csv,json
from pathlib import Path
root=Path('evals/rag/cn250')
c=json.loads((root/'chunks.json').read_bytes())
evidence={
2:'flight-modes-manual-fw:5,9',3:'flying-geofence:2',5:'assembly-vibration-isolation:4',
6:'concept-flight-modes:11',9:'flight-modes-acro-fw:2,5',10:'concept-flight-modes:23',
11:'flight-modes-stabilized-fw:2',12:'flight-modes-position-mc:7',13:'config-radio:4',
14:'flight-modes-manual-stabilized-mc:3',16:'config-flight-controller-orientation:2 assembly-quick-start-cuav-v5-nano:21',
17:'flying-plan-safety-points:2 flight-modes-return:96',18:'config-firmware:2',19:'flying-pre-flight-checks:18',
20:'config-airframe:7',22:'flight-modes-land:8',24:'advanced-config-compass-power-compensation:2',
25:'config-level-horizon-calibration:2',27:'config-compass:11',
28:'flight-modes-altitude-fw:17 flight-modes-altitude-mc:17 flight-modes-manual-stabilized-mc:7 flight-modes-position-mc:30',
31:'flight-modes-hold:9',32:'getting-started-px4-basic-concepts:20 getting-started-sensor-selection:3',
33:'flight-modes-follow-me:21',39:'advanced-config-land-detector:2',40:'getting-started-sensor-selection:19'}
with (root.parent/'business250/questions250.csv').open(encoding='utf-8-sig') as f: rows=list(csv.DictReader(f))
assert len(rows)==250
for r in rows:
    old=r["targets"]
    status="original" if old else "negative"
    targets=old
    if r['id'].startswith('biz-') and old:
        i=int(r["id"][4:])
        keys=[]
        for item in evidence.get(i,'').split():
            doc,ids=item.split(':')
            keys.extend('cn-'+doc+'::chunk-'+j for j in ids.split(','))
        assert all(k in c for k in keys)
        targets='|'.join(keys)
        status='mapped' if keys else ('missing_case' if i>40 else 'unconfirmed_guide')
    r.update(status=status,cn_targets=targets,cn_text=' | '.join(c[k] for k in targets.split('|') if k in c))
with (root/'labels.csv').open('w',encoding='utf-8-sig',newline='') as f:
    w=csv.DictWriter(f,fieldnames=rows[0]);w.writeheader();w.writerows(rows)
print(len(evidence))
