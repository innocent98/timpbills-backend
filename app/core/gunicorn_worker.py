"""Gunicorn worker that hands the trusted-proxy list straight to uvicorn.

gunicorn 23 parses FORWARDED_ALLOW_IPS itself and only accepts single IPs,
so a CIDR such as the Docker bridge range (172.16.0.0/12) crashes the master
at boot. uvicorn's proxy-headers middleware does accept networks, so we read
our own variable, TRUSTED_PROXY_IPS, and pass it via CONFIG_KWARGS, which
UvicornWorker applies after gunicorn's value. gunicorn's own setting keeps
its loopback default and is unused for ASGI.

Never set "*": uvicorn would then trust the leftmost X-Forwarded-For entry,
which a client can forge.
"""

import os

from uvicorn.workers import UvicornWorker

DEFAULT_TRUSTED_PROXY_IPS = "127.0.0.1,::1"


def trusted_proxy_ips() -> str:
    return os.environ.get("TRUSTED_PROXY_IPS", "").strip() or DEFAULT_TRUSTED_PROXY_IPS


class TrustedProxyUvicornWorker(UvicornWorker):
    CONFIG_KWARGS = {
        **UvicornWorker.CONFIG_KWARGS,
        "forwarded_allow_ips": trusted_proxy_ips(),
    }
