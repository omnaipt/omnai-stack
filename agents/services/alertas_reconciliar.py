"""Fecha sozinho os alertas de coisas que ja estao feitas (09-12-2026).

Os cartoes do ecra Hoje eram criados por workers e so fechavam a mao. Resultado:
o David entregava o pacote, validava a fatura ou respondia ao email, e o alerta
continuava la. Este modulo olha para o estado real e fecha o que deixou de ser
verdade. Nao cria alertas nem altera faturas, movimentos ou emails.

Regras, por tipo de cartao:

  fecho_contabilistico, deadline_contabilidade, extracto_bancario_pend,
  fecho_pacote, fecho_sem_fatura
      - entidade gerida fora da app (Previnsa, JMSoares)          -> dispensado
      - entidade so de registo, sem fecho (Pessoal)               -> dispensado
      - entidade trimestral e o mes nao fecha trimestre           -> dispensado
      - periodo ja entregue a contabilidade                       -> feito
      - "deadline ... OK" (informativo, nada a fazer)             -> feito
      - sem despesas por documentar / extrato ja carregado        -> feito
      - lembrete mensal mais antigo do que outro igual em aberto  -> dispensado
  fatura_destinatario
      - a fatura deixou de ter problema, foi ignorada ou entregue -> feito
  recibo_falta (Sopato)
      - o recibo ja esta no arquivo                               -> feito
      - varios meses do mesmo inquilino                           -> um so cartao
  email_actionable (so quando pedido: usa a API do Gmail ou o IMAP)
      - Gmail: o David ja respondeu nessa conversa                -> feito
      - IMAP (Sapo): ha nos Enviados uma mensagem para o remetente,
        com o mesmo assunto e posterior ao email do cartao        -> feito

Tudo o que fecha fica com o motivo em metadata._fechado_auto, e pode ser reaberto.
`aplicar=False` so lista o que fecharia.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import date
from typing import Any

import structlog

log = structlog.get_logger()

TIPOS_MENSAIS = {"fecho_contabilistico", "deadline_contabilidade", "extracto_bancario_pend"}
TIPOS_PACOTE = TIPOS_MENSAIS | {"fecho_pacote", "fecho_sem_fatura"}
RE_YM = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto",
         "setembro", "outubro", "novembro", "dezembro"]
_ultima = 0.0


def meta(item: dict) -> dict:
    m = item.get("metadata")
    if isinstance(m, str):
        try:
            m = json.loads(m)
        except Exception:
            m = {}
    return m if isinstance(m, dict) else {}


def mes_do_cartao(item: dict) -> str | None:
    """AAAA-MM a que o cartao se refere, pelos varios formatos que os workers usam."""
    m = meta(item)
    for k in ("year_month", "mes"):
        v = m.get(k)
        if isinstance(v, str) and RE_YM.match(v):
            return v
    try:
        ano, mes = int(m.get("ano")), int(m.get("mes"))
        if 2000 < ano < 2100 and 1 <= mes <= 12:
            return "%04d-%02d" % (ano, mes)
    except (TypeError, ValueError):
        pass
    achado = re.search(r"\b(20\d{2})-(0[1-9]|1[0-2])\b", item.get("titulo") or "")
    return achado.group(0) if achado else None


def decidir_pacote(item: dict, ym: str | None, per: dict | None, retrato: dict | None,
                   em_pacote: tuple, sem_fecho: tuple, enviado: str | None = None) -> tuple[str, str] | None:
    """(estado, motivo) para um cartao de fecho, ou None se deve continuar aberto. Funcao pura."""
    tipo, emp = item["tipo"], item["empresa"]
    if emp not in em_pacote:
        return "dismissed", "entidade gerida fora da app"
    if emp in sem_fecho:
        return "dismissed", "registo interno, sem fecho nem contabilidade"
    if not ym or not per or not retrato:
        return None
    if per["tipo"] == "trimestral" and tipo in TIPOS_MENSAIS and ym != per["meses"][-1]:
        return "dismissed", "entrega trimestral: este mês não tem fecho"
    if retrato["estado"] == "entregue":
        return "done", "%s entregue à contabilidade" % per["rotulo"]
    # Enviado pela app mas ainda com pontas soltas (um extrato, uma despesa): os lembretes
    # de "abrir/fechar o ciclo" ja nao fazem sentido; os das pontas soltas continuam.
    if enviado and tipo in ("fecho_contabilistico", "deadline_contabilidade", "fecho_pacote"):
        return "done", "%s enviado à contabilidade a %s" % (per["rotulo"], enviado)
    if tipo == "deadline_contabilidade" and meta(item).get("ok") is True:
        return "done", "aviso informativo: estava tudo dentro do mínimo"
    if tipo == "fecho_sem_fatura" and not retrato["movimentos"]["sem_fatura"]:
        return "done", "já não há despesas por documentar neste período"
    if tipo == "extracto_bancario_pend" and not any(ym in (b.get("meses_em_falta") or []) for b in retrato["bancos"]):
        return "done", "extrato já carregado"
    return None


async def _fechar(conn, item: dict, estado: str, motivo: str, aplicar: bool, feitos: list) -> None:
    feitos.append({"id": str(item["id"]), "tipo": item["tipo"], "empresa": item["empresa"],
                   "titulo": (item.get("titulo") or "")[:110], "estado": estado, "motivo": motivo})
    if not aplicar:
        return
    await conn.execute(
        """UPDATE briefing_items
              SET status = $2, resolvido_em = now(), actualizado_em = now(),
                  metadata = COALESCE(metadata::jsonb, '{}'::jsonb) || jsonb_build_object('_fechado_auto', $3::text)
            WHERE id = $1 AND status IN ('open', 'snoozed')""", item["id"], estado, motivo)
    if item["tipo"] == "email_actionable":
        try:
            from services import briefing_db
            await briefing_db.sincronizar_email_inbox(str(item["id"]), estado)
        except Exception as exc:
            log.warning("alertas.sync_email_falhou", err=str(exc))


def _respondido(conta: str, thread_id: str, msg_id: str | None) -> str | None:
    """Data (AAAA-MM-DD) da resposta do David na conversa, depois da mensagem do cartao."""
    from services import gmail
    svc = gmail._service(conta)
    th = svc.users().threads().get(userId="me", id=thread_id, format="minimal").execute()
    msgs = th.get("messages") or []
    inicio = next((i for i, m in enumerate(msgs) if m.get("id") == msg_id), 0)
    for m in msgs[inicio + 1:]:
        if "SENT" in (m.get("labelIds") or []):
            return time.strftime("%Y-%m-%d", time.gmtime(int(m.get("internalDate", "0")) / 1000))
    return None


PASTAS_ENVIADOS = ("Enviados", "Sent")


def _quando(valor: Any):
    """Data de um cabecalho Date ou de um ISO; None se nao se perceber."""
    from datetime import datetime, timezone
    from email.utils import parsedate_to_datetime
    if not valor:
        return None
    if hasattr(valor, "tzinfo"):
        d = valor
    else:
        try:
            d = datetime.fromisoformat(str(valor).replace("Z", "+00:00"))
        except Exception:
            try:
                d = parsedate_to_datetime(str(valor))
            except Exception:
                return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def enviados_que_respondem(enviados: list[dict], remetente: str, assunto: str, desde) -> str | None:
    """De uma lista de mensagens enviadas ({to, subject, date}), a data da primeira que responde
    ao email do cartao: mesmo destinatario, mesmo assunto (sem Re:/Fwd:), posterior a ele."""
    from email.utils import parseaddr
    from services.briefing_emit import assunto_base
    alvo = parseaddr(remetente or "")[1].lower()
    base = assunto_base(assunto)
    quando = _quando(desde)
    if not alvo or not base or not quando:
        return None
    for e in enviados:
        d = _quando(e.get("date"))
        if not d or d <= quando:
            continue
        if alvo in (e.get("to") or "").lower() and assunto_base(e.get("subject") or "") == base:
            return d.strftime("%Y-%m-%d")
    return None


def _enviados_imap(conta: str, desde) -> list[dict]:
    """Cabecalhos (to, subject, date) do que saiu da conta desde `desde`. So leitura."""
    import email as _email
    from services import imap_client
    conn = imap_client._connect(conta)
    out: list[dict] = []
    try:
        for pasta in PASTAS_ENVIADOS:
            try:
                typ, _ = conn.select(imap_client._quote_mailbox(pasta), readonly=True)
                if typ != "OK":
                    continue
                typ, data = conn.search(None, 'SINCE "%s"' % desde.strftime("%d-%b-%Y"))
                if typ != "OK" or not data or not data[0]:
                    continue
                for mid in data[0].split()[-400:]:
                    typ, d = conn.fetch(mid, "(BODY.PEEK[HEADER.FIELDS (TO CC SUBJECT DATE)])")
                    if typ != "OK" or not d or not isinstance(d[0], tuple):
                        continue
                    h = _email.message_from_bytes(d[0][1])
                    out.append({"to": "%s %s" % (h.get("To", ""), h.get("Cc", "")),
                                "subject": imap_client._decode_header(h.get("Subject", "")),
                                "date": h.get("Date", "")})
            except Exception as exc:
                log.warning("alertas.imap_pasta_falhou", pasta=pasta, err=str(exc)[:120])
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    return out


async def reconciliar(aplicar: bool = True, com_email: bool = False) -> dict:
    import contabilidade_api as c
    from services import faturas_db

    feitos: list[dict] = []
    pool = await faturas_db._get_pool()
    async with pool.acquire() as conn:
        await c._garantir(conn)
        itens = [dict(r) for r in await conn.fetch(
            """SELECT id, tipo, empresa, urgencia, status, titulo, metadata, criado_em
                 FROM briefing_items WHERE status IN ('open', 'snoozed') ORDER BY criado_em""")]
        fechados: set = set()

        # ---- cartoes de fecho
        enviados: dict[tuple[str, str], str] = {}
        try:
            for r in await conn.fetch("SELECT empresa, mes, max(enviado_em) AS q FROM contab_envios GROUP BY 1, 2"):
                enviados[(r["empresa"], r["mes"])] = r["q"].strftime("%d/%m")
        except Exception:
            pass                                    # a tabela so existe depois do primeiro envio
        retratos: dict[tuple[str, str], dict] = {}
        for it in [x for x in itens if x["tipo"] in TIPOS_PACOTE]:
            ym = mes_do_cartao(it)
            per = ret = None
            if ym and it["empresa"] in c.EMPRESAS_PACOTE and it["empresa"] not in c.SEM_FECHO:
                per = c.periodo(it["empresa"], ym)
                chave = (it["empresa"], per["chave"])
                if chave not in retratos:
                    retratos[chave] = await c.retrato(conn, it["empresa"], ym)
                ret = retratos[chave]
            enviado = enviados.get((it["empresa"], per["chave"])) if per else None
            if per and ret and not enviado and ret["faturas"]["entregues"] and not ret["faturas"]["validadas"]:
                # Entregue por fora e marcado na app ("ja enviei"): vale o mesmo que o envio pela app.
                q = await conn.fetchval(
                    "SELECT max(entregue_em) FROM faturas WHERE empresa=$1 AND mes BETWEEN $2 AND $3 AND estado='entregue'",
                    it["empresa"], per["de"], per["ate"])
                enviado = q.strftime("%d/%m") if q else None
            d = decidir_pacote(it, ym, per, ret, c.EMPRESAS_PACOTE, c.SEM_FECHO, enviado)
            if d:
                await _fechar(conn, it, d[0], d[1], aplicar, feitos)
                fechados.add(it["id"])

        # ---- lembretes mensais repetidos: fica o mais recente de cada entidade
        grupos: dict[tuple, list] = {}
        for it in itens:
            if it["tipo"] in TIPOS_MENSAIS and it["id"] not in fechados and mes_do_cartao(it):
                grupos.setdefault((it["tipo"], it["empresa"], meta(it).get("banco") or ""), []).append(it)
        for g in grupos.values():
            g.sort(key=mes_do_cartao)
            for velho in g[:-1]:
                await _fechar(conn, velho, "dismissed",
                              "substituído pelo alerta de %s" % mes_do_cartao(g[-1]), aplicar, feitos)
                fechados.add(velho["id"])

        # ---- fatura com destinatario errado
        for it in [x for x in itens if x["tipo"] == "fatura_destinatario"]:
            fid = meta(it).get("fatura_id")
            if not fid:
                continue
            try:
                f = await conn.fetchrow("SELECT estado, aviso FROM faturas WHERE id = $1::uuid", fid)
            except Exception:
                continue
            if f is None or f["estado"] in ("ignorada", "entregue") or not f["aviso"]:
                motivo = ("a fatura já não existe" if f is None else
                          "fatura posta de parte" if f["estado"] == "ignorada" else
                          "fatura entregue" if f["estado"] == "entregue" else "fatura aceite ou corrigida")
                await _fechar(conn, it, "done", motivo, aplicar, feitos)
                fechados.add(it["id"])

        # ---- recibos da Sopato: fechar os que ja existem, juntar os restantes por inquilino
        recibos = [x for x in itens if x["tipo"] == "recibo_falta" and x["id"] not in fechados]
        if recibos:
            try:
                from workers import verificacao_recibos_sopato as w
            except Exception:
                w = None
            por_inq: dict[str, list] = {}
            for it in recibos:
                m = meta(it)
                nome = (it.get("titulo") or "").replace("Emitir recibos", "").replace("Emitir recibo", "").split("|")[0].split(":")[0].strip()
                ym = mes_do_cartao(it)
                if w and ym and nome and not m.get("meses"):
                    try:
                        pdfs = await asyncio.to_thread(w._pdfs_do_mes, int(ym[:4]), int(ym[5:]))
                        if any(w.slugify(nome) and w.slugify(nome) in w.slugify(p.name) for p in pdfs):
                            await _fechar(conn, it, "done", "recibo encontrado no arquivo", aplicar, feitos)
                            fechados.add(it["id"])
                            continue
                    except Exception as exc:
                        log.warning("alertas.recibo_verificacao_falhou", err=str(exc))
                por_inq.setdefault(str(m.get("inquilino_id") or nome), []).append((ym or "", nome, it))
            for grupo in por_inq.values():
                if len(grupo) < 2:
                    continue
                grupo.sort(key=lambda x: x[0])
                meses = sorted({ym for ym, _, it in grupo if ym} | {x for _, _, it in grupo for x in (meta(it).get("meses") or [])})
                _, nome, novo = grupo[-1]
                for _, _, velho in grupo[:-1]:
                    await _fechar(conn, velho, "dismissed", "junto no cartão único deste inquilino", aplicar, feitos)
                    fechados.add(velho["id"])
                if aplicar and meses:
                    titulo = "Emitir recibos %s: %s (%d meses) | %s" % (
                        nome, ", ".join(MESES[int(x[5:]) - 1] for x in meses), len(meses),
                        (novo.get("titulo") or "").split("|")[-1].strip())
                    await conn.execute(
                        """UPDATE briefing_items SET titulo = $2, actualizado_em = now(),
                                  metadata = COALESCE(metadata::jsonb, '{}'::jsonb) || jsonb_build_object('meses', $3::jsonb)
                            WHERE id = $1""", novo["id"], titulo[:300], json.dumps(meses))

        # ---- emails a que o David ja respondeu (so Gmail; pedido expresso, faz chamadas a API)
        if com_email:
            try:
                from services import gmail
                contas = set(gmail.GMAIL_ACCOUNTS)
            except Exception:
                contas = set()
            for it in [x for x in itens if x["tipo"] == "email_actionable"][:60]:
                m = meta(it)
                if m.get("account") not in contas or not m.get("thread_id"):
                    continue
                try:
                    quando = await asyncio.to_thread(_respondido, m["account"], m["thread_id"], m.get("gmail_message_id"))
                except Exception as exc:
                    log.warning("alertas.thread_falhou", err=str(exc)[:120])
                    continue
                if quando:
                    await _fechar(conn, it, "done", "respondeste nesta conversa a %s" % quando, aplicar, feitos)

            # ---- contas IMAP (Sapo): nao ha conversas; procura-se a resposta nos Enviados
            try:
                from services import imap_client
                contas_imap = set(imap_client.available_accounts()) - contas
            except Exception:
                contas_imap = set()
            por_conta: dict[str, list[dict]] = {}
            for it in [x for x in itens if x["tipo"] == "email_actionable"]:
                m = meta(it)
                if m.get("account") in contas_imap:
                    por_conta.setdefault(m["account"], []).append(it)
            for conta, cartoes in por_conta.items():
                datas = [d for d in (_quando(meta(x).get("email_date")) or _quando(x["criado_em"]) for x in cartoes) if d]
                if not datas:
                    continue
                try:
                    enviados_c = await asyncio.to_thread(_enviados_imap, conta, min(datas))
                except Exception as exc:
                    log.warning("alertas.imap_falhou", conta=conta, err=str(exc)[:120])
                    continue
                for it in cartoes:
                    m = meta(it)
                    quando = enviados_que_respondem(enviados_c, m.get("from") or "", m.get("subject") or "",
                                                    m.get("email_date") or it["criado_em"])
                    if quando:
                        await _fechar(conn, it, "done", "respondeste a este email a %s (Enviados)" % quando,
                                      aplicar, feitos)

    if feitos and aplicar:
        log.info("alertas.reconciliados", n=len(feitos), tipos=sorted({f["tipo"] for f in feitos}))
    return {"aplicado": aplicar, "fechados": feitos, "abertos_vistos": len(itens)}


async def reconciliar_com_calma(intervalo: float = 60.0) -> None:
    """Para chamar em cada abertura do ecra: corre no maximo uma vez por minuto e nunca parte o pedido."""
    global _ultima
    if time.time() - _ultima < intervalo:
        return
    _ultima = time.time()
    try:
        await reconciliar(aplicar=True, com_email=False)
    except Exception as exc:
        log.warning("alertas.reconciliar_falhou", err=str(exc)[:200])


def depois_de(worker, com_email: bool = False, antes: bool = False):
    """Embrulha um worker que cria alertas: logo a seguir, fecha os que ja nao sao verdade.
    Com antes=True corre tambem antes (para o briefing da manha nao listar o que ja esta feito)."""
    async def _limpa():
        try:
            await reconciliar(aplicar=True, com_email=com_email)
        except Exception as exc:
            log.warning("alertas.depois_de_falhou", err=str(exc)[:200])

    async def _corre(*a: Any, **k: Any):
        if antes:
            await _limpa()
        r = await worker(*a, **k)
        if not antes:
            await _limpa()
        return r
    _corre.__name__ = getattr(worker, "__name__", "worker")
    return _corre
