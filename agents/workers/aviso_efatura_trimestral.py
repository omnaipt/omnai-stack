"""Aviso trimestral: validar as faturas pessoais no e-fatura (09-12-2026).

O Pessoal nao tem contabilidade nem fecho mensal: e registo interno. O que o
David quer e ser lembrado, uma vez por trimestre, de ir ao Portal das Financas
confirmar as faturas emitidas com o seu NIF. Corre a 5 de janeiro, abril, julho
e outubro e fala do trimestre que acabou. So cria um cartao no ecra Hoje; nao
entra no Portal nem valida nada.
"""
from __future__ import annotations

from datetime import date

import structlog

log = structlog.get_logger()
WORKER_NAME = "aviso-efatura-trimestral"
PORTAL = "https://faturas.portaldasfinancas.gov.pt"
ORDINAL = {1: "1.º", 2: "2.º", 3: "3.º", 4: "4.º"}


def trimestre_anterior(hoje: date | None = None) -> tuple[int, int, date, date]:
    """(ano, trimestre, primeiro dia, primeiro dia do trimestre seguinte) do trimestre que acabou."""
    h = hoje or date.today()
    t = (h.month - 1) // 3          # trimestre corrente, base 0
    ano, tri = (h.year - 1, 4) if t == 0 else (h.year, t)
    ini = date(ano, 3 * (tri - 1) + 1, 1)
    fim = date(ano + 1, 1, 1) if tri == 4 else date(ano, 3 * tri + 1, 1)
    return ano, tri, ini, fim


async def run(hoje: date | None = None) -> dict:
    from services import faturas_db
    from services.briefing_emit import emit_briefing

    ano, tri, ini, fim = trimestre_anterior(hoje)
    pool = await faturas_db._get_pool()
    async with pool.acquire() as conn:
        r = await conn.fetchrow(
            """SELECT count(*) FILTER (WHERE estado <> 'ignorada') AS n,
                      count(*) FILTER (WHERE estado = 'por_validar') AS por_validar,
                      COALESCE(sum(valor) FILTER (WHERE estado <> 'ignorada' AND moeda = 'EUR'), 0) AS eur
                 FROM faturas WHERE empresa = 'Pessoal' AND data_fatura >= $1 AND data_fatura < $2""", ini, fim)
    detalhe = ("Na app tens %d fatura%s pessoa%s deste trimestre (%s EUR)%s. Abre o e-fatura, confirma as "
               "faturas emitidas com o teu NIF e classifica as que estiverem pendentes."
               % (r["n"], "" if r["n"] == 1 else "s", "l" if r["n"] == 1 else "is",
                  ("%.2f" % float(r["eur"])).replace(".", ","),
                  ", %d ainda por confirmar na app" % r["por_validar"] if r["por_validar"] else ""))
    chave = await emit_briefing(
        tipo="efatura_trimestral",
        titulo="Validar e-fatura do %s trimestre de %d (pessoal)" % (ORDINAL[tri], ano),
        detalhe=detalhe, urgencia="P2", empresa="Pessoal", chave_parts=(str(ano), "T%d" % tri),
        link_origem=PORTAL, metadata={"ano": ano, "trimestre": tri, "faturas_na_app": r["n"]},
        worker_name=WORKER_NAME)
    return {"status": "ok", "ano": ano, "trimestre": tri, "faturas": r["n"], "cartao": chave}
