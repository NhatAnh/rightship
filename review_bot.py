"""
review_bot.py: kept so existing callers keep working.

    python review_bot.py sample_diff.txt

used to print one unchecked LLM comment. It now runs the reviewer pipeline
(see README.md) and prints the rendered report; the exit code is the verdict.
The provider and model are configuration (REVIEWER_PROVIDER / REVIEWER_MODEL,
or --provider / --model) instead of a hard-coded "gpt-4", and no credential
lives in the source. Pass --repo to give the reviewer the codebase; without
it the review is diff-only and cannot PASS.

New callers should use `python -m reviewer review ...` directly.
"""

import sys

from reviewer.cli import main

if __name__ == "__main__":
    sys.exit(main(["review", *sys.argv[1:]]))
