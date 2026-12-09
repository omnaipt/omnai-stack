"""Enviar o pacote a contabilidade a partir da app (09-12-2026).

Ate hoje a app so criava rascunhos: quem enviava era o David, a mao. A pedido
dele, o botao passa a enviar. Tres cuidados, porque um email enviado nao volta:

  1. nada sai sem pre-visualizacao: destinatario, remetente, assunto, texto e
     lista de anexos sao mostrados e editaveis antes do envio;
  2. o envio so acontece no pedido POST feito pelo clique dele; nenhum worker
     nem agendamento chama isto;
  3. so depois de o Gmail confirmar e que as faturas passam a "entregue", e
     fica registo do que foi (tabela contab_envios).

Vai tudo em anexo (faturas validadas sem problema, extratos originais, CSV dos
movimentos e um resumo em texto). Um segundo envio no mesmo mes leva so o que
entrou depois: e um complemento.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import re
from datetime import date
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

log = structlog.get_logger()
router = APIRouter()

MAX_ANEXOS = 22 * 1024 * 1024          # o Gmail recusa mensagens acima de 25 MB (com a codificacao)
RE_EMAIL = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")
MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto",
         "setembro", "outubro", "novembro", "dezembro"]

DDL = """
CREATE TABLE IF NOT EXISTS contab_destinos (
    empresa text PRIMARY KEY,
    para    text NOT NULL,
    de      text NOT NULL,
    actualizado_em timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS contab_envios (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    empresa    text NOT NULL,
    mes        text NOT NULL,
    para       text NOT NULL,
    de         text NOT NULL,
    assunto    text NOT NULL,
    anexos     jsonb NOT NULL,
    faturas    integer NOT NULL DEFAULT 0,
    message_id text,
    enviado_em timestamptz NOT NULL DEFAULT now()
);
"""
_ok = False


async def _garantir(conn) -> None:
    global _ok
    if not _ok:
        await conn.execute(DDL)
        _ok = True


def mes_extenso(mes: str) -> str:
    return "%s de %s" % (MESES[int(mes[5:7]) - 1], mes[:4])


def _de(rotulo: str) -> str:
    """'de novembro de 2026' / 'do 4.º trimestre de 2026'."""
    return ("do " if rotulo[:1].isdigit() else "de ") + rotulo


def _eur(v: Any) -> str:
    return ("%.2f" % float(v)).replace(".", ",")


SMTP = {"sapo.pt": ("smtp.sapo.pt", 465)}          # login testado a 09-12-2026 com as credenciais do IMAP
PASTA_ENVIADOS = {"sapo.pt": "Enviados"}
# Conta de que sai o pacote de cada entidade (David, 09-12-2026). O destinatario
# (a contabilidade) escreve-se no primeiro envio e fica guardado em contab_destinos.
REMETENTE = {"Sopato": "sopato.cascais@gmail.com", "ENI": "david.sardinha@sapo.pt"}


def contas_gmail() -> list[str]:
    try:
        from services import gmail
        return list(gmail.GMAIL_ACCOUNTS)
    except Exception:
        return []


def contas_smtp() -> list[str]:
    """Caixas IMAP da app cujo dominio tem SMTP conhecido (hoje, o Sapo)."""
    try:
        from services import imap_client
        return [c for c in imap_client.available_accounts() if c.rsplit("@", 1)[-1] in SMTP]
    except Exception:
        return []


def contas_envio() -> list[str]:
    return contas_gmail() + contas_smtp()


def destino_por_omissao(empresa: str) -> dict:
    """O que ja estava configurado para o pacote mensal (so a OMNAI, ate hoje)."""
    try:
        from workers import fecho_pacote
        cfg = fecho_pacote.config().get(empresa) or {}
    except Exception:
        cfg = {}
    return {"para": ", ".join(cfg.get("contabilidade") or []),
            "de": cfg.get("conta_gmail") or REMETENTE.get(empresa, "")}


def enderecos(texto: str) -> list[str] | None:
    partes = [p.strip() for p in re.split(r"[,;]", texto or "") if p.strip()]
    if not partes or not all(RE_EMAIL.match(p) for p in partes):
        return None
    return partes


# ------------------------------------------------------------- conteudo

async def recolher(conn, empresa: str, mes: str) -> dict:
    """O que iria neste envio, sem enviar nada."""
    import contabilidade_api as c
    from services import movimentos_db

    await c._garantir(conn)
    await _garantir(conn)
    per = c.periodo(empresa, mes)
    de, ate = per["de"], per["ate"]
    fats = [dict(r) for r in await conn.fetch(
        """SELECT id, fornecedor, data_fatura, valor, moeda, referencia, ficheiro
             FROM faturas WHERE empresa=$1 AND mes BETWEEN $2 AND $3 AND estado='validada' AND aviso IS NULL
            ORDER BY data_fatura NULLS LAST, fornecedor""", empresa, de, ate)]
    ja = [dict(r) for r in await conn.fetch(
        "SELECT para, enviado_em, faturas, anexos FROM contab_envios WHERE empresa=$1 AND mes=$2 ORDER BY enviado_em",
        empresa, per["chave"])]
    ja_nomes = {n for e in ja for n in json.loads(e["anexos"])}
    exts = [dict(r) for r in await conn.fetch(
        """SELECT DISTINCT ON (ficheiro) banco, ficheiro, nome_original, n_linhas FROM extratos_bancarios
            WHERE empresa=$1 AND (mes = ANY($2::text[]) OR (periodo_de <= $4 AND periodo_ate >= $3))
            ORDER BY ficheiro, n_linhas DESC""", empresa, per["meses"], de, ate)]
    movs = await movimentos_db.listar(desde=de, ate=ate, empresa=empresa, limit=5000)
    sem = [m for m in movs if m["categoria"] == "despesa" and m["match_estado"] in ("sem_fatura", "por_casar")]
    disp = [m for m in movs if m["categoria"] == "despesa" and m["match_estado"] in ("nao_precisa", "ignorado")]
    retrato = await c.retrato(conn, empresa, mes)

    anexos: list[dict] = []
    vistos: set[str] = set()

    def junta(caminho: Path, nome: str, tipo: str) -> None:
        if not caminho.is_file() or nome in vistos:
            return
        vistos.add(nome)
        anexos.append({"nome": nome, "caminho": str(caminho), "bytes": caminho.stat().st_size, "tipo": tipo})

    for f in fats:
        junta(c.FATURAS_ROOT / f["ficheiro"], Path(f["ficheiro"]).name, "fatura")
    for x in exts:
        nome = Path(x["ficheiro"]).name
        if nome not in ja_nomes:                      # um extrato ja enviado nao vai outra vez
            junta(c.FATURAS_ROOT / x["ficheiro"], nome, "extrato")
    em_falta = [f for f in fats if Path(f["ficheiro"]).name not in vistos]
    return {"empresa": empresa, "mes": per["chave"], "rotulo": per["rotulo"], "periodo": per, "faturas": fats, "extratos": exts, "movimentos": movs,
            "sem_fatura": sem, "dispensadas": disp, "anexos": anexos, "envios": ja,
            "complemento": bool(ja), "faltas": retrato["faltas"], "ficheiros_em_falta": em_falta}


def resumo_texto(d: dict) -> str:
    L = ["DOCUMENTACAO %s | %s" % (d["empresa"].upper(), d["rotulo"]),
         "Enviado pela app de gestao em %s." % date.today().isoformat(), ""]
    L.append("1. FATURAS DE DESPESA EM ANEXO (%d)" % len(d["faturas"]))
    tot: dict[str, float] = {}
    for f in d["faturas"]:
        tot[f["moeda"] or "EUR"] = tot.get(f["moeda"] or "EUR", 0) + float(f["valor"] or 0)
        L.append("   %s  %-30s %10s %s  %s" % (f["data_fatura"] or "          ", (f["fornecedor"] or "?")[:30],
                                               _eur(f["valor"] or 0), f["moeda"] or "EUR", f.get("referencia") or ""))
    if tot:
        L.append("   Totais: " + ", ".join("%s %s" % (_eur(v), k) for k, v in sorted(tot.items())))
    L.append("")
    L.append("2. EXTRATOS EM ANEXO (%d)" % len([a for a in d["anexos"] if a["tipo"] == "extrato"]))
    for x in d["extratos"]:
        L.append("   %s  (%s)" % (x["banco"], x["nome_original"] or Path(x["ficheiro"]).name))
    if d["movimentos"]:
        L.append("   movimentos_%s.csv: %d movimentos do periodo, com categoria e fatura associada" % (d["mes"], len(d["movimentos"])))
    L.append("")
    if d["sem_fatura"]:
        L.append("3. DESPESAS AINDA SEM FATURA (%d) - seguem em complemento" % len(d["sem_fatura"]))
        for m in d["sem_fatura"]:
            L.append("   %s  %10s %s  %s" % (m["data"], _eur(m["valor"]), m["moeda"],
                                             (m.get("contraparte") or m.get("descricao") or "")[:50]))
        L.append("")
    if d["dispensadas"]:
        L.append("4. MOVIMENTOS SEM FATURA POR NATUREZA (%d)" % len(d["dispensadas"]))
        for m in d["dispensadas"]:
            L.append("   %s  %10s %s  %-34s %s" % (m["data"], _eur(m["valor"]), m["moeda"],
                                                   (m.get("contraparte") or m.get("descricao") or "")[:34],
                                                   m.get("nota") or ""))
        L.append("")
    return "\n".join(L)


def assunto_por_omissao(d: dict) -> str:
    return "%s | Documentação %s%s" % (d["empresa"], _de(d["rotulo"]),
                                           " (complemento)" if d["complemento"] else "")


def corpo_por_omissao(d: dict) -> str:
    n = len(d["faturas"])
    nx = len([a for a in d["anexos"] if a["tipo"] == "extrato"])
    L = ["Boa tarde,", ""]
    if d["complemento"]:
        L.append("Segue em anexo um complemento à documentação %s da %s:" % (_de(d["rotulo"]), d["empresa"]))
    else:
        L.append("Segue em anexo a documentação %s da %s:" % (_de(d["rotulo"]), d["empresa"]))
    L.append("")
    if n:
        L.append("- %d fatura%s de despesa" % (n, "" if n == 1 else "s"))
    if nx:
        L.append("- %d extrato%s bancário%s" % (nx, "" if nx == 1 else "s", "" if nx == 1 else "s"))
    if d["movimentos"]:
        L.append("- lista dos movimentos do período em CSV, com a fatura associada a cada despesa")
    L.append("- resumo.txt com a lista completa")
    if d["sem_fatura"]:
        k = len(d["sem_fatura"])
        L += ["", "Fica%s por documentar %d movimento%s (lista no resumo); envio assim que tiver os documentos."
              % ("" if k == 1 else "m", k, "" if k == 1 else "s")]
    L += ["", "Qualquer coisa que falte, digam.", "", "Cumprimentos,", "David Sardinha"]
    return "\n".join(L)


def anexos_gerados(d: dict) -> list[tuple[str, bytes, str]]:
    out = [("resumo_%s_%s.txt" % (d["empresa"], d["mes"]), resumo_texto(d).encode("utf-8"), "text/plain")]
    if d["movimentos"]:
        from workers import fecho_pacote
        out.append(("movimentos_%s_%s.csv" % (d["empresa"], d["mes"]), fecho_pacote.csv_movimentos(d["movimentos"]), "text/csv"))
    return out


def montar_mensagem(de: str, para: list[str], assunto: str, corpo: str,
                    ficheiros: list[tuple[str, bytes, str]]) -> bytes:
    """Mensagem MIME completa. Funcao pura, testada sem Gmail."""
    from email.utils import formatdate, make_msgid
    msg = EmailMessage()
    msg["From"] = de
    msg["To"] = ", ".join(para)
    msg["Subject"] = assunto
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=de.rsplit("@", 1)[-1])
    msg.set_content(corpo)
    for nome, dados, tipo in ficheiros:
        principal, _, sub = (tipo or "application/octet-stream").partition("/")
        msg.add_attachment(dados, maintype=principal, subtype=sub or "octet-stream", filename=nome)
    return msg.as_bytes()


def _tipo(nome: str) -> str:
    n = nome.lower()
    return ("application/pdf" if n.endswith(".pdf") else "text/csv" if n.endswith(".csv")
            else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if n.endswith(".xlsx")
            else "application/octet-stream")


def enviar_gmail(conta: str, bruto: bytes) -> dict:
    """Envia pela API do Gmail com o token da conta (ambito gmail.compose). Devolve {id, threadId}."""
    from services import gmail
    svc = gmail._service(conta)
    return svc.users().messages().send(
        userId="me", body={"raw": base64.urlsafe_b64encode(bruto).decode("ascii")}).execute()


def enviar_smtp(conta: str, para: list[str], bruto: bytes) -> dict:
    """Envia pelo SMTP da caixa (Sapo) com as credenciais que a app ja usa no IMAP, e
    deixa copia na pasta de enviados, que o SMTP sozinho nao guarda."""
    import imaplib
    import smtplib
    import ssl
    import time
    from email import message_from_bytes
    from services import imap_client
    dominio = conta.rsplit("@", 1)[-1]
    host, porta = SMTP[dominio]
    cfg = imap_client._config()[conta]
    with smtplib.SMTP_SSL(host, porta, timeout=60, context=ssl.create_default_context()) as s:
        s.login(cfg["username"], cfg["password"])
        recusados = s.sendmail(conta, para, bruto)
    if recusados:
        raise RuntimeError("destinatarios recusados: %s" % ", ".join(recusados))
    try:
        conn = imap_client._connect(conta)
        conn.append(PASTA_ENVIADOS.get(dominio, "Sent"), "(\\Seen)", imaplib.Time2Internaldate(time.time()), bruto)
        conn.logout()
    except Exception as exc:                       # o email ja saiu; a copia e um extra
        log.warning("contab.copia_enviados_falhou", conta=conta, err=str(exc))
    return {"id": message_from_bytes(bruto)["Message-ID"]}


def enviar(conta: str, para: list[str], bruto: bytes) -> dict:
    if conta in contas_gmail():
        return enviar_gmail(conta, bruto)
    if conta in contas_smtp():
        return enviar_smtp(conta, para, bruto)
    raise ValueError("conta de envio desconhecida: %s" % conta)


# ------------------------------------------------------------------ rotas

@router.get("/api/contab/envio")
async def api_envio(empresa: str, mes: str):
    """Pre-visualizacao: o que sairia, para quem e de que conta. Nao envia."""
    import contabilidade_api as c
    if empresa not in c.EMPRESAS_PACOTE or not c.RE_MES.match(mes):
        return c._erro("empresa ou mes invalido")
    if empresa in c.SEM_FECHO:
        return c._erro("%s e so registo interno: nao tem contabilidade para onde enviar" % empresa)
    pool = await c._pool()
    async with pool.acquire() as conn:
        d = await recolher(conn, empresa, mes)
        guardado = await conn.fetchrow("SELECT para, de FROM contab_destinos WHERE empresa=$1", empresa)
    dest = dict(guardado) if guardado else destino_por_omissao(empresa)
    gerados = anexos_gerados(d)
    anexos = [{"nome": a["nome"], "bytes": a["bytes"], "tipo": a["tipo"]} for a in d["anexos"]] + \
             [{"nome": n, "bytes": len(b), "tipo": "gerado"} for n, b, _ in gerados]
    total = sum(a["bytes"] for a in anexos)
    return JSONResponse(c._j({
        "empresa": empresa, "mes": mes, "periodo": d["mes"], "rotulo": d["rotulo"], "para": dest["para"], "de": dest["de"] or REMETENTE.get(empresa, ""), "contas": contas_envio(),
        "assunto": assunto_por_omissao(d), "corpo": corpo_por_omissao(d), "anexos": anexos,
        "total_bytes": total, "cabe": total <= MAX_ANEXOS, "faturas": len(d["faturas"]),
        "complemento": d["complemento"], "faltas": d["faltas"],
        "envios": [{"para": e["para"], "enviado_em": e["enviado_em"], "faturas": e["faturas"]} for e in d["envios"]],
        "nada_novo": not d["anexos"]}))


@router.post("/api/contab/enviar")
async def api_enviar(request: Request, empresa: str, mes: str):
    """Envia mesmo. So corre com o clique do David no ecra; nada agendado chama isto."""
    import contabilidade_api as c
    if empresa not in c.EMPRESAS_PACOTE or not c.RE_MES.match(mes):
        return c._erro("empresa ou mes invalido")
    if empresa in c.SEM_FECHO:
        return c._erro("%s e so registo interno: nao tem contabilidade para onde enviar" % empresa)
    try:
        p = await request.json()
    except Exception:
        return c._erro("pedido invalido")
    para = enderecos(p.get("para") or "")
    de = (p.get("de") or "").strip()
    assunto = re.sub(r"[\r\n]+", " ", (p.get("assunto") or "")).strip()[:200]
    corpo = (p.get("corpo") or "").strip()
    if not para:
        return c._erro("destinatario em falta ou invalido")
    if de not in contas_envio():
        return c._erro("a conta de envio nao esta ligada a app")
    if not assunto or not corpo:
        return c._erro("assunto e texto sao obrigatorios")

    pool = await c._pool()
    async with pool.acquire() as conn:
        d = await recolher(conn, empresa, mes)
    if not d["anexos"]:
        return c._erro("nao ha nada novo para enviar neste mes")
    if d["ficheiros_em_falta"]:
        return c._erro("%d fatura(s) sem ficheiro em disco; nao envio um pacote incompleto" % len(d["ficheiros_em_falta"]))
    ficheiros = [(a["nome"], Path(a["caminho"]).read_bytes(), _tipo(a["nome"])) for a in d["anexos"]] + anexos_gerados(d)
    if sum(len(b) for _, b, _ in ficheiros) > MAX_ANEXOS:
        return c._erro("os anexos passam os 22 MB; envia em duas partes ou diz-me para passar a enviar por ligacao", 413)

    bruto = montar_mensagem(de, para, assunto, corpo, ficheiros)
    try:
        r = await asyncio.to_thread(enviar, de, para, bruto)
    except Exception as exc:
        log.warning("contab.envio_falhou", empresa=empresa, mes=mes, err=str(exc))
        return c._erro("o servidor de email recusou o envio: %s. Nada foi marcado como entregue." % str(exc)[:200], 502)

    ids = [f["id"] for f in d["faturas"]]
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                """UPDATE faturas SET estado='entregue', entregue_em=now(), actualizado_em=now()
                    WHERE id = ANY($1::uuid[]) AND estado='validada'""", ids)
            await conn.execute(
                """INSERT INTO contab_envios (empresa, mes, para, de, assunto, anexos, faturas, message_id)
                   VALUES ($1,$2,$3,$4,$5,$6::jsonb,$7,$8)""",
                empresa, d["mes"], ", ".join(para), de, assunto, json.dumps([n for n, _, _ in ficheiros]),
                len(ids), (r or {}).get("id"))
            await conn.execute(
                """INSERT INTO contab_destinos (empresa, para, de) VALUES ($1,$2,$3)
                   ON CONFLICT (empresa) DO UPDATE SET para=EXCLUDED.para, de=EXCLUDED.de, actualizado_em=now()""",
                empresa, ", ".join(para), de)
    log.info("contab.enviado", empresa=empresa, mes=mes, para=para, anexos=len(ficheiros))
    await c._fechar_alertas_feitos(ja=True)
    return JSONResponse({"ok": True, "para": para, "de": de, "anexos": len(ficheiros), "faturas": len(ids),
                         "message_id": (r or {}).get("id")})
