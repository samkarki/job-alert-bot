#!/usr/bin/env python3
"""Tailor your resume to one job posting, honestly.

  python tailor.py --url "https://job-boards.greenhouse.io/..."
  python tailor.py --file posting.txt

It reads resume.txt, shows which of the posting's keywords you already cover
and which you don't, then:
  - if ANTHROPIC_API_KEY is set and `pip install anthropic` is done, it writes
    tailored_resume.md for you to review;
  - otherwise it writes tailor_prompt.txt that you can paste into Claude chat.

It never invents experience, and it never submits anything for you.
"""
import argparse
import os
import sys
import urllib.request
from pathlib import Path

from job_watcher import UA, find_terms, strip_html

ROOT = Path(__file__).resolve().parent

SYSTEM = (
    "You tailor resumes. Rules: use ONLY facts already in the candidate's resume. "
    "Never invent employers, titles, dates, metrics, tools, degrees or skills. "
    "You may reorder bullets, tighten wording, and mirror the posting's terminology "
    "where the resume already shows that experience. Keep it to one page of "
    "plain text/markdown that is friendly to applicant tracking systems. "
    "After the resume, add a section 'Gaps' listing posting keywords the resume "
    "does NOT support, so the candidate can decide whether they have that "
    "experience to add truthfully."
)


def read_posting(args):
    if args.file:
        return Path(args.file).read_text(encoding="utf-8")
    req = urllib.request.Request(args.url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        return strip_html(r.read().decode("utf-8", errors="replace"))


def build_prompt(resume, posting):
    return (
        f"{SYSTEM}\n\n=== MY RESUME ===\n{resume}\n\n"
        f"=== JOB POSTING ===\n{posting[:15000]}\n\n"
        "Rewrite my resume for this posting following the rules above."
    )


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--url")
    src.add_argument("--file")
    ap.add_argument("--resume", default=str(ROOT / "resume.txt"))
    args = ap.parse_args()

    resume_path = Path(args.resume)
    if not resume_path.exists():
        sys.exit(f"Put your resume as plain text in {resume_path}")
    resume = resume_path.read_text(encoding="utf-8")

    try:
        posting = read_posting(args)
    except Exception as e:
        sys.exit(f"Could not read the posting ({e}). Paste it into a file and use --file.")

    job_terms = find_terms(posting)
    have = set(find_terms(resume))
    print("Posting keywords you cover :", ", ".join(t for t in job_terms if t in have) or "-")
    print("Posting keywords not on resume:", ", ".join(t for t in job_terms if t not in have) or "-")
    print("(Only add the second list if you genuinely have that experience.)\n")

    prompt = build_prompt(resume, posting)
    key = os.environ.get("ANTHROPIC_API_KEY")
    if key:
        try:
            import anthropic

            msg = anthropic.Anthropic(api_key=key).messages.create(
                model="claude-sonnet-5-5",
                max_tokens=4000,
                system=SYSTEM,
                messages=[{"role": "user", "content": prompt.split("\n\n", 1)[1]}],
            )
            out = ROOT / "tailored_resume.md"
            out.write_text(msg.content[0].text, encoding="utf-8")
            print(f"Wrote {out}. Review it before you use it.")
            return
        except ImportError:
            print("`pip install anthropic` to enable API mode; writing a paste-able prompt instead.")

    out = ROOT / "tailor_prompt.txt"
    out.write_text(prompt, encoding="utf-8")
    print(f"Wrote {out}. Paste its contents into a Claude chat to get your tailored resume.")


if __name__ == "__main__":
    main()
