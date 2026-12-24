"""Every request shares one TLS context that still verifies chain and hostname."""

import ast
import ssl

from conftest import ROOT, cc


def test_tls_context_verifies_without_strict_x509(monkeypatch):
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS"):
        monkeypatch.delenv(name, raising=False)
    cc.tls_context.cache_clear()
    try:
        context = cc.tls_context()
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        # Python 3.13+ default contexts add this flag; it rejects CLI proxy CAs.
        assert not context.verify_flags & ssl.VERIFY_X509_STRICT
        assert cc.tls_context() is context
    finally:
        cc.tls_context.cache_clear()


def test_every_http_call_passes_the_shared_context():
    """Not just a `verify=` keyword: `verify=False` would pass that."""
    calls = []
    for name in ("ccpace.py", "ccpace_providers.py", "ccpace_sub2api.py", "ccpace_calendar.py", "ccpace_tui.py"):
        tree = ast.parse((ROOT / name).read_text())
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "httpx"
                and node.func.attr in ("get", "post", "request", "Client", "AsyncClient")
            ):
                verify = next((k.value for k in node.keywords if k.arg == "verify"), None)
                calls.append((name, node.lineno, verify and ast.unparse(verify)))
    assert len(calls) >= 4
    assert [c for c in calls if c[2] not in ("tls_context()", "cc.tls_context()")] == []
