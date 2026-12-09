"""Pacotes contabilisticos por empresa (09-12-2026).

O que faltava ao David: abrir a app e ver, por empresa e por mes, o que ja esta
no pacote para a contabilidade, o que falta, e poder juntar uma fatura (PDF ou
fotografia) ou um extrato bancario sem passar pelo Drive nem pelo email.

Rotas (todas atras do portao da PWA, como o resto de /api):
  GET  /contabilidade                         o ecra
  GET  /api/contab/painel?mes=                 uma linha por empresa
  GET  /api/contab/detalhe?empresa=&mes=       faturas, movimentos sem fatura, extratos
  POST /api/contab/fatura?empresa=&nome=...    corpo = o ficheiro (PDF ou imagem); empresa=auto decide a entidade
  POST /api/contab/fatura/{id}/dados           corrigir o que foi lido
  POST /api/contab/extrato?empresa=&banco=&mes=&nome=   corpo = o ficheiro
  POST /api/contab/movimento/{id}/accao        nao_precisa | sem_fatura | casar
  POST /api/contab/entregar?empresa=&mes=      marca as validadas como entregues (enviado por fora)
  GET  /api/contab/envio, POST /api/contab/enviar   ver contabilidade_envio.py

Os ficheiros vao no corpo do pedido e nao em multipart: a imagem do container
nao tem python-multipart e o codigo e montado por volume, sem rebuild.

Tudo o que e leitura de documento reutiliza o que ja existia (services.invoices,
workers.drive_sync, services.doc_fiscal); aqui so se junta.
"""
from __future__ import annotations

import asyncio
import calendar
import json
import os
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse

from services import extratos, faturas_db, movimentos_db

log = structlog.get_logger()
router = APIRouter()

_AQUI = Path(__file__).parent
FATURAS_ROOT = Path(os.getenv("FATURAS_DIR", "/faturas"))
# 09-12-2026 (David): a Previnsa e a JMSoares gerem-se fora da app. Entram a ENI
# (atividade em nome individual) e as contas pessoais.
EMPRESAS_PACOTE = ("OMNAI", "Sopato", "ENI", "Pessoal")
# 09-12-2026 (David): o Pessoal nao tem contabilidade nem fecho mensal; e registo
# interno. Nao conta para o prazo, nao tem "faltas" de extrato nem envio.
SEM_FECHO = ("Pessoal",)
# 09-12-2026 (David): a Sopato e a ENI entregam a contabilidade por trimestre; a OMNAI
# continua mensal. O prazo e o dia 10 do mes a seguir ao fim do periodo.
PERIODICIDADE = {"OMNAI": "mensal", "Sopato": "trimestral", "ENI": "trimestral"}
MESES_PT = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto",
            "setembro", "outubro", "novembro", "dezembro"]
DIA_PRAZO = 10
MAX_FATURA = 20 * 1024 * 1024
RE_MES = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
EXT_IMAGEM = (".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp")


# ------------------------------------------------------------------ uteis

def _j(v: Any) -> Any:
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    if isinstance(v, UUID):
        return str(v)
    if isinstance(v, dict):
        return {k: _j(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_j(x) for x in v]
    return v


def _erro(msg: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "erro": msg}, status_code=status)


def mes_anterior(hoje: date | None = None) -> str:
    h = hoje or date.today()
    p = date(h.year, h.month, 1) - timedelta(days=1)
    return f"{p.year:04d}-{p.month:02d}"


def limites(mes: str) -> tuple[date, date]:
    a, m = int(mes[:4]), int(mes[5:7])
    return date(a, m, 1), date(a, m, calendar.monthrange(a, m)[1])


def prazo(mes: str) -> date:
    a, m = int(mes[:4]), int(mes[5:7])
    a, m = (a + 1, 1) if m == 12 else (a, m + 1)
    return date(a, m, DIA_PRAZO)


def _hoje() -> date:
    return date.today()


def periodo(empresa: str, mes: str, hoje: date | None = None) -> dict:
    """O periodo de entrega a que o mes pertence, para esta entidade: o proprio mes ou o
    trimestre. Tudo o que e contagem, falta, prazo e envio passa por aqui."""
    hoje = hoje or _hoje()
    a, m = int(mes[:4]), int(mes[5:7])
    tipo = PERIODICIDADE.get(empresa, "mensal")
    if tipo == "trimestral":
        t = (m - 1) // 3 + 1
        meses = ["%04d-%02d" % (a, 3 * (t - 1) + k) for k in (1, 2, 3)]
        chave, rotulo = "%04d-T%d" % (a, t), "%d.º trimestre de %d" % (t, a)
    else:
        meses, chave, rotulo = [mes], mes, "%s de %d" % (MESES_PT[m - 1], a)
    de, ate = limites(meses[0])[0], limites(meses[-1])[1]
    pz = prazo(meses[-1])
    return {"tipo": tipo, "chave": chave, "rotulo": rotulo, "meses": meses, "de": de, "ate": ate,
            "prazo": pz, "dias_para_prazo": (pz - hoje).days, "a_decorrer": ate >= hoje,
            "meses_fechados": [x for x in meses if limites(x)[1] < hoje]}


def bancos_config() -> dict[str, list[dict]]:
    try:
        d = json.loads((_AQUI / "config" / "bancos.json").read_text(encoding="utf-8"))
    except Exception:
        return {}
    return {k: v for k, v in d.items() if isinstance(v, list)}


def _e_revolut(banco: str) -> bool:
    return "revolut" in (banco or "").lower()


async def _pool():
    return await faturas_db._get_pool()


_tabelas_ok = False


async def _garantir(conn) -> None:
    global _tabelas_ok
    if _tabelas_ok:
        return
    await movimentos_db.garantir_tabela()
    await extratos.garantir_tabela(conn)
    _tabelas_ok = True


async def _corpo(request: Request, maximo: int) -> bytes | None:
    try:
        if int(request.headers.get("content-length") or 0) > maximo:
            return None
    except ValueError:
        pass
    dados = await request.body()
    return dados if 0 < len(dados) <= maximo else None


# ----------------------------------------------------------------- painel

def avaliar(e: dict) -> dict:
    """Do retrato de uma empresa num mes tira o estado e a lista do que falta.

    Funcao pura: e aqui que se decide o que e 'pronto', por isso e aqui que se testa.
    """
    f, mv = e["faturas"], e["movimentos"]
    faltas: list[dict] = []
    if e.get("registo"):
        # So o que pede accao dentro da propria app: dados por confirmar.
        n = f["por_validar"] + f["com_aviso"]
        if n:
            faltas.append({"tipo": "aviso", "n": n, "texto": "%d fatura%s por confirmar" % (n, "s" if n != 1 else "")})
        return {"estado": "registo", "faltas": faltas, "cego": not mv["total"]}
    if f["por_validar"]:
        faltas.append({"tipo": "validar", "n": f["por_validar"],
                       "texto": "%d fatura%s por validar" % (f["por_validar"], "s" if f["por_validar"] != 1 else "")})
    if f["com_aviso"]:
        faltas.append({"tipo": "aviso", "n": f["com_aviso"],
                       "texto": "%d fatura%s com problema" % (f["com_aviso"], "s" if f["com_aviso"] != 1 else "")})
    if mv["sem_fatura"]:
        faltas.append({"tipo": "sem_fatura", "n": mv["sem_fatura"], "eur": mv["sem_fatura_eur"],
                       "texto": "%d despesa%s sem fatura" % (mv["sem_fatura"], "s" if mv["sem_fatura"] != 1 else "")})
    for b in e["bancos"]:
        if not b["ficheiro"]:
            quais = b.get("meses_em_falta") or []
            de_quando = (" de " + ", ".join(MESES_PT[int(x[5:7]) - 1] for x in quais)) if len(e.get("periodo", {}).get("meses", [])) > 1 and quais else ""
            faltas.append({"tipo": "extrato", "banco": b["banco"], "meses": quais,
                           "texto": ("PDF do extrato %s%s" if b["por_api"] else "extrato %s%s") % (b["banco"], de_quando)})
    tem_algo = bool(f["validadas"] or f["entregues"] or f["por_validar"] or mv["total"]
                    or any(b.get("tem_ficheiro", b["ficheiro"]) for b in e["bancos"]))
    # Sem nenhum movimento bancario nao se sabe o que falta: nao e "pronto".
    cego = not mv["total"]
    if not tem_algo:
        estado = "sem_dados"
    elif f["entregues"] and not f["validadas"] and not faltas:
        estado = "entregue"
    elif e.get("enviado") and f["entregues"] and not (f["validadas"] or f["por_validar"] or f["com_aviso"]):
        # 09-12-2026 (David): periodo enviado a contabilidade (pela app ou por fora) e sem
        # faturas a espera fica entregue; as pontas soltas continuam na lista, sem alarme.
        estado = "entregue"
    elif faltas:
        estado = "em_falta"
    else:
        estado = "pronto"
    # Periodo ainda a decorrer: o que falta e trabalho em curso, nao atraso.
    if e.get("periodo", {}).get("a_decorrer") and estado in ("em_falta", "sem_dados", "pronto"):
        estado = "em_curso"
    return {"estado": estado, "faltas": faltas, "cego": cego}


async def retrato(conn, empresa: str, mes: str) -> dict:
    per = periodo(empresa, mes)
    de, ate = per["de"], per["ate"]
    f = await conn.fetchrow(
        """SELECT count(*) FILTER (WHERE estado='por_validar'
                                     AND (aviso IS NULL OR aviso LIKE 'parece recibo%')) AS por_validar,
                  count(*) FILTER (WHERE estado='validada' AND aviso IS NULL) AS validadas,
                  count(*) FILTER (WHERE estado='entregue') AS entregues,
                  count(*) FILTER (WHERE estado IN ('validada','por_validar') AND aviso IS NOT NULL
                                     AND aviso NOT LIKE 'parece recibo%') AS com_aviso,
                  count(*) FILTER (WHERE estado='ignorada') AS ignoradas,
                  COALESCE(sum(valor) FILTER (WHERE moeda='EUR' AND estado IN ('validada','entregue')), 0) AS eur,
                  COALESCE(sum(valor) FILTER (WHERE moeda='USD' AND estado IN ('validada','entregue')), 0) AS usd
             FROM faturas WHERE empresa = $1 AND mes BETWEEN $2 AND $3""", empresa, de, ate)
    m = await conn.fetchrow(
        """SELECT count(*) AS total,
                  count(*) FILTER (WHERE categoria='despesa') AS despesas,
                  count(*) FILTER (WHERE categoria='despesa' AND match_estado='casado') AS casadas,
                  count(*) FILTER (WHERE categoria='despesa' AND match_estado IN ('sem_fatura','por_casar')) AS sem_fatura,
                  COALESCE(sum(-valor) FILTER (WHERE categoria='despesa' AND moeda='EUR'
                                    AND match_estado IN ('sem_fatura','por_casar')), 0) AS sem_fatura_eur,
                  count(*) FILTER (WHERE categoria='despesa' AND match_estado IN ('nao_precisa','ignorado')) AS dispensadas
             FROM movimentos_bancarios WHERE empresa = $1 AND data BETWEEN $2 AND $3""", empresa, de, ate)
    fontes = await conn.fetch(
        """SELECT fonte, conta_nome, count(*) AS n, min(data) AS de, max(data) AS ate
             FROM movimentos_bancarios WHERE empresa = $1 AND data BETWEEN $2 AND $3
            GROUP BY 1, 2""", empresa, de, ate)
    # Extratos do periodo: os declarados para um dos seus meses e os que, pelas datas
    # dos movimentos lidos, o atravessam (um extrato trimestral carregado de uma vez).
    ext = await conn.fetch(
        """SELECT id, banco, mes, nome_original, formato, lido_por, n_linhas, n_novas, saldos_batem,
                  periodo_de, periodo_ate, nota, criado_em
             FROM extratos_bancarios
            WHERE empresa = $1 AND (mes = ANY($2::text[]) OR (periodo_de <= $4 AND periodo_ate >= $3))
            ORDER BY criado_em""", empresa, per["meses"], de, ate)
    ext = [dict(x) for x in ext]
    tem_revolut = any(x["fonte"] == "revolut" for x in fontes)

    def cobre(x: dict, mm: str) -> bool:
        if x["mes"] == mm:
            return True
        a, b = limites(mm)
        return bool(x["periodo_de"] and x["periodo_ate"] and x["periodo_de"] <= b and x["periodo_ate"] >= a)

    bancos = []
    esperados = [b.get("banco") for b in bancos_config().get(empresa, []) if b.get("banco")]
    for nome in esperados + sorted({x["banco"] for x in ext} - set(esperados)):
        meus = [x for x in ext if x["banco"] == nome]
        por_api = _e_revolut(nome) and tem_revolut
        n_mov = sum(x["n"] for x in fontes
                    if (x["fonte"] == "revolut" and _e_revolut(nome))
                    or (x["fonte"] == "extrato" and x["conta_nome"] == nome))
        # So se exige o extrato de meses que ja acabaram.
        em_falta = [mm for mm in per["meses_fechados"] if not any(cobre(x, mm) for x in meus)]
        bancos.append({"banco": nome, "por_api": por_api, "ficheiro": not em_falta,
                       "tem_ficheiro": bool(meus), "meses_em_falta": em_falta,
                       "movimentos": n_mov, "lido": por_api or any(x["n_linhas"] for x in meus),
                       "extratos": meus})
    e = {"empresa": empresa, "mes": mes, "registo": empresa in SEM_FECHO, "periodo": per,
         "faturas": {k: (float(v) if isinstance(v, Decimal) else int(v)) for k, v in dict(f).items()},
         "movimentos": {k: (float(v) if isinstance(v, Decimal) else int(v)) for k, v in dict(m).items()},
         "bancos": bancos}
    try:
        e["enviado"] = bool(await conn.fetchval(
            "SELECT count(*) FROM contab_envios WHERE empresa=$1 AND mes=$2", empresa, per["chave"]))
    except Exception:
        e["enviado"] = False                         # a tabela so existe depois do primeiro envio
    e.update(avaliar(e))
    return e


async def _fechar_alertas_feitos(ja: bool = False) -> None:
    """Fecha os cartoes do Hoje que deixaram de ser verdade (ver services/alertas_reconciliar)."""
    try:
        from services import alertas_reconciliar
        if ja:
            await alertas_reconciliar.reconciliar(aplicar=True)
        else:
            await alertas_reconciliar.reconciliar_com_calma()
    except Exception as exc:
        log.warning("contab.alertas_falhou", err=str(exc)[:200])


@router.get("/contabilidade", response_class=FileResponse)
async def contabilidade_html():
    return FileResponse(str(_AQUI / "static" / "contabilidade.html"), media_type="text/html")


@router.get("/api/contab/painel")
async def api_painel(mes: str | None = None):
    mes = mes or mes_anterior()
    if not RE_MES.match(mes):
        return _erro("mes invalido (AAAA-MM)")
    await _fechar_alertas_feitos()
    pool = await _pool()
    async with pool.acquire() as conn:
        await _garantir(conn)
        empresas = [await retrato(conn, e, mes) for e in EMPRESAS_PACOTE]
        meses = await conn.fetch(
            """SELECT DISTINCT to_char(mes,'YYYY-MM') AS m FROM faturas
                WHERE mes IS NOT NULL AND mes >= (date_trunc('month', now()) - interval '11 months')
                ORDER BY 1 DESC""")
    lista = sorted({r["m"] for r in meses} | {mes, mes_anterior(), date.today().strftime("%Y-%m")}, reverse=True)
    p = prazo(mes)
    return JSONResponse(_j({"mes": mes, "meses": lista[:12], "prazo": p, "dias_para_prazo": (p - _hoje()).days,
                            "empresas": empresas, "empresas_upload": list(EMPRESAS_PACOTE),
                            "bancos": {k: [b.get("banco") for b in v] for k, v in bancos_config().items()}}))


@router.get("/api/contab/detalhe")
async def api_detalhe(empresa: str, mes: str):
    if not RE_MES.match(mes) or empresa not in EMPRESAS_PACOTE:
        return _erro("empresa ou mes invalido")
    per = periodo(empresa, mes)
    de, ate = per["de"], per["ate"]
    pool = await _pool()
    async with pool.acquire() as conn:
        await _garantir(conn)
        r = await retrato(conn, empresa, mes)
        fats = await conn.fetch(
            """SELECT f.id, f.fornecedor, f.data_fatura, f.valor, f.moeda, f.referencia, f.estado,
                      f.aviso, f.motivo,
                      EXISTS (SELECT 1 FROM movimentos_bancarios m WHERE m.fatura_id = f.id) AS paga
                 FROM faturas f
                WHERE f.empresa = $1 AND f.mes BETWEEN $2 AND $3 AND f.estado <> 'ignorada'
                ORDER BY f.data_fatura NULLS LAST, f.fornecedor""", empresa, de, ate)
        movs = await conn.fetch(
            """SELECT id, data, valor, moeda, valor_orig, moeda_orig, descricao, contraparte, conta_nome,
                      fonte, match_estado, nota
                 FROM movimentos_bancarios
                WHERE empresa = $1 AND data BETWEEN $2 AND $3 AND categoria = 'despesa'
                  AND match_estado IN ('sem_fatura','por_casar')
                ORDER BY data, valor""", empresa, de, ate)
        disp = await conn.fetch(
            """SELECT id, data, valor, moeda, descricao, contraparte, conta_nome, nota
                 FROM movimentos_bancarios
                WHERE empresa = $1 AND data BETWEEN $2 AND $3 AND categoria = 'despesa'
                  AND match_estado IN ('nao_precisa','ignorado')
                ORDER BY data, valor""", empresa, de, ate)
    r["lista_faturas"] = [dict(x) for x in fats]
    r["sem_fatura"] = [dict(x) for x in movs]
    r["dispensadas"] = [dict(x) for x in disp]
    r["prazo"] = per["prazo"]
    return JSONResponse(_j(r))


# ----------------------------------------------------------------- fatura

EMPRESAS_FORA = ("Previnsa", "JMSoares")      # tem NIF conhecido mas gerem-se fora da app
_LIDOS: dict[str, tuple[float, dict]] = {}    # sha256 -> (quando, leitura); evita ler duas vezes com o modelo
_LIDOS_TTL = 1800


async def _ler_documento(dados: bytes, nome: str) -> dict:
    """Ficheiro -> {"pdf", "meta", "texto", "recibo", "origem", "aviso_leitura"}. Nao grava nada
    e nao depende da entidade: e o que permite decidir a entidade depois de ler."""
    from services.doc_fiscal import classificar, e_recibo
    from services.invoices import extract_metadata, texto_pdf
    from workers import drive_sync

    fmt = extratos.formato_de(dados, nome)
    if fmt == "imagem" or nome.lower().endswith(EXT_IMAGEM):
        meta = await drive_sync.ler_foto(dados)
        pdf = await asyncio.to_thread(drive_sync.imagem_para_pdf, dados)
        aviso = None
        if not meta.get("e_documento_fiscal", True) and meta.get("tipo") in (None, "outro"):
            aviso = "a fotografia nao parece um documento fiscal; confirma os dados"
        return {"pdf": pdf, "meta": meta, "texto": "", "recibo": meta.get("tipo") == "recibo",
                "origem": "foto", "aviso_leitura": aviso}
    if fmt != "pdf":
        raise ValueError("so aceito PDF ou fotografia (JPG, PNG, HEIC)")
    texto = texto_pdf(dados)
    if not texto.strip():
        return {"pdf": dados, "meta": {"supplier": Path(nome).stem[:40] or None}, "texto": "", "recibo": False,
                "origem": "pdf_imagem",
                "aviso_leitura": "PDF sem texto (digitalizado); confirma fornecedor, data e valor"}
    meta = await extract_metadata(dados, hint_subject=nome)
    if meta.get("error") and not meta.get("supplier"):
        meta = {"supplier": Path(nome).stem[:40] or None, "error": meta.get("error")}
    recibo = e_recibo(texto)["e_recibo"]
    aviso = None
    if not recibo:
        # Quem carrega a mao esta a dizer que e fatura. So se contraria quando o
        # classificador reconhece outra coisa (extrato, orcamento, aviso de
        # cobranca); "indeterminado" e o caso normal de faturas estrangeiras.
        c = classificar(texto, nome)
        if not c["e_fatura"] and c["tipo"] != "indeterminado":
            aviso = "parece ser %s e nao uma fatura; confirma antes de entregar" % c["tipo"].replace("_", " ")
        elif meta.get("amount") in (None, "") or not meta.get("date"):
            aviso = "nao consegui ler %s; confirma os dados" % (
                "o valor e a data" if not meta.get("date") and meta.get("amount") in (None, "")
                else "a data" if not meta.get("date") else "o valor")
    return {"pdf": dados, "meta": meta, "texto": texto, "recibo": recibo, "origem": "pdf", "aviso_leitura": aviso}


def _aviso_para(p: dict, empresa: str) -> str | None:
    """Aviso final de um documento ja lido, agora que se sabe a entidade."""
    from services.doc_fiscal import verificar_destinatario
    from workers import drive_sync
    if p["recibo"]:
        return None
    if p["origem"] == "foto":
        return drive_sync._aviso_foto(p["meta"], empresa) or p["aviso_leitura"]
    if p["texto"]:
        return verificar_destinatario(p["texto"], empresa) or p["aviso_leitura"]
    return p["aviso_leitura"]


async def _nifs(conn) -> dict[str, str]:
    """NIF -> entidade, da ficha das empresas (ecra Empresas) e do doc_fiscal."""
    from services.doc_fiscal import NIF_EMPRESA
    out = {nif: emp for emp, nif in NIF_EMPRESA.items()}
    try:
        for r in await conn.fetch("SELECT empresa, valor FROM empresa_dados WHERE campo ILIKE 'NIF%'"):
            nif = re.sub(r"\D", "", r["valor"] or "")
            if len(nif) == 9:
                out.setdefault(nif, r["empresa"])
    except Exception:
        pass
    return out


def _nifs_do_documento(p: dict) -> set[str]:
    nifs = set()
    cliente = re.sub(r"\D", "", str(p["meta"].get("customer_nif") or ""))
    if len(cliente) == 9:
        nifs.add(cliente)
    if p["texto"]:
        from services.doc_fiscal import _nifs_no_texto, _norm
        nifs |= _nifs_no_texto(_norm(p["texto"]))
    return nifs


async def adivinhar_entidade(conn, p: dict) -> dict:
    """De que entidade e este documento? Devolve {"empresa", "porque", "movimento_id", "opcoes", "fora"}.

    Ordem das provas:
      1. um pagamento no banco, ainda sem fatura, que casa com o valor e a data (e de
         preferencia com o nome): diz a entidade e ja fica casado;
      2. o NIF do cliente no documento. O NIF pessoal serve a ENI e ao Pessoal, por
         isso sozinho nao decide;
      3. nada: pergunta-se.
    Nunca se escolhe por palpite: errar a entidade poe a despesa na contabilidade errada.
    """
    from services.doc_fiscal import NIF_PESSOAL
    meta = p["meta"]
    res = {"empresa": None, "porque": None, "movimento_id": None, "opcoes": list(EMPRESAS_PACOTE), "fora": None}
    mapa = await _nifs(conn)
    nifs = _nifs_do_documento(p)
    por_nif = {mapa[n] for n in nifs if n in mapa}
    pessoal = any(n in NIF_PESSOAL for n in nifs) or "Pessoal" in por_nif
    por_nif.discard("Pessoal")
    fora = [e for e in por_nif if e in EMPRESAS_FORA]
    dentro = [e for e in por_nif if e in EMPRESAS_PACOTE]
    if fora and not dentro and not pessoal:
        res.update(fora=fora[0], opcoes=[])
        return res

    data = extratos.ler_data(meta.get("date")) if meta.get("date") else None
    valor = extratos.ler_valor(meta.get("amount")) if meta.get("amount") not in (None, "") else None
    if data and valor and not p["recibo"]:
        fat = {"valor": valor, "moeda": (meta.get("currency") or "EUR"), "fornecedor": meta.get("supplier"),
               "data_fatura": data}
        movs = await conn.fetch(
            """SELECT id, empresa, fonte, data, tipo, valor, moeda, valor_orig, moeda_orig, descricao, contraparte
                 FROM movimentos_bancarios
                WHERE categoria = 'despesa' AND match_estado IN ('sem_fatura','por_casar')
                  AND empresa = ANY($1::text[]) AND data BETWEEN $2 AND $3""",
            list(EMPRESAS_PACOTE), data - timedelta(days=45), data + timedelta(days=45))
        pontos = sorted(((movimentos_db.pontuar(dict(m), fat), m) for m in movs), key=lambda x: -x[0])
        pontos = [(s, m) for s, m in pontos if s >= 1.0]
        if pontos:
            melhor_s, melhor = pontos[0]
            outras = {m["empresa"] for s, m in pontos if m["empresa"] != melhor["empresa"] and s >= melhor_s - 0.5}
            contradiz = bool(dentro) and melhor["empresa"] not in dentro
            if not outras and not contradiz:
                res.update(empresa=melhor["empresa"], movimento_id=str(melhor["id"]),
                           porque="casa com o pagamento de %s no banco" % melhor["data"].strftime("%d/%m"))
                return res
            res["opcoes"] = sorted(outras | {melhor["empresa"]} | set(dentro), key=list(EMPRESAS_PACOTE).index)

    if len(dentro) == 1 and not pessoal:
        res.update(empresa=dentro[0], porque="NIF da %s no documento" % dentro[0])
    elif pessoal and not dentro:
        res["opcoes"] = ["ENI", "Pessoal"]
    return res


async def _fatura(conn, fid) -> dict | None:
    r = await conn.fetchrow(
        """SELECT id, empresa, to_char(mes,'YYYY-MM') AS mes, fornecedor, data_fatura, valor, moeda,
                  referencia, estado, aviso, motivo, ficheiro,
                  EXISTS (SELECT 1 FROM movimentos_bancarios m WHERE m.fatura_id = faturas.id) AS paga
             FROM faturas WHERE id = $1""", fid)
    return dict(r) if r else None


def _resumo_meta(meta: dict) -> dict:
    return {"fornecedor": meta.get("supplier"), "data_fatura": meta.get("date"),
            "valor": float(extratos.ler_valor(meta.get("amount"))) if extratos.ler_valor(meta.get("amount")) is not None else None,
            "moeda": meta.get("currency") or "EUR"}


@router.post("/api/contab/fatura")
async def api_fatura(request: Request, empresa: str = "auto", nome: str = "fatura.pdf",
                     mes: str | None = None, movimento_id: str | None = None):
    """Carrega uma fatura. empresa=auto deixa a app decidir a entidade (ver adivinhar_entidade);
    quando nao consegue, nao grava nada e devolve precisa_empresa com as opcoes."""
    from workers import drive_sync
    from services.invoices import _hashes
    import hashlib
    import time

    if empresa != "auto" and empresa not in EMPRESAS_PACOTE:
        return _erro("empresa desconhecida")
    if mes and not RE_MES.match(mes):
        return _erro("mes invalido")
    dados = await _corpo(request, MAX_FATURA)
    if dados is None:
        return _erro("ficheiro vazio ou acima de 20 MB", 413)
    sha = hashlib.sha256(dados).hexdigest()

    pool = await _pool()
    # Mesmo ficheiro outra vez: devolve a fatura que ja existe em vez de duplicar.
    ja = _hashes().get(sha)
    if ja and (FATURAS_ROOT / ja).exists():
        async with pool.acquire() as conn:
            fid = await conn.fetchval("SELECT id FROM faturas WHERE ficheiro = $1", ja)
            if fid:
                return JSONResponse(_j({"ok": True, "repetida": True, "fatura": await _fatura(conn, fid)}))

    agora = time.time()
    for k in [k for k, (t, _) in _LIDOS.items() if agora - t > _LIDOS_TTL]:
        _LIDOS.pop(k, None)
    if sha in _LIDOS:
        p = _LIDOS[sha][1]
    else:
        try:
            p = await _ler_documento(dados, nome)
        except ValueError as exc:
            return _erro(str(exc), 415)
        except Exception as exc:
            log.warning("contab.fatura_falhou", nome=nome, err=str(exc))
            return _erro("nao consegui ler o documento: %s" % str(exc)[:160], 422)
        if len(_LIDOS) >= 60:                      # um lote grande nao pode encher a memoria
            _LIDOS.pop(min(_LIDOS, key=lambda k: _LIDOS[k][0]), None)
        _LIDOS[sha] = (agora, p)

    porque = None
    if empresa == "auto":
        async with pool.acquire() as conn:
            await _garantir(conn)
            g = await adivinhar_entidade(conn, p)
        if g["fora"]:
            _LIDOS.pop(sha, None)
            return JSONResponse(_j({"ok": True, "fora": g["fora"], "lido": _resumo_meta(p["meta"])}))
        if not g["empresa"]:
            return JSONResponse(_j({"ok": True, "precisa_empresa": True, "opcoes": g["opcoes"],
                                    "lido": _resumo_meta(p["meta"]), "recibo": p["recibo"]}))
        empresa, porque = g["empresa"], g["porque"]
        movimento_id = movimento_id or g["movimento_id"]
    _LIDOS.pop(sha, None)

    meta, recibo = p["meta"], p["recibo"]
    aviso = _aviso_para(p, empresa)
    trimestre = drive_sync._trimestre(meta)
    sub = Path(empresa) / trimestre / ("_recibos" if recibo else "")
    rel = await asyncio.to_thread(drive_sync._gravar_local, sub, drive_sync.nome_canonico(meta, recibo), p["pdf"])
    if recibo:
        estado, motivo = "ignorada", "recibo de pagamento, nao e a fatura"
    elif aviso:
        estado, motivo = "por_validar", "carregada na app; dados por confirmar"
    else:
        estado, motivo = "validada", "carregada na app"
    fid = await drive_sync._inscrever(rel, empresa, trimestre, meta, estado, motivo, aviso)

    async with pool.acquire() as conn:
        await _garantir(conn)
        if not fid:
            fid = await conn.fetchval("SELECT id FROM faturas WHERE ficheiro = $1", rel)
        else:
            fid = UUID(fid)
            await conn.execute(
                """UPDATE faturas SET validada_em = CASE WHEN estado='validada' THEN now() END,
                          mes = COALESCE(mes, $2::date) WHERE id = $1""",
                fid, limites(mes)[0] if mes else None)
        casou = False
        if movimento_id and not recibo:
            r = await conn.execute(
                """UPDATE movimentos_bancarios SET match_estado='casado', fatura_id=$2, actualizado_em=now()
                    WHERE id=$1::uuid AND empresa=$3 AND categoria='despesa'
                      AND match_estado IN ('sem_fatura','por_casar')""", movimento_id, fid, empresa)
            casou = r.endswith(" 1")
    if not casou and not recibo:
        try:
            await movimentos_db.reconciliar(desde=date.today() - timedelta(days=200))
        except Exception as exc:
            log.warning("contab.reconciliar_falhou", err=str(exc))

    drive_ok = None
    try:
        from services import drive
        # subpasta TEM de ir por nome: o 5.o argumento posicional e o mime_type.
        await asyncio.to_thread(lambda: drive.upload_bytes(
            p["pdf"], Path(rel).name, empresa, trimestre, subpasta="_recibos" if recibo else None))
        drive_ok = True
    except Exception as exc:
        drive_ok = False
        log.warning("contab.drive_falhou", err=str(exc))

    async with pool.acquire() as conn:
        fat = await _fatura(conn, fid)
        pago = await conn.fetchrow(
            "SELECT data, conta_nome FROM movimentos_bancarios WHERE fatura_id = $1 ORDER BY data LIMIT 1", fid)
    return JSONResponse(_j({"ok": True, "repetida": False, "fatura": fat, "recibo": recibo,
                            "origem": p["origem"], "drive": drive_ok, "porque": porque,
                            "pagamento": dict(pago) if pago else None}))


@router.post("/api/contab/fatura/{fatura_id}/dados")
async def api_fatura_dados(fatura_id: str, request: Request):
    """Corrige o que a leitura automatica falhou e, se pedido, valida."""
    try:
        d = await request.json()
        fid = UUID(fatura_id)
    except Exception:
        return _erro("pedido invalido")
    data = extratos.ler_data(d.get("data")) if d.get("data") else None
    valor = extratos.ler_valor(d.get("valor")) if d.get("valor") not in (None, "") else None
    if d.get("data") and not data:
        return _erro("data invalida")
    if d.get("valor") not in (None, "") and valor is None:
        return _erro("valor invalido")
    empresa = d.get("empresa")
    if empresa and empresa not in EMPRESAS_PACOTE:
        return _erro("empresa desconhecida")
    pool = await _pool()
    async with pool.acquire() as conn:
        r = await conn.execute(
            """UPDATE faturas SET
                  fornecedor = COALESCE($2, fornecedor),
                  data_fatura = COALESCE($3, data_fatura),
                  mes = COALESCE(date_trunc('month', $3::date)::date, mes),
                  valor = COALESCE($4, valor),
                  moeda = COALESCE($5, moeda),
                  empresa = COALESCE($6, empresa),
                  aviso = CASE WHEN $7 THEN NULL ELSE aviso END,
                  estado = CASE WHEN $7 THEN 'validada' ELSE estado END,
                  validada_em = CASE WHEN $7 THEN now() ELSE validada_em END,
                  actualizado_em = now()
                WHERE id = $1 AND estado <> 'entregue'""",
            fid, (d.get("fornecedor") or "").strip()[:120] or None, data, valor,
            (d.get("moeda") or "").strip().upper()[:3] or None, empresa, bool(d.get("validar")))
        if not r.endswith(" 1"):
            return _erro("fatura nao encontrada ou ja entregue", 404)
    try:
        await movimentos_db.reconciliar(desde=date.today() - timedelta(days=200))
    except Exception as exc:
        log.warning("contab.reconciliar_falhou", err=str(exc))
    async with pool.acquire() as conn:
        resposta = _j({"ok": True, "fatura": await _fatura(conn, fid)})
    await _fechar_alertas_feitos(ja=True)
    return JSONResponse(resposta)


# ---------------------------------------------------------------- extrato

@router.post("/api/contab/extrato")
async def api_extrato(request: Request, empresa: str, banco: str, mes: str, nome: str = "extrato",
                      meses: str | None = None):
    """`meses` (AAAA-MM separados por virgula) serve o extrato que cobre varios meses, como
    o trimestral: fica registado em cada um, lido uma so vez."""
    banco = re.sub(r"\s+", " ", banco or "").strip()[:60]
    if empresa not in EMPRESAS_PACOTE or not banco or not RE_MES.match(mes):
        return _erro("empresa, banco ou mes invalido")
    outros = [x.strip() for x in (meses or "").split(",") if x.strip() and x.strip() != mes]
    if len(outros) > 11 or not all(RE_MES.match(x) for x in outros):
        return _erro("lista de meses invalida")
    dados = await _corpo(request, extratos.MAX_BYTES)
    if dados is None:
        return _erro("ficheiro vazio ou acima de 25 MB", 413)

    rel, sha = await asyncio.to_thread(extratos.guardar_original, dados, empresa, banco, mes, nome)
    pool = await _pool()
    async with pool.acquire() as conn:
        await _garantir(conn)
        ja = await conn.fetchrow(
            "SELECT id, n_linhas, n_novas FROM extratos_bancarios WHERE empresa=$1 AND banco=$2 AND mes=$3 AND sha256=$4",
            empresa, banco, mes, sha)
        tem_api = _e_revolut(banco) and await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM movimentos_bancarios WHERE empresa=$1 AND fonte='revolut')", empresa)
    if ja:
        return JSONResponse(_j({"ok": True, "repetido": True, "linhas": ja["n_linhas"], "novas": 0}))

    if tem_api:
        # Os movimentos ja chegam pela API; ler o PDF so criava duplicados.
        leitura = {"formato": extratos.formato_de(dados, nome), "lido_por": "api", "linhas": [],
                   "saldos_batem": None, "erro": None}
    else:
        leitura = await extratos.ler(dados, nome)
    linhas = leitura["linhas"]
    de = min((l["data"] for l in linhas), default=None)
    ate = max((l["data"] for l in linhas), default=None)

    async with pool.acquire() as conn:
        async with conn.transaction():
            eid = await conn.fetchval(
                """INSERT INTO extratos_bancarios (empresa, banco, mes, periodo_de, periodo_ate, ficheiro,
                          nome_original, sha256, formato, lido_por, n_linhas, saldos_batem, nota)
                   VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13) RETURNING id""",
                empresa, banco, mes, de, ate, rel, nome[:200], sha, leitura["formato"], leitura["lido_por"],
                len(linhas), leitura["saldos_batem"], leitura["erro"])
            novas = await extratos.inscrever_linhas(conn, linhas, empresa, banco, str(eid)) if linhas else 0
            await conn.execute("UPDATE extratos_bancarios SET n_novas=$2 WHERE id=$1", eid, novas)
            for outro in outros:
                await conn.execute(
                    """INSERT INTO extratos_bancarios (empresa, banco, mes, periodo_de, periodo_ate, ficheiro,
                              nome_original, sha256, formato, lido_por, n_linhas, saldos_batem, nota)
                       VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,0,$11,$12)
                       ON CONFLICT (empresa, banco, mes, sha256) DO NOTHING""",
                    empresa, banco, outro, de, ate, rel, nome[:200], sha, leitura["formato"], leitura["lido_por"],
                    leitura["saldos_batem"], "mesmo ficheiro do extrato de %s" % mes)

    rec = None
    if novas:
        try:
            rec = await movimentos_db.reconciliar(desde=(de or date.today()) - timedelta(days=15))
        except Exception as exc:
            log.warning("contab.reconciliar_falhou", err=str(exc))

    drive_ok = None
    try:
        from services import drive

        def _subir():
            svc = drive._service()
            pasta = drive.ensure_path([empresa, "Fecho", mes], svc=svc)
            if Path(rel).name not in {f["name"] for f in drive.list_folder(pasta, svc=svc)}:
                drive.upload_bytes_to(pasta, dados, Path(rel).name, svc=svc)
        await asyncio.to_thread(_subir)
        drive_ok = True
    except Exception as exc:
        drive_ok = False
        log.warning("contab.drive_extrato_falhou", err=str(exc))

    fora = sum(1 for l in linhas if l["data"].strftime("%Y-%m") != mes)
    return JSONResponse(_j({
        "ok": True, "repetido": False, "formato": leitura["formato"], "lido_por": leitura["lido_por"],
        "linhas": len(linhas), "novas": novas, "fora_do_mes": fora, "periodo_de": de, "periodo_ate": ate,
        "saldos_batem": leitura["saldos_batem"], "aviso": leitura["erro"],
        "casadas": (rec or {}).get("casados"), "drive": drive_ok}))


# ------------------------------------------------------------- movimentos

@router.post("/api/contab/movimento/{mov_id}/accao")
async def api_movimento_accao(mov_id: str, accao: str, nota: str | None = None, fatura_id: str | None = None):
    try:
        mid = UUID(mov_id)
        fid = UUID(fatura_id) if fatura_id else None
    except ValueError:
        return _erro("id invalido")
    pool = await _pool()
    async with pool.acquire() as conn:
        if accao == "nao_precisa":
            r = await conn.execute(
                """UPDATE movimentos_bancarios SET match_estado='nao_precisa', nota=COALESCE($2, nota),
                          actualizado_em=now() WHERE id=$1 AND categoria='despesa'""",
                mid, (nota or "").strip()[:200] or None)
        elif accao == "sem_fatura":
            r = await conn.execute(
                """UPDATE movimentos_bancarios SET match_estado='sem_fatura', fatura_id=NULL,
                          actualizado_em=now() WHERE id=$1 AND categoria='despesa'""", mid)
        elif accao == "casar" and fid:
            r = await conn.execute(
                """UPDATE movimentos_bancarios SET match_estado='casado', fatura_id=$2,
                          actualizado_em=now() WHERE id=$1 AND categoria='despesa'""", mid, fid)
        else:
            return _erro("accao desconhecida")
    await _fechar_alertas_feitos(ja=True)
    return JSONResponse({"ok": True, "aplicado": r.endswith(" 1")})


POR_FORA = "(por email, fora da app)"


async def registar_envio_por_fora(conn, empresa: str, mes: str, n_faturas: int = 0) -> None:
    """Fica registo de que o periodo foi entregue sem ser pela app; uma vez por periodo."""
    import contabilidade_envio as env
    await env._garantir(conn)
    chave = periodo(empresa, mes)["chave"]
    if not await conn.fetchval("SELECT count(*) FROM contab_envios WHERE empresa=$1 AND mes=$2", empresa, chave):
        await conn.execute(
            """INSERT INTO contab_envios (empresa, mes, para, de, assunto, anexos, faturas)
               VALUES ($1,$2,$3,$3,'Marcado como entregue','[]'::jsonb,$4)""", empresa, chave, POR_FORA, n_faturas)


@router.post("/api/contab/entregar")
async def api_entregar(empresa: str, mes: str):
    """O pacote foi enviado a contabilidade: as validadas sem problema passam a entregues."""
    if empresa not in EMPRESAS_PACOTE or not RE_MES.match(mes):
        return _erro("empresa ou mes invalido")
    if empresa in SEM_FECHO:
        return _erro("%s e so registo interno: nao ha pacote para entregar" % empresa)
    pool = await _pool()
    async with pool.acquire() as conn:
        r = await conn.execute(
            """UPDATE faturas SET estado='entregue', entregue_em=now(), actualizado_em=now()
                WHERE empresa=$1 AND mes BETWEEN $2 AND $3 AND estado='validada' AND aviso IS NULL""",
            empresa, periodo(empresa, mes)["de"], periodo(empresa, mes)["ate"])
        await registar_envio_por_fora(conn, empresa, mes, int(r.rsplit(" ", 1)[-1]))
    await _fechar_alertas_feitos(ja=True)
    return JSONResponse({"ok": True, "entregues": int(r.rsplit(" ", 1)[-1])})


# 09-12-2026: enviar o pacote a contabilidade (pre-visualizacao e envio pelo Gmail).
from contabilidade_envio import router as _envio_router  # noqa: E402
router.include_router(_envio_router)
