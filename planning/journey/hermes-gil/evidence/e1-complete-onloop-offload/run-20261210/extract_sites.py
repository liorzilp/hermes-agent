"""Extract the per-flow census (the door sites each T1 flow's refusal names) from the
recorded suite output into t1-suite-sites.txt."""
import json
import re
import sys
from pathlib import Path

LANE = Path(__file__).resolve().parent
output = (LANE / 't1-suite.output').read_text()

flows: list[tuple[str, set[str]]] = []
current = None
for line in output.splitlines():
    header = re.match(r'^_{3,} (test_[a-z_]+) _{3,}$', line.strip()) or \
        re.match(r'^_{5,} (.+?) _{5,}$', line.strip())
    if header and line.startswith('_'):
        current = header.group(1).strip()
        flows.append((current, set()))
        continue
    if current and 'state.db was touched on the event loop thread:' in line:
        sites = re.findall(r"'(read|write)@([^':]+):([^']+)'", line)
        flows[-1][1].update(f"{kind}@{path}:{func}" for kind, path, func in sites)

lines = []
for name, sites in flows:
    lines.append(f"## {name}")
    for site in sorted(sites):
        lines.append(f"  {site}")
    lines.append("")
(Path(LANE / 't1-suite-sites.txt')).write_text("\n".join(lines), encoding='utf-8')

census = {name: sorted(sites) for name, sites in flows}
(LANE / 't1-suite-census.json').write_text(json.dumps(census, indent=1) + "\n", encoding='utf-8')
print(f"{len(flows)} flows; total distinct doors:",
      len({s for _, sites in flows for s in sites}))
for name, sites in census.items():
    print(f"- {name}: {len(sites)} doors")
