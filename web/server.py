#!/usr/bin/env python3
"""Painel de Tasks no celular: login contra o MySQL de casa, depois a mesma CLI `cmux-gtk tasks` que os agentes usam.

    server.py                      sobe o servidor (127.0.0.1; o Cloudflare Tunnel aponta para ele)
    server.py create-user NOME     cria o login (ou troca a senha); a senha é pedida no terminal
Configuração em ~/.config/cmux-tasks/env (permissão 600)."""
import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import pymysql
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError

HERE = os.path.dirname(os.path.abspath(__file__))
CONF = os.path.expanduser("~/.config/cmux-tasks")
COLUMNS, RESULTS = {"todo", "doing", "done"}, {"ok", "failed"}
PRIORITIES, TAGS = {"urgent", "high", "medium", "low"}, {"feature", "bug", "idea", "doubt", "waiting"}
ID = re.compile(r"^[0-9a-f]{4,32}$")
STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/style.css": ("style.css", "text/css; charset=utf-8"), "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json")}
SESSION_DAYS, MAX_BODY = 7, 16 * 1024
IP_LIMIT, IP_WINDOW, USER_LIMIT, LOCK_MINUTES = 8, 900, 5, 15  # falhas por IP em 15 min; falhas seguidas por usuário

ph = PasswordHasher()
DUMMY = ph.hash("sem-usuario")  # a verificação roda mesmo sem usuário, para o tempo não revelar quem existe
fails, fails_lock = {}, threading.Lock()


def load_env():
    cfg = {}
    with open(os.path.join(CONF, "env")) as f:
        for line in f:
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.rstrip("\n").split("=", 1)
                cfg[k.strip()] = v
    return cfg


CFG = load_env()
PROXY_KEY = CFG.get("PROXY_KEY", "")  # se existir, só o proxy do Pages (que a envia em X-Proxy-Key) é atendido
SESSION = CFG.get("WEB_SESSION", "main")
WORKSPACES = [w.strip() for w in CFG.get("WEB_WORKSPACES", "CMUX").split(",") if w.strip()]
GTK = os.path.expanduser(CFG.get("CMUX_GTK", "~/.local/bin/cmux-gtk"))


def db():
    # TLS obrigatório e verificado contra o CA do próprio servidor MySQL (ca.pem); sem ele, a conexão falha.
    return pymysql.connect(host=CFG["DB_HOST"], port=int(CFG.get("DB_PORT", 3306)), user=CFG["DB_USER"], password=CFG["DB_PASSWORD"],
                           database=CFG["DB_NAME"], charset="utf8mb4", autocommit=True, connect_timeout=5,
                           ssl_ca=os.path.expanduser(CFG.get("DB_CA", os.path.join(CONF, "ca.pem"))), ssl_verify_cert=True,
                           ssl_verify_identity=False)  # o certificado automático do MySQL não traz o IP; o CA fixado basta


def sha(token):
    return hashlib.sha256(token.encode()).hexdigest()


class Denied(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


def login(ip, username, password):
    now = time.time()
    with fails_lock:
        recent = [t for t in fails.get(ip, []) if now - t < IP_WINDOW]
        fails[ip] = recent
        if len(recent) >= IP_LIMIT:
            raise Denied(429, "Muitas tentativas. Espere alguns minutos.")
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, password_hash, locked_until > NOW() FROM users WHERE username=%s AND active=1", (username,))
        row = cur.fetchone()
        try:
            ph.verify(row[1] if row else DUMMY, password)
            ok = row is not None and not row[2]
        except (VerifyMismatchError, InvalidHashError):
            ok = False
        if not ok:
            with fails_lock:
                fails[ip].append(now)
            if row:
                cur.execute("UPDATE users SET failed_logins=failed_logins+1, locked_until=IF(failed_logins>=%s, NOW()+INTERVAL %s MINUTE, locked_until) WHERE id=%s",
                            (USER_LIMIT, LOCK_MINUTES, row[0]))
            raise Denied(401, "Usuário ou senha incorretos.")  # a mesma mensagem para usuário inexistente, errado ou bloqueado
        cur.execute("UPDATE users SET failed_logins=0, locked_until=NULL WHERE id=%s", (row[0],))
        if ph.check_needs_rehash(row[1]):
            cur.execute("UPDATE users SET password_hash=%s WHERE id=%s", (ph.hash(password), row[0]))
        cur.execute("DELETE FROM sessions WHERE expires_at < NOW()")
        token = secrets.token_urlsafe(32)
        cur.execute("INSERT INTO sessions (token_hash, user_id, expires_at, ip) VALUES (%s, %s, NOW()+INTERVAL %s DAY, %s)", (sha(token), row[0], SESSION_DAYS, ip))
        return token


def whoami(token):
    if not token:
        return None
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT u.username FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=%s AND s.expires_at > NOW() AND u.active=1", (sha(token),))
        row = cur.fetchone()
        return row[0] if row else None


def cli(ws, *args):
    if ws not in WORKSPACES:
        raise Denied(400, "Workspace desconhecida.")
    env = {k: v for k, v in os.environ.items() if k not in ("CMUX_TUI_TERMINAL_ID", "CMUX_TUI_SOCKET")}
    run = subprocess.run([GTK, "tasks", "-w", ws, "--session", SESSION, *args], capture_output=True, text=True, timeout=15, env=env, cwd=os.path.expanduser("~"))
    if run.returncode:
        raise Denied(400, (run.stderr.strip() or "Erro na CLI de tasks.")[:300])
    return run.stdout.strip()


def text(body, key, limit, required=False):
    value = body.get(key)
    if value is None:
        if required:
            raise Denied(400, f"Falta {key}.")
        return None
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise Denied(400, f"{key} inválido.")
    return value.strip()


def choice(body, key, allowed):
    value = body.get(key)
    if value is not None and value not in allowed:
        raise Denied(400, f"{key} inválido.")
    return value


def tag_list(body):
    tags = body.get("tags")
    if tags is None:
        return None
    if not isinstance(tags, list) or not set(tags) <= TAGS:
        raise Denied(400, "tags inválidas.")
    return ",".join(tags)


def add_task(ws, body):
    args = ["add", "--column", choice(body, "column", COLUMNS) or "todo"]
    if (p := choice(body, "priority", PRIORITIES)):
        args += ["--priority", p]
    if (t := tag_list(body)):
        args += ["--tags", t]
    if (d := text(body, "description", 4000)):
        args.append(f"--description={d}")
    return {"id": cli(ws, *args, "--", text(body, "title", 200, required=True))}


def post(path, body, ws):
    parts = path.strip("/").split("/")  # api tasks [id verb]
    if len(parts) == 2 and parts[1] == "tasks":
        return add_task(ws, body)
    if len(parts) == 4 and parts[1] == "tasks" and ID.match(parts[2]):
        if parts[3] == "move" and (column := choice(body, "column", COLUMNS)):
            cli(ws, "move", parts[2], column)
            return {"ok": True}
        if parts[3] == "resolve" and (result := choice(body, "result", RESULTS)):
            cli(ws, "resolve", parts[2], result)
            return {"ok": True}
    raise Denied(404, "Não existe.")  # sem delete e sem editar pelo celular na primeira versão


class Handler(BaseHTTPRequestHandler):
    server_version = "cmux-tasks"
    sys_version = ""
    timeout = 15  # um cliente que para no meio do pedido não prende a thread

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.client_ip(), fmt % args))

    def client_ip(self):
        # com PROXY_KEY, a conexão vem do túnel (127.0.0.1) e o proxy do Pages informa o IP real em X-Real-IP
        return (self.headers.get("X-Real-IP") or self.client_address[0]) if PROXY_KEY else self.client_address[0]

    def send(self, status, payload=b"", ctype="application/json", extra=()):
        body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; manifest-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
        for name, value in extra:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def token(self):
        for part in self.headers.get("Cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == "sid":
                return value
        return None

    def handle_any(self, method):
        try:
            if PROXY_KEY and not hmac.compare_digest(self.headers.get("X-Proxy-Key", "").encode(), PROXY_KEY.encode()):
                raise Denied(403, "Pedido recusado.")  # quem achar o endereço do túnel não passa daqui
            url, _, query = self.path.partition("?")
            if method == "GET" and url in STATIC:
                name, ctype = STATIC[url]
                with open(os.path.join(HERE, name), "rb") as f:
                    return self.send(200, f.read(), ctype)
            if not url.startswith("/api/"):
                raise Denied(404, "Não existe.")
            body = {}
            if method == "POST":
                if self.headers.get("X-Requested-With") != "cmux-tasks":  # um formulário de outro site não consegue enviar este cabeçalho
                    raise Denied(403, "Pedido recusado.")
                size = int(self.headers.get("Content-Length") or 0)
                if size < 0:
                    raise Denied(400, "Pedido inválido.")  # read(-1) esperaria o cliente fechar
                if size > MAX_BODY:
                    raise Denied(413, "Pedido grande demais.")
                body = json.loads(self.rfile.read(size) or b"{}")
                if not isinstance(body, dict):
                    raise Denied(400, "JSON inválido.")
            if url == "/api/login" and method == "POST":
                token = login(self.client_ip(), text(body, "username", 64, True), text(body, "password", 256, True))
                cookie = f"sid={token}; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age={SESSION_DAYS * 86400}"
                return self.send(200, {"ok": True}, extra=[("Set-Cookie", cookie)])
            user = whoami(self.token())
            if not user:
                raise Denied(401, "Entre de novo.")
            if url == "/api/logout" and method == "POST":
                with db() as conn, conn.cursor() as cur:
                    cur.execute("DELETE FROM sessions WHERE token_hash=%s", (sha(self.token()),))
                return self.send(200, {"ok": True}, extra=[("Set-Cookie", "sid=; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age=0")])
            if url == "/api/me" and method == "GET":
                return self.send(200, {"user": user, "workspaces": WORKSPACES})
            if method == "GET" and url == "/api/tasks":
                return self.send(200, json.loads(cli(parse_qs(query).get("ws", [""])[0], "list", "--json") or "[]"))
            if method != "POST":
                raise Denied(404, "Não existe.")
            ws = body.pop("ws", "")
            return self.send(200, post(url, body, ws if isinstance(ws, str) else ""))
        except Denied as e:
            self.send(e.status, {"error": e.message})
        except pymysql.err.Error as e:
            sys.stderr.write(f"banco: {e}\n")
            self.send(503, {"error": "Banco indisponível."})
        except subprocess.TimeoutExpired:
            self.send(504, {"error": "A CLI não respondeu."})
        except (ValueError, TypeError):  # TypeError: JSON com lista onde se espera texto, como {"tags": [[1]]}
            self.send(400, {"error": "Pedido inválido."})

    def do_GET(self):
        self.handle_any("GET")

    def do_POST(self):
        self.handle_any("POST")


def create_user(name):
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,64}", name):
        sys.exit("usuário: 3 a 64 letras, números, . _ -")
    password = getpass.getpass("Senha (mín. 12 caracteres): ")
    if len(password) < 12 or password != getpass.getpass("Repita a senha: "):
        sys.exit("senha curta demais ou diferente")
    with db() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO users (username, password_hash) VALUES (%s, %s) ON DUPLICATE KEY UPDATE password_hash=VALUES(password_hash), failed_logins=0, locked_until=NULL, active=1",
                    (name, ph.hash(password)))
        cur.execute("DELETE s FROM sessions s JOIN users u ON u.id=s.user_id WHERE u.username=%s", (name,))  # trocar a senha derruba as sessões abertas
    print(f"login '{name}' pronto")


if __name__ == "__main__":
    if sys.argv[1:2] == ["create-user"] and len(sys.argv) == 3:
        create_user(sys.argv[2])
    elif len(sys.argv) == 1:
        port = int(CFG.get("WEB_PORT", 8787))
        print(f"cmux-tasks em http://127.0.0.1:{port}", flush=True)
        ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
    else:
        sys.exit(__doc__)
