"""Does the Course Assistant's router still sort requests right? Run it after any change to `ROUTER_SYSTEM`.

    python devtools/router_check.py        (about a minute; sends only these made-up requests to Gemini)

Every request is paid by the owner's key, the one professors use, under a monthly spending cap. While you work on one
kind of request, name it (`router_check.py dates question`), or give a number for that many spread over the rest
(`router_check.py passing 40`); run all of them once, at the end, when the instructions changed a lot.

`router_cases.json` holds every labelled request used since December 18, 2026. Add the ones you find wrong. A label
is what today's router should answer; a request that only makes sense after another turn does not belong here.
"""

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from musai.assistant import course_reader  # noqa: E402


def main() -> int:
    cases = json.loads((HERE / "router_cases.json").read_text(encoding="utf-8"))
    named, spread = [arg for arg in sys.argv[1:] if not arg.isdigit()], sum(int(arg) for arg in sys.argv[1:] if arg.isdigit())
    pairs = [(prompt, kind) for kind, prompts in cases.items() for prompt in prompts if kind in (named or ([] if spread else cases))]
    rest = [(prompt, kind) for kind, prompts in cases.items() for prompt in prompts if kind not in named]
    pairs += rest[::-(-len(rest) // spread)] if spread else []
    with ThreadPoolExecutor(5) as pool:
        answers = list(pool.map(lambda pair: course_reader.route(pair[0]), pairs))
    if failed := sum(not result.ok for _, result in answers):
        reasons = sorted({str(result.reason) for _, result in answers if not result.ok})
        print(f"{failed} requests got no answer from Gemini ({', '.join(reasons)}).")
    wrong = [(prompt, kind, got) for (prompt, kind), (got, result) in zip(pairs, answers) if result.ok and got != kind]
    for prompt, kind, got in wrong:
        print(f"{got} instead of {kind}: {prompt}")
    print(f"{len(pairs) - failed - len(wrong)} of {len(pairs)} right.")
    return 1 if wrong or failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
