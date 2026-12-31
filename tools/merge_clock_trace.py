"""Merge Box/Printer log/clock directories onto one clock line (stdlib only).

Usage: python tools/merge_clock_trace.py --out _diag/clock_merged BOX_DIR PRINT_DIR
Outputs ordered text, source events JSONL, Chrome trace JSON, stage summary JSON.
Use logs from ONE run per application. Different-host wall clocks are not assumed
synchronized. Files-written is NOT physical print completion. No hardware access.
"""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import statistics


def merge(paths, out):
    events = []
    invalid = 0
    for src in paths:
        files = sorted(src.glob('*.jsonl*')) if src.is_dir() else [src]
        for path in files:
            for line in path.read_text(encoding='utf-8-sig').splitlines():
                try:
                    r = json.loads(line)
                    if r.get('schema') != 1 or 'wall_ns' not in r:
                        continue
                    events.append(r)
                except (ValueError, TypeError):
                    invalid += 1
    events.sort(key=lambda r: r['wall_ns'])
    if not events:
        raise ValueError('No clock events in selected paths')
    out.mkdir(parents=True, exist_ok=True)
    origin = events[0]['wall_ns']
    chrome = []
    lines = []
    durations = defaultdict(list)
    begins = {}
    lanes = {}
    for r in events:
        lane = (r['host'], r['session'])
        if lane not in lanes:
            lanes[lane] = len(lanes)+1
        pid = lanes[lane]
        name = r['component'] + '.' + r['stage']
        args = {k:v for k,v in r.items() if k not in ('wall_ns','mono_ns')}
        ts = (r['wall_ns']-origin)/1000
        c = dict(name=name, pid=pid, tid=r['tid'], ts=ts, args=args)
        key = (r['session'], r.get('span_id'))
        if r.get('phase') == 'begin':
            begins[key] = r
        elif r.get('phase') == 'end' and key in begins:
            begin = begins.pop(key)
            c.update(ph='X', ts=(begin['wall_ns']-origin)/1000, dur=r['duration_ns']/1000)
            chrome.append(c)
            durations[name].append(r['duration_ns']/1e9)
        else:
            c.update(ph='i', s='t')
            chrome.append(c)
        lines.append(f"{ts/1e6:12.6f}s {r['host']} pid={r['pid']} {r['thread']} {name} "
                     + json.dumps(args, ensure_ascii=False, separators=(',', ':')))
    for lane, pid in lanes.items():
        chrome.append(dict(ph='M',name='process_name',pid=pid,tid=0,
                           args=dict(name=lane[0]+' '+lane[1][:8])))
    summary = dict(event_count=len(events), invalid_lines=invalid,
                   incomplete_spans=len(begins), hosts=sorted({r['host'] for r in events}),
                   warning='Same-host wall clock only; cross-host requires clock sync. Nested/parallel spans must not be summed. Files written is not physical print completion.',
                   stages={k:dict(n=len(v),mean_s=statistics.mean(v),max_s=max(v)) for k,v in durations.items()})
    (out/'timeline.log').write_text('\n'.join(lines), encoding='utf-8')
    (out/'events.jsonl').write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in events),encoding='utf-8')
    (out/'trace.json').write_text(json.dumps(dict(traceEvents=chrome),ensure_ascii=False),encoding='utf-8')
    (out/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    return summary


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--out', required=True, type=Path)
    p.add_argument('paths', nargs='+', type=Path)
    a = p.parse_args()
    print(json.dumps(merge(a.paths,a.out),ensure_ascii=False,indent=2))
