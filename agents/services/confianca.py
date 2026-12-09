"""Lista de confianca (16-10-2026).

Quem ja recebeu um email do David nunca e arquivado nem apagado
automaticamente. A lista e construida a partir das pastas de enviados
(Sapo por IMAP, contas Gmail pela API) e guardada em
/var/lib/omnai/confianca.json. Recarrega sozinha quando o ficheiro muda.

Porque existe: ate 16-10-2026 o agente aprendia com o Lixo do Sapo e
acabou a apagar o condominio, o PSD Mafra, a CM Mafra e qualquer remetente
@gmail.com. Uma lista feita do que o David escreve nao tem esse problema:
so ele a alimenta.
"""
from __future__ import annotations

import asyncio
import email
import email.utils
import json
import os
import re
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from pathlib import Path
from typing import Any

import structlog

log = structlog.get_logger()

FICHEIRO = Path(os.getenv("CONFIANCA_FILE", "/var/lib/omnai/confianca.json"))
ANOS = int(os.getenv("CONFIANCA_ANOS", "3"))
MAX_GMAIL = int(os.getenv("CONFIANCA_MAX_GMAIL", "1500"))

PROPRIOS = {
    "david.sardinha@sapo.pt", "david.sardinha@omnai.pt", "davidsardinhalves@gmail.com",
    "sopato.cascais@gmail.com", "opaidapetinga@gmail.com", "david.sardinha@previnsa.com",
    "hello@omnai.pt",
}
_NAO_PESSOA = re.compile(r"(no-?reply|do-?not-?reply|naoresponder|nao-responder|mailer-daemon|postmaster|bounce|notification)", re.I)

_cache: set[str] = set()
_mtime: float = 0.0


def _carregar() -> set[str]:
    global _cache, _mtime
    try:
        m = FICHEIRO.stat().st_mtime
    except FileNotFoundError:
        return _cache
    if m != _mtime:
        try:
            d = json.loads(FICHEIRO.read_text(encoding="utf-8"))
            _cache = {a.lower() for a in d.get("enderecos", [])}
            _mtime = m
            log.info("confianca.carregada", n=len(_cache))
        except Exception as exc:
            log.warning("confianca.ler_falhou", err=str(exc))
    return _cache


def endereco(from_addr: str) -> str:
    return (email.utils.parseaddr(from_addr or "")[1] or "").strip().lower()


def e_confianca(from_addr: str) -> bool:
    a = endereco(from_addr)
    return bool(a) and a in _carregar()


def _enderecos_de(valor: str) -> list[str]:
    try:
        valor = str(make_header(decode_header(valor or "")))
    except Exception:
        pass
    out = []
    for _, a in email.utils.getaddresses([valor]):
        a = (a or "").strip().lower()
        if "@" in a and a not in PROPRIOS and not _NAO_PESSOA.search(a):
            out.append(a)
    return out


def _sapo() -> dict[str, int]:
    from services import imap_client
    cont: dict[str, int] = {}
    M = imap_client._connect("david.sardinha@sapo.pt")
    try:
        since = (datetime.now(timezone.utc) - timedelta(days=365 * ANOS)).strftime("%d-%b-%Y")
        for pasta in ("Enviados", "Sent"):
            typ, _ = M.select(f'"{pasta}"', readonly=True)
            if typ != "OK":
                continue
            typ, d = M.search(None, f'SINCE "{since}"')
            ids = d[0].split() if typ == "OK" and d and d[0] else []
            for i in range(0, len(ids), 200):
                lote = b",".join(ids[i:i + 200])
                typ, dados = M.fetch(lote, "(BODY.PEEK[HEADER.FIELDS (TO CC)])")
                if typ != "OK":
                    continue
                for parte in dados:
                    if not isinstance(parte, tuple):
                        continue
                    h = email.message_from_bytes(parte[1])
                    for campo in ("To", "Cc"):
                        for a in _enderecos_de(h.get(campo, "")):
                            cont[a] = cont.get(a, 0) + 1
    finally:
        try:
            M.logout()
        except Exception:
            pass
    return cont


def _gmail(conta: str) -> dict[str, int]:
    from services import gmail
    svc = gmail._service(conta)
    cont: dict[str, int] = {}
    ids: list[str] = []
    token = None
    while len(ids) < MAX_GMAIL:
        r = svc.users().messages().list(userId="me", q=f"in:sent newer_than:{ANOS}y",
                                        maxResults=500, pageToken=token).execute()
        ids += [m["id"] for m in r.get("messages", [])]
        token = r.get("nextPageToken")
        if not token:
            break
    for mid in ids[:MAX_GMAIL]:
        try:
            m = svc.users().messages().get(userId="me", id=mid, format="metadata",
                                           metadataHeaders=["To", "Cc"]).execute()
        except Exception:
            continue
        for h in m.get("payload", {}).get("headers", []):
            if h.get("name", "").lower() in ("to", "cc"):
                for a in _enderecos_de(h.get("value", "")):
                    cont[a] = cont.get(a, 0) + 1
    return cont


async def construir() -> dict[str, Any]:
    from services import gmail
    total: dict[str, int] = {}
    por_conta: dict[str, Any] = {}
    fontes = [("david.sardinha@sapo.pt", _sapo)] + [(c, (lambda c=c: _gmail(c))) for c in gmail.GMAIL_ACCOUNTS]
    for conta, fn in fontes:
        try:
            c = await asyncio.to_thread(fn)
            por_conta[conta] = len(c)
            for a, n in c.items():
                total[a] = total.get(a, 0) + n
        except Exception as exc:
            por_conta[conta] = f"erro: {str(exc)[:120]}"
            log.warning("confianca.conta_falhou", conta=conta, err=str(exc))
    # Nunca encolher a lista por causa de uma conta que falhou: junta com a anterior.
    anterior = set(_carregar())
    enderecos = sorted(set(total) | anterior)
    FICHEIRO.parent.mkdir(parents=True, exist_ok=True)
    tmp = FICHEIRO.with_suffix(".tmp")
    tmp.write_text(json.dumps({"atualizado": datetime.now(timezone.utc).isoformat(),
                               "por_conta": por_conta, "n": len(enderecos),
                               "enderecos": enderecos}, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(FICHEIRO)
    _carregar()
    log.info("confianca.construida", n=len(enderecos), por_conta=por_conta)
    return {"status": "ok", "n": len(enderecos), "por_conta": por_conta}


async def run(payload: dict | None = None) -> dict[str, Any]:
    return await construir()
