"""Testes do modulo de pacotes contabilisticos (09-12-2026).

Parte 1: leitura de extratos, funcoes puras.
Parte 2: API contra um Postgres verdadeiro (POSTGRES_DSN), com o modelo e o Drive
         substituidos: nenhuma chamada sai para fora.

Correr:  POSTGRES_DSN=postgresql://postgres@/omnai?host=/tmp/pg&port=5544 \
         FATURAS_DIR=/tmp/faturas_teste pytest tests/test_contabilidade.py -q
"""
import asyncio
import io
import os
import sys
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

RAIZ = Path(__file__).resolve().parents[1] / "agents"
sys.path.insert(0, str(RAIZ))
os.environ.setdefault("FATURAS_DIR", "/tmp/faturas_teste")
os.environ.setdefault("ANTHROPIC_API_KEY", "teste")
Path(os.environ["FATURAS_DIR"]).mkdir(parents=True, exist_ok=True)

from services import extratos  # noqa: E402
import contabilidade_api  # noqa: E402,F401  (cedo, para fixar FATURAS_DIR antes de outros testes mexerem no ambiente)
import contabilidade_envio  # noqa: E402,F401

D = Decimal


# ------------------------------------------------------------ valores e datas

@pytest.mark.parametrize("txt,esperado", [
    ("1.234,56", "1234.56"), ("-1 234,56 EUR", "-1234.56"), ("(12,00)", "-12.00"),
    ("12,00-", "-12.00"), ("1234.56", "1234.56"), ("12,5", "12.50"), ("1.234", "1234.00"),
    ("0.500", "0.50"), ("45,00 D", "-45.00"), ("45,00 C", "45.00"), ("€ 9,99", "9.99"),
    ("1,234.56", "1234.56"), ("−18,00", "-18.00"), ("+3,10", "3.10"),
])
def test_ler_valor(txt, esperado):
    assert extratos.ler_valor(txt) == D(esperado)


@pytest.mark.parametrize("txt", ["", "abc", "12/11/2026", "-", None])
def test_ler_valor_recusa(txt):
    assert extratos.ler_valor(txt) is None


@pytest.mark.parametrize("txt,esperado", [
    ("05-11-2026", date(2026, 11, 5)), ("5/11/2026", date(2026, 11, 5)), ("2026-11-05", date(2026, 11, 5)),
    ("05.11.26", date(2026, 11, 5)), ("2026-11-05T10:22:00Z", date(2026, 11, 5)), ("46331", date(2026, 11, 5)),
])
def test_ler_data(txt, esperado):
    assert extratos.ler_data(txt) == esperado


def test_ler_data_recusa():
    assert extratos.ler_data("31-02-2026") is None
    assert extratos.ler_data("total") is None
    assert extratos.ler_data("123") is None


# ------------------------------------------------------------------- CSV

CSV_DEB_CRED = (
    "Millennium bcp;;;;;\r\n"
    "Conta;PT50 0033 0000 1234;;;;\r\n"
    "Período;01-11-2026 a 30-11-2026;;;;\r\n"
    ";;;;;\r\n"
    "Data lançamento;Data valor;Descrição;Débito;Crédito;Saldo contabilístico\r\n"
    "03-11-2026;03-11-2026;COMPRA 4521 CONTINENTE MAFRA;45,30;;954,70\r\n"
    "05-11-2026;05-11-2026;TRF P/ Hostinger International;120,00;;834,70\r\n"
    "10-11-2026;10-11-2026;TRF DE CLIENTE ABC LDA;;1.500,00;2.334,70\r\n"
    "15-11-2026;15-11-2026;COMISSAO MANUTENCAO DE CONTA;7,99;;2.326,71\r\n"
    "15-11-2026;15-11-2026;IMPOSTO DO SELO;0,32;;2.326,39\r\n"
    "20-11-2026;20-11-2026;PAG SERV 21234 SEGURANCA SOCIAL;310,00;;2.016,39\r\n"
    "Saldo final;;;;;2.016,39\r\n"
).encode("cp1252")


def test_csv_debito_credito_com_preambulo():
    r = extratos.linhas_de_tabela(extratos.tabela_de_csv(CSV_DEB_CRED))
    assert r["erro"] is None
    l = r["linhas"]
    assert len(l) == 6
    assert l[0] == {"data": date(2026, 11, 3), "descricao": "COMPRA 4521 CONTINENTE MAFRA",
                    "valor": D("-45.30"), "saldo": D("954.70")}
    assert l[2]["valor"] == D("1500.00")
    assert sum(x["valor"] for x in l) == D("1016.39")
    assert extratos.saldos_batem(l) is True


CSV_MONTANTE = (
    "Data mov.,Data valor,Descrição,Montante,Saldo\n"
    "\"2026-11-28\",\"2026-11-28\",\"LEVANTAMENTO ATM\",\"-60,00\",\"440,00\"\n"
    "\"2026-11-12\",\"2026-11-12\",\"COMPRA GALP MAFRA\",\"-55,10\",\"500,00\"\n"
    "\"2026-11-02\",\"2026-11-02\",\"TRANSFERENCIA DE JOAO\",\"555,10\",\"555,10\"\n"
).encode("utf-8")


def test_csv_montante_com_virgulas_e_ordem_inversa():
    r = extratos.linhas_de_tabela(extratos.tabela_de_csv(CSV_MONTANTE))
    assert [x["valor"] for x in r["linhas"]] == [D("-60.00"), D("-55.10"), D("555.10")]
    assert extratos.saldos_batem(r["linhas"]) is True   # extrato do mais recente para o mais antigo


def test_saldos_detectam_linha_em_falta():
    l = extratos.linhas_de_tabela(extratos.tabela_de_csv(CSV_DEB_CRED))["linhas"]
    del l[3]
    assert extratos.saldos_batem(l) is False


def test_sem_cabecalho_infere_colunas():
    dados = "03/11/2026;COMPRA LIDL;-12,40;987,60\n04/11/2026;COMPRA BP;-40,00;947,60\n".encode()
    r = extratos.linhas_de_tabela(extratos.tabela_de_csv(dados))
    assert [(x["data"].day, x["valor"]) for x in r["linhas"]] == [(3, D("-12.40")), (4, D("-40.00"))]
    assert r["linhas"][0]["descricao"] == "COMPRA LIDL"


def test_ficheiro_sem_tabela_da_erro_e_nao_linhas():
    r = extratos.linhas_de_tabela(extratos.tabela_de_csv(b"ola\nisto nao e um extrato\n"))
    assert r["linhas"] == [] and r["erro"]


# ------------------------------------------------------------ XLSX e HTML

def _xlsx(linhas):
    """XLSX minimo: strings partilhadas para texto, numeros em bruto."""
    partilhadas, folha = [], []
    for i, linha in enumerate(linhas, 1):
        cs = []
        for j, v in enumerate(linha):
            ref = "%s%d" % (chr(65 + j), i)
            if v is None:
                continue
            if isinstance(v, (int, float)):
                cs.append('<c r="%s"><v>%s</v></c>' % (ref, v))
            else:
                partilhadas.append(v)
                cs.append('<c r="%s" t="s"><v>%d</v></c>' % (ref, len(partilhadas) - 1))
        folha.append('<row r="%d">%s</row>' % (i, "".join(cs)))
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("xl/sharedStrings.xml", "<sst %s>%s</sst>" % (
            ns, "".join("<si><t>%s</t></si>" % s for s in partilhadas)))
        z.writestr("xl/worksheets/sheet1.xml", "<worksheet %s><sheetData>%s</sheetData></worksheet>" % (
            ns, "".join(folha)))
    return b.getvalue()


def test_xlsx_com_datas_em_numero_de_serie():
    dados = _xlsx([
        ["Caixa Geral de Depositos"],
        ["Data mov.", "Data valor", "Descrição", "Débito", "Crédito", "Saldo contabilístico"],
        [46329, 46329, "COMPRA WORTEN", 199.99, None, 800.01],
        [46331, 46331, "TRF Cliente XPTO", None, 1000, 1800.01],
    ])
    assert extratos.formato_de(dados, "extrato.xlsx") == "xlsx"
    r = extratos.linhas_de_tabela(extratos.tabela_de_xlsx(dados))
    assert r["linhas"] == [
        {"data": date(2026, 11, 3), "descricao": "COMPRA WORTEN", "valor": D("-199.99"), "saldo": D("800.01")},
        {"data": date(2026, 11, 5), "descricao": "TRF Cliente XPTO", "valor": D("1000.00"), "saldo": D("1800.01")},
    ]


def test_html_disfarcado_de_xls():
    dados = ("<html><body><table><tr><th>Data</th><th>Descritivo</th><th>Valor</th></tr>"
             "<tr><td>07-11-2026</td><td>DD EDP COMERCIAL</td><td>-84,12</td></tr></table></body></html>").encode()
    assert extratos.formato_de(dados, "mov.xls") == "html"
    r = extratos.linhas_de_tabela(extratos.tabela_de_html(dados))
    assert r["linhas"][0]["valor"] == D("-84.12") and r["linhas"][0]["descricao"] == "DD EDP COMERCIAL"


def test_xls_binario_antigo_e_recusado_com_mensagem():
    r = asyncio.run(extratos.ler(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 200, "extrato.xls"))
    assert r["linhas"] == [] and "CSV" in r["erro"]


# --------------------------------------------------------- categorias e chaves

@pytest.mark.parametrize("desc,valor,cat,estado", [
    ("COMPRA 4521 CONTINENTE MAFRA", "-45.30", "despesa", "por_casar"),
    ("COMISSAO MANUTENCAO DE CONTA", "-7.99", "taxa", "nao_precisa"),
    ("IMPOSTO DO SELO", "-0.32", "taxa", "nao_precisa"),
    ("PAG SERV 21234 SEGURANCA SOCIAL", "-310.00", "estado", "nao_precisa"),
    ("TRF VENCIMENTO NOVEMBRO JOAO", "-900.00", "salario", "nao_precisa"),
    ("TRF DE CLIENTE ABC", "1500.00", "receita", "nao_precisa"),
    ("TRANSFERENCIA ENTRE CONTAS", "-2000.00", "interno", "nao_precisa"),
    ("TRF P/ Hostinger International", "-120.00", "despesa", "por_casar"),
    ("PIVA SERVICOS LDA", "-50.00", "despesa", "por_casar"),          # 'iva' dentro de uma palavra nao conta
])
def test_categorizar(desc, valor, cat, estado):
    c, e, _ = extratos.categorizar(desc, D(valor))
    assert (c, e) == (cat, estado)


def test_contraparte():
    assert extratos.contraparte_de("COMPRA 4521 CONTINENTE MAFRA") == "CONTINENTE MAFRA"
    assert extratos.contraparte_de("TRF P/ Hostinger International") == "Hostinger International"


def test_chaves_estaveis_e_distintas():
    l = extratos.linhas_de_tabela(extratos.tabela_de_csv(CSV_DEB_CRED))["linhas"]
    a = extratos.chaves_unicas(l, "Sopato", "CCAM Mafra")
    assert a == extratos.chaves_unicas(l, "Sopato", "CCAM Mafra") and len(set(a)) == len(a)
    assert set(a).isdisjoint(extratos.chaves_unicas(l, "JMSoares", "CCAM Mafra"))
    # sem saldo, dois cafes iguais no mesmo dia sao dois movimentos
    iguais = [{"data": date(2026, 11, 3), "descricao": "CAFE", "valor": D("-1.20"), "saldo": None}] * 2
    assert len(set(extratos.chaves_unicas(iguais, "OMNAI", "BCP"))) == 2


# -------------------------------------------------------------------- PDF

def _pdf(texto_linhas):
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
    w = PdfWriter()
    pag = w.add_blank_page(width=595, height=842)
    fonte = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                              NameObject("/BaseFont"): NameObject("/Helvetica")})
    pag[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject(
        {NameObject("/F1"): w._add_object(fonte)})})
    ops = ["BT /F1 10 Tf 40 800 Td 14 TL"] + ["(%s) Tj T*" % t.replace("(", "[").replace(")", "]") for t in texto_linhas] + ["ET"]
    s = DecodedStreamObject()
    s.set_data("\n".join(ops).encode("latin-1"))
    pag[NameObject("/Contents")] = w._add_object(s)
    b = io.BytesIO()
    w.write(b)
    return b.getvalue()


def test_pdf_pelo_modelo_com_saldos_conferidos():
    pdf = _pdf(["EXTRATO 11/2026", "03-11 COMPRA LIDL 12,40 987,60", "04-11 COMPRA BP 40,00 947,60",
                "09-11 TRF CLIENTE 100,00 1047,60"])
    visto = {}

    async def falso(system, prompt, max_tokens):
        visto["prompt"] = prompt
        return ('```json\n{"linhas":[{"data":"2026-11-03","descricao":"COMPRA LIDL","valor":-12.40,"saldo":987.60},'
                '{"data":"2026-11-04","descricao":"COMPRA BP","valor":-40.00,"saldo":947.60},'
                '{"data":"2026-11-09","descricao":"TRF CLIENTE","valor":100.00,"saldo":1047.60}]}\n```')

    r = asyncio.run(extratos.ler(pdf, "extrato.pdf", gerar=falso))
    assert "COMPRA LIDL" in visto["prompt"]
    assert r["lido_por"] == "ia" and len(r["linhas"]) == 3 and r["saldos_batem"] is True


def test_pdf_modelo_que_perde_uma_linha_fica_assinalado():
    pdf = _pdf(["03-11 COMPRA LIDL 12,40 987,60"])

    async def falso(system, prompt, max_tokens):
        return ('{"linhas":[{"data":"2026-11-03","descricao":"A","valor":-12.40,"saldo":987.60},'
                '{"data":"2026-11-09","descricao":"C","valor":100.00,"saldo":1047.60},'
                '{"data":"2026-11-10","descricao":"D","valor":-1.00,"saldo":1046.60}]}')

    r = asyncio.run(extratos.ler(pdf, "extrato.pdf", gerar=falso))
    assert r["saldos_batem"] is False


def test_pdf_sem_texto_pede_outro_formato():
    from pypdf import PdfWriter
    w = PdfWriter()
    w.add_blank_page(width=100, height=100)
    b = io.BytesIO()
    w.write(b)
    r = asyncio.run(extratos.ler(b.getvalue(), "digitalizado.pdf"))
    assert r["linhas"] == [] and "CSV" in r["erro"]


# ----------------------------------------------------------------- avaliar

def _retrato(**k):
    base = {"faturas": {"por_validar": 0, "validadas": 0, "entregues": 0, "com_aviso": 0},
            "movimentos": {"total": 0, "despesas": 0, "sem_fatura": 0, "sem_fatura_eur": 0.0},
            "bancos": []}
    for chave, v in k.items():
        base[chave].update(v) if isinstance(v, dict) else base.__setitem__(chave, v)
    return base


def test_avaliar():
    import contabilidade_api as c
    assert c.avaliar(_retrato())["estado"] == "sem_dados"
    r = c.avaliar(_retrato(faturas={"validadas": 6}, bancos=[
        {"banco": "CCAM Mafra", "por_api": False, "ficheiro": False}]))
    assert r["estado"] == "em_falta" and r["faltas"][0]["texto"] == "extrato CCAM Mafra" and r["cego"]
    r = c.avaliar(_retrato(faturas={"validadas": 6}, movimentos={"total": 20, "despesas": 9, "sem_fatura": 2,
                                                                 "sem_fatura_eur": 71.5},
                           bancos=[{"banco": "Revolut Business", "por_api": True, "ficheiro": False}]))
    assert [f["tipo"] for f in r["faltas"]] == ["sem_fatura", "extrato"]
    assert r["faltas"][1]["texto"] == "PDF do extrato Revolut Business" and not r["cego"]
    ok = _retrato(faturas={"validadas": 6}, movimentos={"total": 20, "despesas": 6},
                  bancos=[{"banco": "X", "por_api": False, "ficheiro": True}])
    assert c.avaliar(ok)["estado"] == "pronto"
    ok["faturas"].update(validadas=0, entregues=6)
    assert c.avaliar(ok)["estado"] == "entregue"


def test_prazo_e_mes_anterior():
    import contabilidade_api as c
    assert c.prazo("2026-11") == date(2026, 12, 10)
    assert c.prazo("2026-12") == date(2027, 1, 10)
    assert c.mes_anterior(date(2027, 1, 3)) == "2026-12"
    assert c.limites("2028-02") == (date(2028, 2, 1), date(2028, 2, 29))


# ===================================================================== API

DSN = os.getenv("POSTGRES_DSN")
precisa_bd = pytest.mark.skipif(not DSN, reason="POSTGRES_DSN nao definido")


@pytest.fixture()
def cliente(monkeypatch):
    import asyncpg
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import contabilidade_api as c
    from services import briefing_db, faturas_db, invoices, movimentos_db
    from workers import drive_sync

    async def limpar():
        conn = await asyncpg.connect(DSN)
        await movimentos_db_ddl(conn)
        await conn.execute("TRUNCATE movimentos_bancarios, extratos_bancarios, faturas CASCADE")
        await conn.close()

    async def movimentos_db_ddl(conn):
        await conn.execute(movimentos_db.DDL)
        await conn.execute(extratos.DDL)

    asyncio.run(limpar())
    raiz = Path(os.environ["FATURAS_DIR"])
    for f in raiz.rglob("*"):
        if f.is_file():
            f.unlink()

    for m in (faturas_db, movimentos_db, briefing_db):
        monkeypatch.setattr(m, "POSTGRES_DSN", DSN, raising=False)
        monkeypatch.setattr(m, "_pool", None, raising=False)
    monkeypatch.setattr(c, "_tabelas_ok", False)
    # Por omissao os testes correm com tudo mensal e num dia fixo; os testes de
    # trimestre repoem a periodicidade verdadeira.
    monkeypatch.setattr(c, "PERIODICIDADE", {})
    monkeypatch.setattr(c, "_hoje", lambda: date(2026, 12, 9))

    caixa = {}

    async def meta_falsa(pdf_bytes, hint_from="", hint_subject=""):
        return dict(caixa['tc'].meta)
    monkeypatch.setattr(invoices, "extract_metadata", meta_falsa)

    async def foto_falsa(dados):
        return dict(caixa['tc'].meta, e_documento_fiscal=True, legivel=True, tipo="fatura", customer_nif="519270592")
    monkeypatch.setattr(drive_sync, "ler_foto", foto_falsa)

    app = FastAPI()
    app.include_router(c.router)
    with TestClient(app) as tc:
        tc.meta = {}
        caixa['tc'] = tc
        yield tc


def _sql(q, *a):
    import asyncpg

    async def f():
        conn = await asyncpg.connect(DSN)
        try:
            return await conn.fetch(q, *a)
        finally:
            await conn.close()
    return asyncio.run(f())


FATURA_TXT = ["FATURA FT 2026/118", "Hostinger International Ltd", "Cliente: OMNAI Consulting Lda",
              "NIF 519270592", "Data 2026-11-05", "Total 120,00 EUR", "IVA 23%"]


@precisa_bd
def test_fluxo_extrato_depois_fatura(cliente):
    # 1. Sem nada: quatro empresas sem dados.
    p = cliente.get("/api/contab/painel?mes=2026-11").json()
    assert [e["empresa"] for e in p["empresas"]] == ["OMNAI", "Sopato", "ENI", "Pessoal"]
    assert {e["empresa"]: e["estado"] for e in p["empresas"]} == {
        "OMNAI": "sem_dados", "Sopato": "sem_dados", "ENI": "sem_dados", "Pessoal": "registo"}
    assert p["prazo"] == "2026-12-10"

    # 2. Extrato da Sopato: 6 linhas, 2 despesas que pedem fatura.
    r = cliente.post("/api/contab/extrato?empresa=Sopato&banco=CCAM%20Mafra&mes=2026-11&nome=nov.csv",
                     content=CSV_DEB_CRED).json()
    assert r["ok"] and r["linhas"] == 6 and r["novas"] == 6 and r["saldos_batem"] is True and r["lido_por"] == "regras"
    assert r["drive"] is False            # sem token do Drive nos testes: falha sem partir o pedido
    s = next(e for e in cliente.get("/api/contab/painel?mes=2026-11").json()["empresas"] if e["empresa"] == "Sopato")
    assert s["estado"] == "em_falta" and s["movimentos"]["sem_fatura"] == 2
    assert s["movimentos"]["sem_fatura_eur"] == pytest.approx(165.30)
    assert [f["tipo"] for f in s["faltas"]] == ["sem_fatura"]      # o extrato ja nao falta
    assert s["bancos"][0]["ficheiro"] and s["bancos"][0]["movimentos"] == 6

    # 3. O mesmo ficheiro outra vez nao duplica; um extrato sobreposto so traz o que e novo.
    assert cliente.post("/api/contab/extrato?empresa=Sopato&banco=CCAM%20Mafra&mes=2026-11&nome=nov.csv",
                        content=CSV_DEB_CRED).json()["repetido"] is True
    mais = CSV_DEB_CRED.replace(b"Saldo final", "25-11-2026;25-11-2026;COMPRA LEROY MERLIN;16,39;;2.000,00\r\nSaldo final".encode("cp1252"))
    r2 = cliente.post("/api/contab/extrato?empresa=Sopato&banco=CCAM%20Mafra&mes=2026-11&nome=nov2.csv",
                      content=mais).json()
    assert r2["linhas"] == 7 and r2["novas"] == 1

    # 4. Fatura da Hostinger carregada em PDF: validada e casada com a transferencia de 120.
    cliente.meta = {"supplier": "Hostinger International", "date": "2026-11-05", "amount": 120.0,
                    "currency": "EUR", "invoice_number": "FT 2026/118"}
    f = cliente.post("/api/contab/fatura?empresa=Sopato&nome=hostinger.pdf&mes=2026-11", content=_pdf(FATURA_TXT)).json()
    assert f["ok"] and f["fatura"]["estado"] == "validada" and f["fatura"]["paga"] is True
    assert f["fatura"]["mes"] == "2026-11" and f["fatura"]["valor"] == 120.0
    assert (Path(os.environ["FATURAS_DIR"]) / f["fatura"]["ficheiro"]).is_file()
    d = cliente.get("/api/contab/detalhe?empresa=Sopato&mes=2026-11").json()
    assert [m["descricao"] for m in d["sem_fatura"]] == ["COMPRA 4521 CONTINENTE MAFRA", "COMPRA LEROY MERLIN"]
    assert d["lista_faturas"][0]["paga"] is True

    # 5. A mesma fatura outra vez e reconhecida.
    assert cliente.post("/api/contab/fatura?empresa=Sopato&nome=outra.pdf", content=_pdf(FATURA_TXT)).json()["repetida"] is True

    # 6. Juntar fatura directamente a um movimento, mesmo com valor diferente (talao parcial).
    mov = next(m for m in d["sem_fatura"] if "CONTINENTE" in m["descricao"])
    cliente.meta = {"supplier": "Continente", "date": "2026-11-03", "amount": 44.0, "currency": "EUR"}
    f2 = cliente.post("/api/contab/fatura?empresa=Sopato&nome=talao.jpg&movimento_id=%s" % mov["id"],
                      content=_jpeg()).json()
    assert f2["origem"] == "foto" and f2["fatura"]["paga"] is True

    # 7. Dispensar a ultima e voltar atras.
    ultimo = cliente.get("/api/contab/detalhe?empresa=Sopato&mes=2026-11").json()["sem_fatura"]
    assert len(ultimo) == 1
    assert cliente.post("/api/contab/movimento/%s/accao?accao=nao_precisa&nota=material%%20obra" % ultimo[0]["id"]).json()["aplicado"]
    s = cliente.get("/api/contab/detalhe?empresa=Sopato&mes=2026-11").json()
    assert s["estado"] == "pronto" and s["dispensadas"][0]["nota"] == "material obra"
    cliente.post("/api/contab/movimento/%s/accao?accao=sem_fatura" % ultimo[0]["id"])
    assert cliente.get("/api/contab/detalhe?empresa=Sopato&mes=2026-11").json()["estado"] == "em_falta"
    cliente.post("/api/contab/movimento/%s/accao?accao=nao_precisa" % ultimo[0]["id"])

    # 8. Entregar: as duas validadas passam a entregues e o mes fica fechado.
    assert cliente.post("/api/contab/entregar?empresa=Sopato&mes=2026-11").json()["entregues"] == 2
    assert cliente.get("/api/contab/detalhe?empresa=Sopato&mes=2026-11").json()["estado"] == "entregue"

    # 9. As outras empresas nao foram tocadas.
    outras = [e for e in cliente.get("/api/contab/painel?mes=2026-11").json()["empresas"] if e["empresa"] != "Sopato"]
    assert {e["estado"] for e in outras} == {"sem_dados", "registo"}


def _jpeg():
    from PIL import Image
    b = io.BytesIO()
    Image.new("RGB", (300, 400), "white").save(b, format="JPEG")
    return b.getvalue()


@precisa_bd
def test_fatura_com_dados_em_falta_fica_por_confirmar(cliente):
    cliente.meta = {"supplier": "Papelaria Central", "date": None, "amount": None}
    f = cliente.post("/api/contab/fatura?empresa=ENI&nome=p.pdf&mes=2026-11", content=_pdf(FATURA_TXT + ["x"])).json()
    fat = f["fatura"]
    assert fat["estado"] == "por_validar" and "confirma" in fat["aviso"] and fat["mes"] == "2026-11"
    j = next(e for e in cliente.get("/api/contab/painel?mes=2026-11").json()["empresas"] if e["empresa"] == "ENI")
    assert [x["tipo"] for x in j["faltas"]][:1] == ["aviso"] and j["faturas"]["por_validar"] == 0
    r = cliente.post("/api/contab/fatura/%s/dados" % fat["id"],
                     json={"fornecedor": "Papelaria Central Lda", "data": "2026-11-14", "valor": "23,50", "validar": True}).json()
    assert r["fatura"]["estado"] == "validada" and r["fatura"]["valor"] == 23.5 and r["fatura"]["aviso"] is None
    assert cliente.post("/api/contab/fatura/%s/dados" % fat["id"], json={"valor": "abc"}).status_code == 400


@precisa_bd
def test_recibo_nao_entra_e_formato_errado_e_recusado(cliente):
    cliente.meta = {"supplier": "Anthropic", "date": "2026-11-02", "amount": 18.0, "currency": "EUR"}
    r = cliente.post("/api/contab/fatura?empresa=OMNAI&nome=r.pdf", content=_pdf(
        ["Receipt", "Receipt number 2291-1123", "Date paid November 2, 2026", "Amount paid 18.00", "Payment method Visa"])).json()
    if r["recibo"]:   # a regra de recibo e do doc_fiscal existente; so se confirma a consequencia
        assert r["fatura"]["estado"] == "ignorada"
    assert cliente.post("/api/contab/fatura?empresa=OMNAI&nome=x.docx", content=b"PK\x03\x04isto nao e pdf").status_code == 415
    assert cliente.post("/api/contab/fatura?empresa=Marte&nome=x.pdf", content=b"%PDF").status_code == 400
    assert cliente.post("/api/contab/fatura?empresa=Previnsa&nome=x.pdf", content=b"%PDF").status_code == 400
    assert cliente.post("/api/contab/extrato?empresa=OMNAI&banco=BCP&mes=2026-13", content=b"x").status_code == 400
    assert cliente.post("/api/contab/fatura?empresa=OMNAI", content=b"").status_code == 413


@precisa_bd
def test_extrato_de_uma_empresa_nao_casa_com_fatura_de_outra(cliente):
    from services import movimentos_db
    _sql("""INSERT INTO faturas (empresa, mes, fornecedor, data_fatura, valor, moeda, ficheiro, estado)
            VALUES ('OMNAI', '2026-11-01', 'Hostinger International', '2026-11-05', 120, 'EUR', 'OMNAI/x.pdf', 'validada')""")
    cliente.post("/api/contab/extrato?empresa=Sopato&banco=CCAM%20Mafra&mes=2026-11&nome=nov.csv", content=CSV_DEB_CRED)
    assert _sql("SELECT count(*) FROM movimentos_bancarios WHERE match_estado='casado'")[0][0] == 0
    # ... mas um movimento Revolut (regra antiga) continua a poder casar com ela
    _sql("""INSERT INTO movimentos_bancarios (fonte, ext_id, tx_id, empresa, data, valor, moeda, descricao, contraparte,
                                             categoria, tipo) VALUES
            ('revolut','r1','r1','OMNAI','2026-11-06',-120,'EUR','Hostinger','Hostinger International','despesa','card_payment')""")
    asyncio.run(_reconciliar(movimentos_db))
    assert _sql("SELECT match_estado FROM movimentos_bancarios WHERE ext_id='r1'")[0][0] == "casado"
    # e quem ja chamava listar() sem empresa continua a ver so a OMNAI
    linhas = asyncio.run(_listar(movimentos_db))
    assert {l["empresa"] for l in linhas} == {"OMNAI"}


async def _reconciliar(m):
    m._pool = None
    return await m.reconciliar(desde=date(2026, 10, 1))


async def _listar(m):
    m._pool = None
    return await m.listar(mes="2026-11")


@precisa_bd
def test_revolut_pdf_guarda_sem_duplicar_movimentos(cliente):
    _sql("""INSERT INTO movimentos_bancarios (fonte, ext_id, tx_id, empresa, data, valor, moeda, descricao, categoria,
                                             match_estado) VALUES
            ('revolut','a','a','OMNAI','2026-11-06',-18,'EUR','Claude','despesa','sem_fatura'),
            ('revolut','b','b','OMNAI','2026-11-07',500,'EUR','Cliente','receita','nao_precisa')""")
    o = next(e for e in cliente.get("/api/contab/painel?mes=2026-11").json()["empresas"] if e["empresa"] == "OMNAI")
    assert [f["texto"] for f in o["faltas"]] == ["1 despesa sem fatura", "PDF do extrato Revolut Business"]
    r = cliente.post("/api/contab/extrato?empresa=OMNAI&banco=Revolut%20Business&mes=2026-11&nome=rev.pdf",
                     content=_pdf(["Revolut statement"])).json()
    assert r["lido_por"] == "api" and r["linhas"] == 0
    assert _sql("SELECT count(*) FROM movimentos_bancarios")[0][0] == 2
    o = next(e for e in cliente.get("/api/contab/painel?mes=2026-11").json()["empresas"] if e["empresa"] == "OMNAI")
    assert [f["texto"] for f in o["faltas"]] == ["1 despesa sem fatura"]


# ------------------------------------------------------- lote (empresa=auto)

def _fichas():
    _sql("""CREATE TABLE IF NOT EXISTS empresa_dados (id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            empresa text, campo text, valor text, ordem int, nota text, actualizado_em timestamptz DEFAULT now())""")
    _sql("TRUNCATE empresa_dados")
    _sql("""INSERT INTO empresa_dados (empresa, campo, valor) VALUES ('OMNAI','NIF / NIPC','519270592'),
            ('Sopato','NIF / NIPC','501085513'), ('Pessoal','NIF','230791611'),
            ('Previnsa','NIF / NIPC português','519462947'), ('JMSoares','NIF / NIPC','503647225')""")


def _auto(cliente, linhas, nome="f.pdf", **meta):
    cliente.meta = meta
    return cliente.post("/api/contab/fatura?empresa=auto&nome=%s&mes=2026-11" % nome, content=_pdf(linhas)).json()


@precisa_bd
def test_lote_entidade_pelo_pagamento_no_banco(cliente):
    _fichas()
    cliente.post("/api/contab/extrato?empresa=Sopato&banco=CCAM%20Mafra&mes=2026-11&nome=nov.csv", content=CSV_DEB_CRED)
    r = _auto(cliente, ["Invoice 118", "Hostinger International Ltd", "Total 120,00 EUR"],
              supplier="Hostinger International", date="2026-11-05", amount=120.0, currency="EUR")
    assert r["fatura"]["empresa"] == "Sopato" and r["fatura"]["paga"] is True and r["fatura"]["estado"] == "validada"
    assert "pagamento de 05/11" in r["porque"] and r["pagamento"]["conta_nome"] == "CCAM Mafra"


@precisa_bd
def test_lote_entidade_pelo_nif_e_fora_da_app(cliente):
    _fichas()
    r = _auto(cliente, ["Fatura FT 1/22", "Fornecedor X Lda NIF 500100200", "Cliente: OMNAI Consulting Lda", "NIF 519270592",
                        "Total 80,00"], supplier="Fornecedor X", date="2026-11-09", amount=80.0)
    assert r["fatura"]["empresa"] == "OMNAI" and r["porque"] == "NIF da OMNAI no documento" and r["fatura"]["paga"] is False
    antes = _sql("SELECT count(*) FROM faturas")[0][0]
    r = _auto(cliente, ["Fatura FT 9", "Cliente: Previnsa Portugal Unipessoal Lda", "NIF 519462947", "Total 10,00"],
              supplier="Y", date="2026-11-09", amount=10.0)
    assert r["fora"] == "Previnsa" and "fatura" not in r
    assert _sql("SELECT count(*) FROM faturas")[0][0] == antes


@precisa_bd
def test_lote_nif_pessoal_pergunta_entre_eni_e_pessoal_e_le_uma_so_vez(cliente, monkeypatch):
    _fichas()
    from services import invoices
    chamadas = []
    original = invoices.extract_metadata

    async def conta(pdf_bytes, hint_from="", hint_subject=""):
        chamadas.append(1)
        return await original(pdf_bytes, hint_from, hint_subject)
    monkeypatch.setattr(invoices, "extract_metadata", conta)
    linhas = ["Fatura FT 77", "Agro Loja Lda", "Cliente: David Sardinha", "NIF 230791611", "Total 61,50"]
    r = _auto(cliente, linhas, supplier="Agro Loja", date="2026-11-11", amount=61.5)
    assert r["precisa_empresa"] is True and r["opcoes"] == ["ENI", "Pessoal"] and r["lido"]["valor"] == 61.5
    assert _sql("SELECT count(*) FROM faturas")[0][0] == 0            # nada gravado enquanto nao se sabe
    f = cliente.post("/api/contab/fatura?empresa=ENI&nome=f.pdf&mes=2026-11", content=_pdf(linhas)).json()
    assert f["fatura"]["empresa"] == "ENI" and f["fatura"]["estado"] == "validada" and len(chamadas) == 1


@precisa_bd
def test_lote_dois_pagamentos_iguais_em_entidades_diferentes_pergunta(cliente):
    _fichas()
    _sql("""INSERT INTO movimentos_bancarios (fonte, ext_id, tx_id, empresa, data, valor, moeda, descricao, contraparte,
                                             categoria, match_estado, tipo) VALUES
            ('extrato','e1','e1','ENI','2026-11-12',-50,'EUR','COMPRA LIDL','LIDL','despesa','sem_fatura','card_payment'),
            ('extrato','p1','p1','Pessoal','2026-11-12',-50,'EUR','COMPRA LIDL','LIDL','despesa','sem_fatura','card_payment')""")
    r = _auto(cliente, ["Fatura simplificada", "LIDL", "Total 50,00"], supplier="Lidl", date="2026-11-12", amount=50.0)
    assert r["precisa_empresa"] is True and r["opcoes"] == ["ENI", "Pessoal"]
    assert _sql("SELECT count(*) FROM movimentos_bancarios WHERE match_estado='casado'")[0][0] == 0


@precisa_bd
def test_lote_nif_manda_quando_contradiz_o_banco_e_sem_pistas_pergunta_tudo(cliente):
    _fichas()
    _sql("""INSERT INTO movimentos_bancarios (fonte, ext_id, tx_id, empresa, data, valor, moeda, descricao, contraparte,
                                             categoria, match_estado, tipo) VALUES
            ('extrato','s1','s1','Sopato','2026-11-12',-33,'EUR','COMPRA STAPLES','STAPLES','despesa','sem_fatura','card_payment')""")
    r = _auto(cliente, ["Fatura FT 5", "Staples", "Cliente OMNAI Consulting", "NIF 519270592", "Total 33,00"],
              supplier="Staples", date="2026-11-12", amount=33.0)
    assert r["fatura"]["empresa"] == "OMNAI" and r["fatura"]["paga"] is False
    assert _sql("SELECT match_estado FROM movimentos_bancarios WHERE ext_id='s1'")[0][0] == "sem_fatura"
    r = _auto(cliente, ["Documento", "Cafe Central", "Total 4,20"], nome="g.pdf", supplier="Cafe Central", date="2026-11-13", amount=4.2)
    assert r["precisa_empresa"] is True and r["opcoes"] == ["OMNAI", "Sopato", "ENI", "Pessoal"]


# ------------------------------------------------------- enviar a contabilidade

def test_mensagem_mime_com_anexos():
    import email
    import contabilidade_envio as e
    bruto = e.montar_mensagem("david@omnai.pt", ["a@x.pt", "b@x.pt"], "OMNAI | Documentação de novembro de 2026",
                              "Boa tarde,\n\nSegue.", [("f1.pdf", b"%PDF-1", "application/pdf"), ("m.csv", b"a;b", "text/csv")])
    m = email.message_from_bytes(bruto, policy=email.policy.default)
    assert m["To"] == "a@x.pt, b@x.pt" and m["From"] == "david@omnai.pt" and "novembro" in m["Subject"]
    assert [p.get_filename() for p in m.iter_attachments()] == ["f1.pdf", "m.csv"]
    assert "Segue." in m.get_body(("plain",)).get_content()
    assert e.enderecos("a@x.pt; b@x.pt") == ["a@x.pt", "b@x.pt"] and e.enderecos("a@x") is None and e.enderecos("") is None
    assert e.destino_por_omissao("OMNAI") == {"para": "geral@eugest.pt", "de": "david.sardinha@omnai.pt"}
    assert e.destino_por_omissao("Sopato") == {"para": "", "de": "sopato.cascais@gmail.com"}
    assert e.destino_por_omissao("ENI") == {"para": "", "de": "david.sardinha@sapo.pt"}
    assert m["Message-ID"].endswith("@omnai.pt>") and m["Date"]


@precisa_bd
def test_enviar_a_contabilidade(cliente, monkeypatch):
    import email
    import contabilidade_envio as e
    _sql("DROP TABLE IF EXISTS contab_envios, contab_destinos")
    monkeypatch.setattr(e, "_ok", False)
    monkeypatch.setattr(e, "contas_gmail", lambda: ["sopato.cascais@gmail.com"])
    monkeypatch.setattr(e, "contas_smtp", lambda: ["david.sardinha@sapo.pt"])
    enviados = []

    def falso(conta, bruto):
        if falso.partir:
            raise RuntimeError("quota")
        enviados.append((conta, email.message_from_bytes(bruto, policy=email.policy.default)))
        return {"id": "msg%d" % len(enviados)}
    falso.partir = False
    monkeypatch.setattr(e, "enviar_gmail", falso)

    cliente.post("/api/contab/extrato?empresa=Sopato&banco=CCAM%20Mafra&mes=2026-11&nome=nov.csv", content=CSV_DEB_CRED)
    cliente.meta = {"supplier": "Hostinger International", "date": "2026-11-05", "amount": 120.0, "currency": "EUR"}
    cliente.post("/api/contab/fatura?empresa=Sopato&nome=h.pdf&mes=2026-11", content=_pdf(FATURA_TXT))

    v = cliente.get("/api/contab/envio?empresa=Sopato&mes=2026-11").json()
    assert v["para"] == "" and v["de"] == "sopato.cascais@gmail.com" and v["faturas"] == 1
    assert v["contas"] == ["sopato.cascais@gmail.com", "david.sardinha@sapo.pt"] and not v["complemento"] and not v["nada_novo"]
    assert [a["tipo"] for a in v["anexos"]] == ["fatura", "extrato", "gerado", "gerado"]
    assert [f["tipo"] for f in v["faltas"]] == ["sem_fatura"] and "1 movimento" in v["corpo"]

    u = "/api/contab/enviar?empresa=Sopato&mes=2026-11"
    corpo = {"para": "contas@gabinete.pt", "de": "sopato.cascais@gmail.com", "assunto": v["assunto"], "corpo": v["corpo"]}
    assert cliente.post(u, json=dict(corpo, para="")).status_code == 400
    assert cliente.post(u, json=dict(corpo, para="nao-e-email")).status_code == 400
    assert cliente.post(u, json=dict(corpo, de="outra@conta.pt")).status_code == 400
    falso.partir = True
    assert cliente.post(u, json=corpo).status_code == 502
    assert _sql("SELECT count(*) FROM faturas WHERE estado='entregue'")[0][0] == 0 and not enviados
    falso.partir = False

    r = cliente.post(u, json=corpo).json()
    assert r["ok"] and r["faturas"] == 1 and r["anexos"] == 4
    conta, m = enviados[0]
    assert conta == "sopato.cascais@gmail.com" and m["To"] == "contas@gabinete.pt"
    nomes = [p.get_filename() for p in m.iter_attachments()]
    assert nomes[0].endswith(".pdf") and nomes[1].startswith("extrato_ccam-mafra_2026-11") and nomes[2:] == [
        "resumo_Sopato_2026-11.txt", "movimentos_Sopato_2026-11.csv"]
    resumo = [p for p in m.iter_attachments() if p.get_filename().startswith("resumo")][0].get_content()
    assert "Hostinger" in resumo and "DESPESAS AINDA SEM FATURA (1)" in resumo and "CONTINENTE" in resumo
    assert _sql("SELECT estado FROM faturas")[0][0] == "entregue"

    # Segundo clique: nada novo, nada sai.
    v = cliente.get("/api/contab/envio?empresa=Sopato&mes=2026-11").json()
    assert v["nada_novo"] and v["para"] == "contas@gabinete.pt" and v["de"] == "sopato.cascais@gmail.com" and len(v["envios"]) == 1
    assert cliente.post(u, json=corpo).status_code == 400 and len(enviados) == 1

    # Entra mais uma fatura: complemento so com ela (o extrato ja foi).
    cliente.meta = {"supplier": "Continente", "date": "2026-11-03", "amount": 45.3, "currency": "EUR"}
    cliente.post("/api/contab/fatura?empresa=Sopato&nome=c.pdf&mes=2026-11", content=_pdf(FATURA_TXT + ["continente"]))
    v = cliente.get("/api/contab/envio?empresa=Sopato&mes=2026-11").json()
    assert v["complemento"] and "(complemento)" in v["assunto"] and [a["tipo"] for a in v["anexos"]] == ["fatura", "gerado", "gerado"]
    assert cliente.post(u, json=dict(corpo, assunto=v["assunto"], corpo=v["corpo"])).json()["faturas"] == 1
    assert len(enviados) == 2 and _sql("SELECT count(*) FROM contab_envios")[0][0] == 2


@precisa_bd
def test_eni_sai_pelo_smtp_do_sapo(cliente, monkeypatch):
    import contabilidade_envio as e
    _sql("DROP TABLE IF EXISTS contab_envios, contab_destinos")
    monkeypatch.setattr(e, "_ok", False)
    monkeypatch.setattr(e, "contas_gmail", lambda: ["sopato.cascais@gmail.com"])
    monkeypatch.setattr(e, "contas_smtp", lambda: ["david.sardinha@sapo.pt"])
    usados = []
    monkeypatch.setattr(e, "enviar_gmail", lambda conta, bruto: usados.append(("gmail", conta)) or {"id": "g"})
    monkeypatch.setattr(e, "enviar_smtp", lambda conta, para, bruto: usados.append(("smtp", conta, tuple(para))) or {"id": "s"})
    cliente.meta = {"supplier": "Agro Loja", "date": "2026-11-11", "amount": 61.5, "currency": "EUR"}
    cliente.post("/api/contab/fatura?empresa=ENI&nome=a.pdf&mes=2026-11", content=_pdf(FATURA_TXT + ["eni"]))
    v = cliente.get("/api/contab/envio?empresa=ENI&mes=2026-11").json()
    assert v["de"] == "david.sardinha@sapo.pt" and v["para"] == ""
    r = cliente.post("/api/contab/enviar?empresa=ENI&mes=2026-11",
                     json={"para": "c@gab.pt, d@gab.pt", "de": v["de"], "assunto": v["assunto"], "corpo": v["corpo"]}).json()
    assert r["ok"] and usados == [("smtp", "david.sardinha@sapo.pt", ("c@gab.pt", "d@gab.pt"))]


@precisa_bd
def test_fatura_vai_para_o_drive_com_os_argumentos_certos(cliente, monkeypatch):
    """Regressao de 09-12: a subpasta ia na posicao do mime_type e o Drive falhava sempre."""
    import sys, types
    chamadas = []

    def upload_bytes(pdf_bytes, filename, company, quarter, mime_type="application/pdf", subpasta=None):
        chamadas.append((filename, company, quarter, mime_type, subpasta))
        return {"id": "x"}
    falso = types.ModuleType("services.drive")
    falso.upload_bytes = upload_bytes
    monkeypatch.setitem(sys.modules, "services.drive", falso)
    import services
    monkeypatch.setattr(services, "drive", falso, raising=False)
    cliente.meta = {"supplier": "Agro Loja", "date": "2026-11-11", "amount": 61.5, "currency": "EUR"}
    r = cliente.post("/api/contab/fatura?empresa=ENI&nome=a.pdf&mes=2026-11", content=_pdf(FATURA_TXT + ["drive"])).json()
    assert r["drive"] is True
    assert chamadas == [(Path(r["fatura"]["ficheiro"]).name, "ENI", "2026-Q4", "application/pdf", None)]


# ------------------------------------------------------- Pessoal: so registo

def test_trimestre_anterior():
    from workers import aviso_efatura_trimestral as w
    assert w.trimestre_anterior(date(2027, 1, 5)) == (2026, 4, date(2026, 10, 1), date(2027, 1, 1))
    assert w.trimestre_anterior(date(2027, 4, 5)) == (2027, 1, date(2027, 1, 1), date(2027, 4, 1))
    assert w.trimestre_anterior(date(2027, 10, 5))[:2] == (2027, 3)


@precisa_bd
def test_pessoal_e_registo_sem_fecho_nem_envio(cliente, monkeypatch):
    cliente.meta = {"supplier": "Farmacia", "date": "2026-11-11", "amount": 12.0, "currency": "EUR"}
    cliente.post("/api/contab/fatura?empresa=Pessoal&nome=f.pdf&mes=2026-11", content=_pdf(FATURA_TXT + ["pessoal"]))
    cliente.post("/api/contab/extrato?empresa=Pessoal&banco=Bankinter&mes=2026-11&nome=b.csv", content=CSV_MONTANTE)
    pz = next(e for e in cliente.get("/api/contab/painel?mes=2026-11").json()["empresas"] if e["empresa"] == "Pessoal")
    assert pz["estado"] == "registo" and pz["registo"] is True and pz["faltas"] == []
    assert pz["faturas"]["validadas"] == 1 and pz["movimentos"]["total"] == 3
    assert cliente.get("/api/contab/envio?empresa=Pessoal&mes=2026-11").status_code == 400
    assert cliente.post("/api/contab/enviar?empresa=Pessoal&mes=2026-11", json={}).status_code == 400
    assert cliente.post("/api/contab/entregar?empresa=Pessoal&mes=2026-11").status_code == 400

    from services import briefing_emit
    from workers import aviso_efatura_trimestral as w
    cartoes = []

    async def falso(**k):
        cartoes.append(k)
        return "chave"
    monkeypatch.setattr(briefing_emit, "emit_briefing", falso)
    from services import faturas_db
    faturas_db._pool = None
    r = asyncio.run(w.run(date(2027, 1, 5)))
    assert r["trimestre"] == 4 and r["faturas"] == 1
    assert cartoes[0]["titulo"] == "Validar e-fatura do 4.º trimestre de 2026 (pessoal)"
    assert cartoes[0]["empresa"] == "Pessoal" and cartoes[0]["chave_parts"] == ("2026", "T4") and "1 fatura pessoal" in cartoes[0]["detalhe"]


# ------------------------------------------------------- periodos (mensal / trimestral)

def test_periodo():
    import contabilidade_api as c
    h = date(2026, 12, 9)
    assert c.PERIODICIDADE == {"OMNAI": "mensal", "Sopato": "trimestral", "ENI": "trimestral"}
    o = c.periodo("OMNAI", "2026-11", h)
    assert (o["chave"], o["rotulo"], o["prazo"], o["a_decorrer"], o["dias_para_prazo"]) == (
        "2026-11", "novembro de 2026", date(2026, 12, 10), False, 1)
    s = c.periodo("Sopato", "2026-11", h)
    assert s["chave"] == "2026-T4" and s["rotulo"] == "4.º trimestre de 2026"
    assert s["meses"] == ["2026-10", "2026-11", "2026-12"] and s["meses_fechados"] == ["2026-10", "2026-11"]
    assert (s["de"], s["ate"], s["prazo"], s["a_decorrer"]) == (date(2026, 10, 1), date(2026, 12, 31), date(2027, 1, 10), True)
    t3 = c.periodo("ENI", "2026-08", h)
    assert (t3["chave"], t3["prazo"], t3["a_decorrer"], t3["meses_fechados"]) == (
        "2026-T3", date(2026, 10, 10), False, ["2026-07", "2026-08", "2026-09"])
    assert c.periodo("Sopato", "2026-12", date(2027, 1, 5))["dias_para_prazo"] == 5


@precisa_bd
def test_sopato_trimestral(cliente, monkeypatch):
    import email
    import contabilidade_api as c
    import contabilidade_envio as e
    monkeypatch.setattr(c, "PERIODICIDADE", {"OMNAI": "mensal", "Sopato": "trimestral", "ENI": "trimestral"})
    _sql("DROP TABLE IF EXISTS contab_envios, contab_destinos")
    monkeypatch.setattr(e, "_ok", False)
    monkeypatch.setattr(e, "contas_gmail", lambda: ["sopato.cascais@gmail.com"])
    monkeypatch.setattr(e, "contas_smtp", lambda: [])
    enviados = []
    monkeypatch.setattr(e, "enviar_gmail", lambda conta, bruto: enviados.append(
        email.message_from_bytes(bruto, policy=email.policy.default)) or {"id": "m"})

    cliente.post("/api/contab/extrato?empresa=Sopato&banco=CCAM%20Mafra&mes=2026-11&nome=nov.csv", content=CSV_DEB_CRED)
    cliente.meta = {"supplier": "Hostinger International", "date": "2026-11-05", "amount": 120.0, "currency": "EUR"}
    cliente.post("/api/contab/fatura?empresa=Sopato&nome=h.pdf", content=_pdf(FATURA_TXT + ["nov"]))
    cliente.meta = {"supplier": "Aguas de Cascais", "date": "2026-10-12", "amount": 38.4, "currency": "EUR"}
    cliente.post("/api/contab/fatura?empresa=Sopato&nome=a.pdf", content=_pdf(FATURA_TXT + ["out"]))

    def sopato(mes="2026-11"):
        return next(x for x in cliente.get("/api/contab/painel?mes=%s" % mes).json()["empresas"] if x["empresa"] == "Sopato")

    # 9 de dezembro: o trimestre ainda decorre; contam as duas faturas (outubro e novembro).
    s = sopato()
    assert s["estado"] == "em_curso" and s["periodo"]["chave"] == "2026-T4" and s["periodo"]["prazo"] == "2027-01-10"
    assert s["faturas"]["validadas"] == 2
    assert [f["texto"] for f in s["faltas"]] == ["1 despesa sem fatura", "extrato CCAM Mafra de outubro"]
    assert sopato("2026-10")["faturas"]["validadas"] == 2          # qualquer mes do trimestre mostra o mesmo periodo
    d = cliente.get("/api/contab/detalhe?empresa=Sopato&mes=2026-12").json()
    assert [f["fornecedor"] for f in d["lista_faturas"]] == ["Aguas de Cascais", "Hostinger International"]
    # A OMNAI continua mensal e novembro ja fechou.
    o = next(x for x in cliente.get("/api/contab/painel?mes=2026-11").json()["empresas"] if x["empresa"] == "OMNAI")
    assert o["periodo"]["chave"] == "2026-11" and o["estado"] == "sem_dados" and o["periodo"]["dias_para_prazo"] == 1

    # Um extrato do trimestre inteiro cobre os meses que faltavam.
    tri = CSV_DEB_CRED.replace(b"Saldo final", "02-12-2026;02-12-2026;COMPRA AKI;10,00;;2.006,39\r\nSaldo final".encode("cp1252"))
    r = cliente.post("/api/contab/extrato?empresa=Sopato&banco=CCAM%20Mafra&mes=2026-10&meses=2026-10,2026-11,2026-12&nome=t4.csv",
                     content=tri).json()
    assert r["novas"] == 1
    assert [f["tipo"] for f in sopato()["faltas"]] == ["sem_fatura"]

    # 5 de janeiro: o trimestre fechou; passa a "em falta" e exige dezembro (ja coberto pelo extrato trimestral).
    monkeypatch.setattr(c, "_hoje", lambda: date(2027, 1, 5))
    s = sopato()
    assert s["estado"] == "em_falta" and s["periodo"]["dias_para_prazo"] == 5 and [f["tipo"] for f in s["faltas"]] == ["sem_fatura"]

    # Envio: um so email com o trimestre.
    v = cliente.get("/api/contab/envio?empresa=Sopato&mes=2026-11").json()
    assert v["rotulo"] == "4.º trimestre de 2026" and v["assunto"] == "Sopato | Documentação do 4.º trimestre de 2026"
    assert v["faturas"] == 2 and [a["tipo"] for a in v["anexos"]] == ["fatura", "fatura", "extrato", "extrato", "gerado", "gerado"]
    assert "documentação do 4.º trimestre de 2026 da Sopato" in v["corpo"]
    r = cliente.post("/api/contab/enviar?empresa=Sopato&mes=2026-12",
                     json={"para": "c@gab.pt", "de": "sopato.cascais@gmail.com", "assunto": v["assunto"], "corpo": v["corpo"]}).json()
    assert r["ok"] and r["faturas"] == 2 and len(enviados) == 1
    assert "resumo_Sopato_2026-T4.txt" in [x.get_filename() for x in enviados[0].iter_attachments()]
    assert _sql("SELECT mes FROM contab_envios")[0][0] == "2026-T4"
    assert _sql("SELECT count(*) FROM faturas WHERE estado='entregue'")[0][0] == 2
    assert cliente.get("/api/contab/envio?empresa=Sopato&mes=2026-10").json()["nada_novo"] is True


# ------------------------------------------------------- alertas que se fecham sozinhos

def test_regras_de_quem_recebe_alertas_do_ciclo():
    from services.responsabilidade_david import is_alerta_relevante as r
    dez, jan = date(2026, 12, 9), date(2027, 1, 9)
    assert r(tipo="deadline_contabilidade", empresa="OMNAI", hoje=dez)
    assert not r(tipo="deadline_contabilidade", empresa="Sopato", hoje=dez)      # trimestral, dezembro nao fecha nada
    assert r(tipo="deadline_contabilidade", empresa="Sopato", hoje=jan)          # janeiro fecha o 4.o trimestre
    assert not r(tipo="fecho_contabilistico", empresa="Pessoal", hoje=jan)       # so registo
    assert not r(tipo="fecho_contabilistico", empresa="Previnsa", hoje=jan)      # fora da app
    assert not r(tipo="extracto_bancario_pend", empresa="ENI", hoje=dez) and r(tipo="extracto_bancario_pend", empresa="ENI", hoje=jan)
    assert r(tipo="recibo_falta", empresa="Sopato", hoje=dez)                    # as rendas continuam mensais
    assert r(tipo="email_actionable", empresa="Previnsa", hoje=dez)              # o resto nao muda


def test_mes_do_cartao_e_decisao():
    from services import alertas_reconciliar as a
    assert a.mes_do_cartao({"metadata": '{"ano": 2026, "mes": 4}'}) == "2026-04"
    assert a.mes_do_cartao({"metadata": {"mes": "2026-09"}}) == "2026-09"
    assert a.mes_do_cartao({"metadata": {}, "titulo": "Fecho 2026-10: 6 despesa(s) Revolut sem fatura"}) == "2026-10"
    assert a.mes_do_cartao({"metadata": None, "titulo": "sem mes"}) is None
    em, sem = ("OMNAI", "Sopato", "ENI", "Pessoal"), ("Pessoal",)
    mensal = {"tipo": "mensal", "meses": ["2026-11"], "rotulo": "novembro de 2026"}
    tri = {"tipo": "trimestral", "meses": ["2026-10", "2026-11", "2026-12"], "rotulo": "4.º trimestre de 2026"}
    aberto = {"estado": "em_falta", "movimentos": {"sem_fatura": 3}, "bancos": []}
    entregue = {"estado": "entregue", "movimentos": {"sem_fatura": 0}, "bancos": []}
    c = lambda tipo, emp, **m: {"tipo": tipo, "empresa": emp, "metadata": m}
    d = a.decidir_pacote
    assert d(c("fecho_contabilistico", "Previnsa"), "2026-11", None, None, em, sem)[0] == "dismissed"
    assert d(c("fecho_contabilistico", "Pessoal"), "2026-11", None, None, em, sem)[0] == "dismissed"
    assert d(c("deadline_contabilidade", "Sopato"), "2026-11", tri, aberto, em, sem) == ("dismissed", "entrega trimestral: este mês não tem fecho")
    assert d(c("deadline_contabilidade", "Sopato"), "2026-12", tri, aberto, em, sem) is None      # dezembro fecha o trimestre
    assert d(c("fecho_pacote", "OMNAI"), "2026-11", mensal, entregue, em, sem) == ("done", "novembro de 2026 entregue à contabilidade")
    assert d(c("fecho_pacote", "OMNAI"), "2026-09", mensal, aberto, em, sem) is None              # por entregar: fica
    assert d(c("deadline_contabilidade", "OMNAI", ok=True), "2026-11", mensal, aberto, em, sem)[0] == "done"
    assert d(c("fecho_sem_fatura", "OMNAI"), "2026-11", mensal, aberto, em, sem) is None
    assert d(c("fecho_sem_fatura", "OMNAI"), "2026-11", mensal, dict(aberto, movimentos={"sem_fatura": 0}), em, sem)[0] == "done"


@precisa_bd
def test_reconciliar_alertas(cliente, monkeypatch):
    import contabilidade_api as c
    from services import alertas_reconciliar as a, faturas_db
    monkeypatch.setattr(c, "PERIODICIDADE", {"OMNAI": "mensal", "Sopato": "trimestral", "ENI": "trimestral"})
    _sql("DROP TABLE IF EXISTS briefing_items")
    _sql("""CREATE TABLE briefing_items (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), chave text UNIQUE, tipo text,
            urgencia text, empresa text, titulo text, detalhe text, link_origem text, status text DEFAULT 'open',
            snooze_until timestamptz, criado_em timestamptz DEFAULT now(), actualizado_em timestamptz DEFAULT now(),
            resolvido_em timestamptz, metadata jsonb)""")
    # OMNAI: novembro entregue, setembro por entregar.
    _sql("""INSERT INTO faturas (empresa, mes, fornecedor, data_fatura, valor, moeda, ficheiro, estado, aviso) VALUES
            ('OMNAI','2026-11-01','Vercel','2026-11-06',20,'USD','OMNAI/v.pdf','entregue',NULL),
            ('OMNAI','2026-09-01','Hostinger','2026-09-08',131.88,'EUR','OMNAI/h.pdf','validada',NULL),
            ('OMNAI','2026-12-01','Novascent','2026-12-02',30,'EUR','OMNAI/n.pdf','validada',NULL),
            ('OMNAI','2026-12-01','Resend','2026-12-03',20,'USD','OMNAI/r.pdf','por_validar','NIF errado')""")
    import contabilidade_envio as env
    _sql("DROP TABLE IF EXISTS contab_envios, contab_destinos")
    for ddl in [x for x in env.DDL.split(";") if x.strip()]:
        _sql(ddl)
    _sql("""INSERT INTO contab_envios (empresa, mes, para, de, assunto, anexos, enviado_em)
            VALUES ('OMNAI','2026-11','geral@eugest.pt','david.sardinha@omnai.pt','x','[]','2026-12-09 11:40+00')""")
    ok_id = _sql("SELECT id FROM faturas WHERE fornecedor='Novascent'")[0][0]
    mau_id = _sql("SELECT id FROM faturas WHERE fornecedor='Resend'")[0][0]
    cartoes = [
        ("a", "deadline_contabilidade", "Sopato", "snoozed", "Deadline contabilidade dia 9 Abril/2026 | Sopato: ATENCAO (2/4)", {"ano": 2026, "mes": 4, "ok": False}),
        ("b", "deadline_contabilidade", "Sopato", "open", "Deadline contabilidade dia 9 Novembro/2026 | Sopato: ATENCAO (2/4)", {"ano": 2026, "mes": 11, "ok": False}),
        ("c", "fecho_pacote", "OMNAI", "open", "Pacote Setembro 2026 OMNAI: 5 facturas, faltam 3 sem factura, SAF-T", {"mes": "2026-09"}),
        ("d", "fecho_pacote", "OMNAI", "open", "Pacote Novembro 2026 OMNAI", {"mes": "2026-11"}),
        ("e", "fecho_contabilistico", "OMNAI", "open", "Fecho Novembro/2026 | OMNAI: ciclo aberto", {"ano": 2026, "mes": 11}),
        ("f", "fecho_contabilistico", "Pessoal", "open", "Fecho Novembro/2026 | Pessoal: ciclo aberto", {"ano": 2026, "mes": 11}),
        ("g", "fecho_contabilistico", "Previnsa", "open", "Fecho Novembro/2026 | Previnsa: ciclo aberto", {"ano": 2026, "mes": 11}),
        ("h", "fatura_destinatario", "OMNAI", "open", "Factura novascent: em nome pessoal", {"fatura_id": str(ok_id)}),
        ("i", "fatura_destinatario", "OMNAI", "open", "Factura resend: NIF errado", {"fatura_id": str(mau_id)}),
        ("j", "recibo_falta", "Sopato", "open", "Emitir recibo Nectaprova | Fraccao Fração D1", {"ano": 2026, "mes": 9, "inquilino_id": "x1"}),
        ("k", "recibo_falta", "Sopato", "open", "Emitir recibo Nectaprova | Fraccao Fração D1", {"ano": 2026, "mes": 10, "inquilino_id": "x1"}),
        ("l", "recibo_falta", "Sopato", "open", "Emitir recibo Nectaprova | Fraccao Fração D1", {"ano": 2026, "mes": 11, "inquilino_id": "x1"}),
        ("m", "recibo_falta", "Sopato", "open", "Emitir recibo Tiago Antunes | Fraccao Fração B", {"ano": 2026, "mes": 11, "inquilino_id": "x2"}),
        ("n", "email_actionable", "Sopato", "open", "RENDA", {"account": "sopato.cascais@gmail.com", "thread_id": "t1"}),
        ("o", "fecho_sem_fatura", "OMNAI", "open", "Fecho 2026-09: 3 despesa(s) Revolut sem fatura", {"mes": "2026-09", "n": 3}),
        ("p", "deadline_contabilidade", "OMNAI", "open", "Deadline contabilidade dia 9 Setembro/2026 | OMNAI: OK (7/5)", {"ano": 2026, "mes": 9, "ok": True}),
    ]
    for k, tipo, emp, st, tit, md in cartoes:
        _sql("INSERT INTO briefing_items (chave, tipo, urgencia, empresa, titulo, status, metadata) VALUES ($1,$2,'P1',$3,$4,$5,$6::jsonb)",
             k, tipo, emp, tit, st, __import__("json").dumps(md))
    faturas_db._pool = None

    def estados():
        return {r[0]: r[1] for r in _sql("SELECT chave, status FROM briefing_items")}

    seco = asyncio.run(a.reconciliar(aplicar=False))
    assert estados()["b"] == "open" and len(seco["fechados"]) == 11        # a seco nao muda nada
    faturas_db._pool = None
    r = asyncio.run(a.reconciliar(aplicar=True))
    e = estados()
    assert (e["a"], e["b"]) == ("dismissed", "dismissed")                  # Sopato e trimestral
    assert (e["c"], e["d"], e["e"]) == ("open", "done", "done")            # setembro por entregar fica; novembro entregue fecha
    assert (e["f"], e["g"]) == ("dismissed", "dismissed")                  # Pessoal e Previnsa nao tem fecho aqui
    assert (e["h"], e["i"]) == ("done", "open")                            # so a fatura que deixou de ter problema
    assert (e["j"], e["k"], e["l"], e["m"]) == ("dismissed", "dismissed", "open", "open")
    assert e["n"] == "open"                                                # emails so com com_email=True
    assert (e["o"], e["p"]) == ("done", "done")                            # sem despesas por documentar; aviso informativo
    tit, md = _sql("SELECT titulo, metadata FROM briefing_items WHERE chave='l'")[0]
    assert tit == "Emitir recibos Nectaprova: setembro, outubro, novembro (3 meses) | Fraccao Fração D1"
    motivo = _sql("SELECT metadata->>'_fechado_auto' FROM briefing_items WHERE chave='d'")[0][0]
    assert motivo == "novembro de 2026 enviado à contabilidade a 09/12"
    assert {f["motivo"] for f in r["fechados"] if f["tipo"] == "deadline_contabilidade" and f["empresa"] == "Sopato"} == {
        "entrega trimestral: este mês não tem fecho"}
    # Segunda passagem: nada de novo, e o cartao agrupado mantem-se.
    faturas_db._pool = None
    assert asyncio.run(a.reconciliar(aplicar=True))["fechados"] == []

    # Emails: fecha o que ja teve resposta.
    monkeypatch.setattr(a, "_respondido", lambda conta, th, mid: "2026-12-04")
    import types, sys
    monkeypatch.setitem(sys.modules, "services.gmail", types.SimpleNamespace(GMAIL_ACCOUNTS={"sopato.cascais@gmail.com": "x"}))
    import services
    monkeypatch.setattr(services, "gmail", sys.modules["services.gmail"], raising=False)
    from services import briefing_db

    async def nada(*x, **k):
        return 0
    monkeypatch.setattr(briefing_db, "sincronizar_email_inbox", nada)
    faturas_db._pool = None
    r = asyncio.run(a.reconciliar(aplicar=True, com_email=True))
    assert estados()["n"] == "done" and r["fechados"][0]["motivo"] == "respondeste nesta conversa a 2026-12-04"

    # Setembro entregue por fora e marcado na app: o cartao do pacote fecha, mesmo com pontas soltas.
    _sql("UPDATE faturas SET estado='entregue', entregue_em='2026-12-09 12:51+00' WHERE empresa='OMNAI' AND mes='2026-09-01'")
    faturas_db._pool = None
    r = asyncio.run(a.reconciliar(aplicar=True))
    assert estados()["c"] == "done"
    assert _sql("SELECT metadata->>'_fechado_auto' FROM briefing_items WHERE chave='c'")[0][0] == \
        "setembro de 2026 enviado à contabilidade a 09/12"


def test_resposta_nos_enviados_do_sapo():
    """Sapo nao tem conversas: conta como respondido o enviado ao remetente, com o mesmo assunto, depois do email."""
    from services import alertas_reconciliar as a
    env = [
        {"to": "Outra <x@y.pt> ", "subject": "Re: David Alves_IUC Out26", "date": "Wed, 28 Oct 2026 10:00:00 +0000"},
        {"to": "Aida Alves <aida.alves@conceito.pt> ", "subject": "Outro assunto", "date": "Wed, 28 Oct 2026 10:00:00 +0000"},
        {"to": "aida.alves@conceito.pt ", "subject": "RE: David Alves_IUC Out26", "date": "Mon, 26 Oct 2026 10:00:00 +0000"},
    ]
    de, assunto, quando = "Aida Alves <aida.alves@conceito.pt>", "David Alves_IUC Out26", "2026-10-27T07:40:00+00:00"
    assert a.enviados_que_respondem(env, de, assunto, quando) is None     # outro destino, outro assunto, ou anterior
    env.append({"to": " ", "subject": "x", "date": "lixo"})
    env.append({"to": "x@y.pt AIDA.ALVES@conceito.pt", "subject": "RE: FW: David  Alves_IUC Out26",
                "date": "Thu, 29 Oct 2026 09:00:00 +0100"})
    assert a.enviados_que_respondem(env, de, assunto, quando) == "2026-10-29"
    assert a.enviados_que_respondem(env, "", assunto, quando) is None
    assert a.enviados_que_respondem(env, de, assunto, None) is None


def test_periodo_enviado_fica_entregue_mesmo_com_pontas_soltas():
    """Enviado a contabilidade e sem faturas a espera: entregue; as pontas ficam listadas."""
    import contabilidade_api as c
    base = {"faturas": {"por_validar": 0, "validadas": 0, "entregues": 8, "com_aviso": 0},
            "movimentos": {"total": 30, "sem_fatura": 3, "sem_fatura_eur": 50.0},
            "bancos": [{"banco": "Revolut Business", "ficheiro": False, "por_api": True, "meses_em_falta": ["2026-09"]}]}
    assert c.avaliar(dict(base))["estado"] == "em_falta"
    r = c.avaliar(dict(base, enviado=True))
    assert r["estado"] == "entregue" and len(r["faltas"]) == 2
    nova = dict(base, enviado=True, faturas=dict(base["faturas"], validadas=1))
    assert c.avaliar(nova)["estado"] == "em_falta"                       # entrou fatura depois do envio
