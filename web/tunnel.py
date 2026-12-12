#!/usr/bin/env python3
"""Abre um túnel rápido do cloudflared até o servidor web e grava o endereço dele no KV do Cloudflare Pages (chave "backend").

O endereço trycloudflare.com muda a cada reinício; a função do Pages lê o KV, então a página nunca precisa de redeploy.
Ao sair, apaga a chave: sem túnel, o Pages responde "backend não configurado" em vez de apontar para um endereço morto."""
import os
import re
import signal
import subprocess
import sys
import urllib.request

CONF = os.path.expanduser("~/.config/cmux-tasks")
CLOUDFLARED = os.path.expanduser("~/.local/bin/cloudflared")
ADDRESS = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


def read_env(name):
    values = {}
    with open(os.path.join(CONF, name)) as f:
        for line in f:
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.rstrip("\n").split("=", 1)
                values[key.strip()] = value
    return values


cf, web = read_env("cloudflare"), read_env("env")
KV_URL = f"https://api.cloudflare.com/client/v4/accounts/{cf['CLOUDFLARE_ACCOUNT_ID']}/storage/kv/namespaces/{cf['TASKS_KV_ID']}/values/backend"
AUTH = {"X-Auth-Email": cf["CLOUDFLARE_EMAIL"], "X-Auth-Key": cf["CLOUDFLARE_API_KEY"]}


def kv(method, value=None):
    request = urllib.request.Request(KV_URL, method=method, headers={**AUTH, "Content-Type": "text/plain"}, data=value.encode() if value else None)
    with urllib.request.urlopen(request, timeout=20) as response:
        return response.status


child = subprocess.Popen([CLOUDFLARED, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{web.get('WEB_PORT', '8787')}"],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
signal.signal(signal.SIGTERM, lambda *_: child.terminate())
try:
    for line in child.stdout:
        found = ADDRESS.search(line)
        if found and found.group(0) != "https://api.trycloudflare.com":
            kv("PUT", found.group(0))
            print(f"tunel em {found.group(0)} (gravado no KV)", flush=True)
finally:
    child.terminate()
    try:
        kv("DELETE")
    except OSError as e:
        print(f"não consegui limpar o KV: {e}", file=sys.stderr)
sys.exit(child.wait())
