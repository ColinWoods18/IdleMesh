"""How long a model takes on homework questions of rising difficulty, as a student would see it.

Uses the pilot session (scripts/pilot.py login). Each question is asked alone, one after another, with the
site's own output limit. For each: time to the first visible word, total time, hidden reasoning and visible
tokens, and whether the final answer is right. The `chat` set measures follow-up questions: a long pasted
text, then short questions about it, where the whole conversation goes back to the model every time.

  python scripts/homework_bench.py --list                     the questions
  python scripts/homework_bench.py                            everything, easiest first
  python scripts/homework_bench.py --only chat                one set or question
  python scripts/homework_bench.py --only calc2 --repeat 3

Results are written after every question to experiments/llamacpp-feasibility/results/, so a stopped run keeps
what it measured. A slow model can need many minutes for a hard question; nothing here gives up before the
coordinator does.
"""
import argparse
import json
import math
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pilot  # noqa: E402

FINAL = "\n\nShow the steps a student needs. End with one line that starts with 'Final answer:'."
NOTES = " ".join([
    "A sequence of functions f_n converges pointwise to f on a set E if for every x in E and every epsilon > 0 "
    "there is an N, which may depend on x, with |f_n(x) - f(x)| < epsilon for all n >= N.",
    "It converges uniformly if one N works for every x in E at once; equivalently, the supremum over E of "
    "|f_n(x) - f(x)| tends to 0.",
    "Uniform convergence preserves continuity: if every f_n is continuous and f_n converges uniformly to f, then f "
    "is continuous. The proof splits |f(x) - f(a)| into three parts, each made smaller than epsilon / 3.",
    "Pointwise convergence does not: on [0, 1] the functions x^n converge to 0 for x < 1 and to 1 at x = 1.",
    "On a bounded interval uniform convergence also lets the limit pass through the integral, because the "
    "difference of the integrals is at most (b - a) times the supremum of |f_n - f|.",
    "Derivatives need more: sin(n x) / sqrt(n) converges uniformly to 0, yet its derivatives sqrt(n) cos(n x) do "
    "not converge. The usual theorem asks that the derivatives converge uniformly and that f_n(x_0) converges at "
    "one point.",
    "The Weierstrass M-test: if |g_n(x)| <= M_n on E and the series of M_n converges, the series of g_n converges "
    "uniformly and absolutely on E. It shows a power series converges uniformly on every closed interval inside "
    "its radius of convergence, though perhaps not on the whole open interval.",
    "Dini's theorem is a partial converse: on a compact set, if continuous f_n decrease pointwise to a continuous "
    "limit, the convergence is uniform. Compactness, continuity of the limit and monotonicity are all needed.",
    "Arzela-Ascoli: a sequence of functions on a compact set that is uniformly bounded and equicontinuous has a "
    "uniformly convergent subsequence.",
])

# id, set, class level, the messages of each turn, and the value of the final answer (None: read it yourself).
QUESTIONS = [
    ("arith", "ladder", "arithmetic", ["What is 17 * 23? Reply with the number only."], 391),
    ("algebra", "ladder", "college algebra",
     ["Solve 2x^2 - 7x + 3 = 0. Give the larger root as the final answer." + FINAL], 3),
    ("calc1", "ladder", "calculus I",
     ["Squares of side x are cut from the corners of a 12 inch by 12 inch sheet and the sides are folded up to make "
      "an open box. What is the largest possible volume, in cubic inches?" + FINAL], 128),
    ("calc2", "ladder", "calculus II",
     ["Evaluate the integral of x^2 e^(-x) from x = 0 to x = 1. Give the exact value, and a decimal to four places "
      "as the final answer." + FINAL], 2 - 5 / math.e),
    ("diffeq", "ladder", "differential equations",
     ["Solve y'' + 4y = sin(2x) with y(0) = 1 and y'(0) = 0. Give y(x), and y(pi) as a decimal to four places as the "
      "final answer." + FINAL], 1 - math.pi / 4),
    ("analysis", "ladder", "real analysis",
     ["Let f_n(x) = n x (1 - x^2)^n on [0, 1].\n(a) Find the pointwise limit f, with proof.\n(b) Compute the limit of "
      "the integral of f_n over [0, 1] as n goes to infinity.\n(c) Prove whether or not f_n converges to f uniformly."
      "\nGive the value from part (b) as the final answer." + FINAL], 0.5),
    ("problemset", "ladder", "graduate problem set",
     ["Here is my homework set. Please help me with all of it.\n\n1. Prove that every group of order 15 is cyclic.\n"
      "2. Let T be a linear operator on a finite-dimensional complex vector space with T^3 = T. Prove that T is "
      "diagonalizable.\n3. Let f be entire with |f(z)| <= 1 + |z|^(1/2) for all z. Prove that f is constant.\n4. Use "
      "residues to compute the integral of 1 / (x^4 + 1) over the whole real line.\n\nGive the value from problem 4 "
      "as a decimal to four places as the final answer." + FINAL], math.pi / math.sqrt(2)),
    ("notes", "chat", "follow-up questions on pasted notes",
     ["These are my notes from class:\n\n" + NOTES + "\n\nIn one sentence, what is the difference between pointwise "
      "and uniform convergence?",
      "In one sentence, why does x^n on [0, 1] not converge uniformly?",
      "In one sentence, which theorem in my notes would I use for a series of functions?"], None),
]


def is_right(answer: str, want: float | None) -> bool | None:
    """Whether the last 'Final answer' line (or a bare number) holds `want`, to the four places asked for."""
    if want is None:
        return None
    lines = [ln for ln in answer.splitlines() if "final answer" in ln.lower()]
    text = answer[answer.lower().rfind("final answer"):] if lines else answer
    text = text.replace("\u2212", "-").replace(",", "")
    # LaTeX fractions, \frac12 or \frac{1}{2}, and plain ones, as decimals.
    text = re.sub(r"\\[dt]?frac\s*(?:\{(\d+)\}\s*\{(\d+)\}|(\d)\s*(\d))",
                  lambda m: f"{m[1] or m[3]}/{m[2] or m[4]}", text)
    text = re.sub(r"(\d+)/([1-9]\d*)", lambda m: str(int(m[1]) / int(m[2])), text)
    return any(abs(float(n) - want) <= 1e-4 for n in re.findall(r"-?\d+(?:\.\d+)?", text))


class Site:
    def __init__(self):
        self.state = pilot.load()
        self.c = pilot.client(self.state)
        self.gid = self.state["group_id"]

    def get(self, path: str, **kw) -> dict | list:
        """A read, tried again while the network is away: a hard question outlives a dropped VPN."""
        for attempt in range(60):
            try:
                return pilot.check(self.c.get(path, **kw))
            except httpx.HTTPError:
                time.sleep(min(30, 2 + attempt))
        sys.exit("The coordinator did not answer for about 25 minutes.")

    def ask(self, model: str, text: str, branch: str | None, max_tokens: int | None) -> dict:
        body = {"model": model, "visibility": "private", "messages": [{"role": "user", "content": text}]}
        if branch:
            body["branch_id"] = branch
        if max_tokens:
            body["max_output_tokens"] = max_tokens
        t0 = time.time()
        r = pilot.check(self.c.post("/api/v1/requests", json=body))
        while (s := self.get(r["status_url"]))["status"] not in ("completed", "failed", "cancelled", "expired"):
            time.sleep(1)
        elapsed = time.time() - t0
        msgs = self.get(f"/api/v1/conversations/{s['branch_id']}")["messages"]
        answer = msgs[-1]["content"] if msgs and msgs[-1]["role"] == "assistant" else ""
        ev = next((e for e in self.get("/api/v1/metrics/inference-events") if e["request_id"] == r["request_id"]), {})
        return {"request_id": r["request_id"], "branch": s["branch_id"], "status": s["status"],
                "error_code": s["error_code"], "finish_reason": s["finish_reason"], "elapsed_s": round(elapsed, 1),
                "answer": answer, "event": ev}


def figures(run: dict) -> dict:
    """What a person reads: seconds to the first word, tokens read, reused, thought and shown, and the speed."""
    ev, t = run["event"], run["event"].get("timings") or {}
    made, shown = t.get("predicted_n"), ev.get("completion_tokens")
    return {"first_word_s": round(ev["ttft_ms"] / 1000, 1) if ev.get("ttft_ms") else None,
            "total_s": run["elapsed_s"], "read_tokens": t.get("prompt_n"), "reused_tokens": t.get("cache_n"),
            "read_s": round(t["prompt_ms"] / 1000, 1) if t.get("prompt_ms") else None,
            "hidden_tokens": max(0, made - shown) if made and shown is not None else None, "shown_tokens": shown,
            "tokens_per_s": round(1000 / t["predicted_per_token_ms"], 2) if t.get("predicted_per_token_ms") else None}


def main() -> None:
    for out in (sys.stdout, sys.stderr):
        out.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="Homework questions of rising difficulty, timed as a student sees them")
    ap.add_argument("--only", action="append", help="a question or a set (ladder, chat); may be given more than once")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--max-tokens", type=int, help="output limit; the site's default when left out")
    ap.add_argument("--label", default="homework", help="goes in the result file's name")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    chosen = [q for q in QUESTIONS if not a.only or q[0] in a.only or q[1] in a.only]
    if not chosen:
        sys.exit("No such question or set. See --list.")
    if a.list:
        for qid, group, level, turns, _ in chosen:
            print(f"{qid:<11} {group:<7} {level}: {turns[0][:90]!r}{f' (+{len(turns) - 1} follow-ups)' * (len(turns) > 1)}")
        return
    site = Site()
    dep = site.get(f"/api/v1/groups/{site.gid}/deployment")
    if dep["state"] != "ready":
        sys.exit("No ready deployment. Run: python scripts/pilot.py deploy")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = pilot.ROOT / "experiments" / "llamacpp-feasibility" / "results" / f"{a.label}-{stamp}.json"
    out = {"benchmark": a.label, "utc": stamp, "deployment": dep, "runs": []}
    print(f"{dep['model']} -> {path}", flush=True)
    for rep in range(a.repeat):
        for qid, group, level, turns, want in chosen:
            branch = None
            for n, text in enumerate(turns, 1):
                run = site.ask(dep["model"], text, branch, a.max_tokens)
                branch = run["branch"]
                run.update(question=qid, set=group, level=level, turn=n, repeat=rep + 1,
                           right=is_right(run["answer"], want), figures=figures(run))
                out["runs"].append(run)
                path.write_text(json.dumps(out, indent=2), encoding="utf-8")
                verdict = {True: "right", False: "CHECK", None: "-"}[run["right"]]
                print(f"{qid}/{n} {run['status']} ({run['finish_reason'] or run['error_code']}) {verdict} "
                      + json.dumps(run["figures"]), flush=True)
                if run["status"] != "completed":
                    break


if __name__ == "__main__":
    main()
