"""Mock model whose account is out of quota: every call fails with a fatal
provider error, as a real adapter would report HTTP 429 insufficient_quota.

    python -m reviewer review sample_diff.txt --repo examples/repo \
        --provider mock --mock-script examples/mock_quota.py ; echo $?   # 3
"""

from reviewer.llm import ProviderError


def respond(agent, system, messages, turn):
    raise ProviderError("429 insufficient_quota: monthly spend limit reached", kind="fatal")
