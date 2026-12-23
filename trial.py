"""Trial only: replace the paid request with a hand-written answer in a copy of the Action."""
import json, pathlib, re
f = pathlib.Path("trial-action/action.yml"); s = f.read_text()
g = lambda o, n, b: dict(path="sample.py", old=o, new=n, harm="h <b>x</b> @octocat", why_missed="w", severity="serious", **{"break": b})
data = {"findings": [g("x * 2", "x * 3", "price"), g("x - 3", "x - 4", "refund ::error::x")]}
a = s.index("    - name: Propose breaks"); b = s.index("    - name: Check in the sandbox")
step = f"""    - name: Propose breaks
      id: propose
      if: steps.prepare.outputs.ready == 'true'
      shell: bash
      env:
        WORK: ${{{{ steps.prepare.outputs.work }}}}
        DATA: '{json.dumps(data)}'
      run: printf '%s' "$DATA" > "$WORK/proposals.json"

"""
f.write_text(s[:a] + step + s[b:])
