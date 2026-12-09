"""Extratos bancarios carregados a mao (09-12-2026).

Ate hoje so a OMNAI tinha movimentos na app, porque so o Revolut tem API. Os
outros bancos (Millennium, CGD) so dao o extrato em ficheiro. Este modulo:

  1. le o ficheiro (CSV, XLSX, HTML disfarcado de XLS, PDF com texto),
  2. transforma-o em linhas de movimento normalizadas,
  3. guarda o original (a contabilidade quer o ficheiro, nao so as linhas),
  4. inscreve as linhas em movimentos_bancarios com fonte='extrato'.

A leitura e toda feita por funcoes puras, testaveis sem base de dados. O PDF
e o unico caso que precisa do modelo: o texto sai do pypdf e o modelo devolve
as linhas; o resultado fica marcado como "lido por IA" e a soma e conferida
contra os saldos quando o extrato os traz.

Nada aqui apaga ou altera um movimento ja decidido: ON CONFLICT DO NOTHING.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import unicodedata
import zipfile
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

FATURAS_ROOT = Path(os.getenv("FATURAS_DIR", "/faturas"))
EXTRATOS_SUB = "_extratos"
MAX_BYTES = 25 * 1024 * 1024

DDL = """
CREATE TABLE IF NOT EXISTS extratos_bancarios (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    empresa       text NOT NULL,
    banco         text NOT NULL,
    mes           text NOT NULL,
    periodo_de    date,
    periodo_ate   date,
    ficheiro      text NOT NULL,
    nome_original text,
    sha256        text NOT NULL,
    formato       text,
    lido_por      text,
    n_linhas      integer NOT NULL DEFAULT 0,
    n_novas       integer NOT NULL DEFAULT 0,
    saldos_batem  boolean,
    nota          text,
    criado_em     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (empresa, banco, mes, sha256)
);
CREATE INDEX IF NOT EXISTS extratos_emp_mes_idx ON extratos_bancarios (empresa, mes);
"""


# ------------------------------------------------------------ normalizacao

def _sem_acentos(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def _chave(s: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", _sem_acentos(str(s or "")).lower()).strip()


RE_DATA = [
    (re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})"), "amd"),
    (re.compile(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})"), "dma"),
    (re.compile(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2})(?!\d)"), "dma2"),
]


def ler_data(v: Any) -> date | None:
    """Datas como os bancos portugueses as escrevem; tambem o numero de serie do Excel."""
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()
    if not s:
        return None
    for rx, ordem in RE_DATA:
        m = rx.match(s)
        if not m:
            continue
        a, b, c = (int(x) for x in m.groups())
        try:
            if ordem == "amd":
                return date(a, b, c)
            if ordem == "dma":
                return date(c, b, a)
            return date(2000 + c, b, a)
        except ValueError:
            return None
    # Numero de serie do Excel (dias desde 1899-12-30). So entre 2000 e 2100.
    if re.fullmatch(r"\d{5}(\.\d+)?", s):
        n = int(float(s))
        if 36526 <= n <= 73050:
            return date(1899, 12, 30) + timedelta(days=n)
    return None


def ler_valor(v: Any) -> Decimal | None:
    """'1.234,56', '-1 234,56 EUR', '(12,00)', '12,00-', '1234.56', '12,00 D'."""
    if v is None:
        return None
    if isinstance(v, (int, float, Decimal)):
        try:
            return Decimal(str(v)).quantize(Decimal("0.01"))
        except InvalidOperation:
            return None
    s = str(v).strip()
    if not s:
        return None
    s = s.replace(" ", " ").replace("−", "-")
    neg = False
    m = re.search(r"\s*([DC])\s*$", s, re.I)
    if m and re.search(r"\d", s):
        neg = m.group(1).upper() == "D"
        s = s[:m.start()]
    s = re.sub(r"(EUR|€|USD|\$|GBP|£)", "", s, flags=re.I).strip()
    if s.startswith("(") and s.endswith(")"):
        neg, s = True, s[1:-1]
    if s.endswith("-"):
        neg, s = True, s[:-1]
    if s.startswith("-"):
        neg, s = True, s[1:]
    if s.startswith("+"):
        s = s[1:]
    s = s.replace(" ", "")
    if not re.fullmatch(r"[\d.,]+", s) or not re.search(r"\d", s):
        return None
    if "," in s and "." in s:
        # O ultimo separador e o decimal.
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        partes = s.split(",")
        if len(partes) == 2 and len(partes[1]) in (1, 2):
            s = partes[0] + "." + partes[1]
        else:
            s = s.replace(",", "")
    elif "." in s:
        partes = s.split(".")
        # "1.234" sem casas decimais e milhar a portuguesa; "12.5" ou "12.50" e decimal.
        if len(partes) > 2 or (len(partes) == 2 and len(partes[1]) == 3 and len(partes[0]) <= 3
                               and partes[0] != "0"):
            s = s.replace(".", "")
    try:
        d = Decimal(s).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None
    return -d if neg else d


# ------------------------------------------------------- ficheiro -> tabela

def _descodificar(dados: bytes) -> str:
    if dados[:3] == b"\xef\xbb\xbf":
        return dados[3:].decode("utf-8", "replace")
    if dados[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return dados.decode("utf-16", "replace")
    try:
        return dados.decode("utf-8")
    except UnicodeDecodeError:
        return dados.decode("cp1252", "replace")


def tabela_de_csv(dados: bytes) -> list[list[str]]:
    texto = _descodificar(dados)
    linhas = [l for l in texto.splitlines() if l.strip()]
    if not linhas:
        return []
    # O separador e o que aparece de forma mais regular nas linhas com dados.
    melhor, melhor_n = ";", 0
    for sep in (";", "\t", ",", "|"):
        contagens = [l.count(sep) for l in linhas[:60]]
        cheias = [c for c in contagens if c >= 2]
        if not cheias:
            continue
        moda = max(set(cheias), key=cheias.count)
        n = cheias.count(moda) * (3 if sep != "," else 1)
        if n > melhor_n:
            melhor, melhor_n = sep, n
    return [[c.strip() for c in linha] for linha in csv.reader(io.StringIO("\n".join(linhas)), delimiter=melhor)]


_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


def _col_indice(ref: str) -> int:
    n = 0
    for ch in re.match(r"[A-Z]+", ref).group(0):
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def tabela_de_xlsx(dados: bytes) -> list[list[str]]:
    """Primeira folha com conteudo, sem dependencias (o container nao tem openpyxl)."""
    z = zipfile.ZipFile(io.BytesIO(dados))
    partilhadas: list[str] = []
    if "xl/sharedStrings.xml" in z.namelist():
        raiz = ET.fromstring(z.read("xl/sharedStrings.xml"))
        for si in raiz.findall("m:si", _NS):
            partilhadas.append("".join(t.text or "" for t in si.iter("{%s}t" % _NS["m"])))
    folhas = sorted(n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
    melhor: list[list[str]] = []
    for nome in folhas:
        raiz = ET.fromstring(z.read(nome))
        tabela: list[list[str]] = []
        for row in raiz.iter("{%s}row" % _NS["m"]):
            linha: list[str] = []
            for c in row.findall("m:c", _NS):
                i = _col_indice(c.get("r", "A1")) if c.get("r") else len(linha)
                while len(linha) <= i:
                    linha.append("")
                tipo = c.get("t")
                v = c.find("m:v", _NS)
                if tipo == "s" and v is not None:
                    linha[i] = partilhadas[int(v.text)] if v.text and int(v.text) < len(partilhadas) else ""
                elif tipo == "inlineStr":
                    linha[i] = "".join(t.text or "" for t in c.iter("{%s}t" % _NS["m"]))
                elif v is not None:
                    linha[i] = v.text or ""
            if any(x.strip() for x in linha):
                tabela.append([x.strip() for x in linha])
        if len(tabela) > len(melhor):
            melhor = tabela
    return melhor


def tabela_de_html(dados: bytes) -> list[list[str]]:
    """Alguns bancos exportam 'XLS' que e uma tabela HTML."""
    from bs4 import BeautifulSoup
    sopa = BeautifulSoup(_descodificar(dados), "html.parser")
    melhor: list[list[str]] = []
    for t in sopa.find_all("table"):
        tab = []
        for tr in t.find_all("tr"):
            cel = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
            if any(cel):
                tab.append(cel)
        if len(tab) > len(melhor):
            melhor = tab
    return melhor


def formato_de(dados: bytes, nome: str = "") -> str:
    cab = dados[:2048].lstrip()
    ext = Path(nome or "").suffix.lower()
    if cab[:4] == b"%PDF":
        return "pdf"
    if cab[:2] == b"PK":
        return "xlsx"
    if cab[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return "xls_antigo"
    if b"<table" in dados[:20000].lower() or cab[:5].lower() in (b"<html", b"<!doc", b"<?xml"):
        return "html"
    if ext in (".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp") or cab[:3] == b"\xff\xd8\xff" \
            or cab[:8] == b"\x89PNG\r\n\x1a\n":
        return "imagem"
    return "csv"


# ------------------------------------------------------- tabela -> linhas

COLUNAS = {
    # ordem = preferencia quando ha varias candidatas
    "data": ["data mov", "data movimento", "data lanc", "data lancamento", "data operacao",
             "data da operacao", "data", "date", "completed date", "started date"],
    "data_valor": ["data valor", "data-valor", "dt valor"],
    "descricao": ["descricao", "descritivo", "designacao", "movimento", "historico",
                  "description", "detalhes", "tipo de movimento", "referencia"],
    "debito": ["debito", "debitos", "saidas", "money out", "paid out"],
    "credito": ["credito", "creditos", "entradas", "money in", "paid in"],
    "montante": ["montante", "valor", "importancia", "amount", "quantia", "movimento eur"],
    "saldo": ["saldo contabilistico", "saldo apos", "saldo disponivel", "saldo", "balance"],
}


def _mapear_cabecalho(linha: list[str]) -> dict[str, int]:
    chaves = [_chave(c) for c in linha]
    mapa: dict[str, int] = {}
    usados: set[int] = set()
    for campo in ("data_valor", "data", "debito", "credito", "saldo", "montante", "descricao"):
        for alvo in COLUNAS[campo]:
            for i, k in enumerate(chaves):
                if i in usados or not k:
                    continue
                if k == alvo or k.startswith(alvo + " ") or (campo != "data" and alvo in k.split()) \
                        or (campo == "data" and k.split()[:1] == ["data"] and "valor" not in k):
                    mapa[campo] = i
                    usados.add(i)
                    break
            if campo in mapa:
                break
    return mapa


def _inferir_sem_cabecalho(tabela: list[list[str]]) -> tuple[int, dict[str, int]] | None:
    """Sem cabecalho reconhecivel: a primeira coluna com datas e a ultima com valores."""
    for i, linha in enumerate(tabela[:60]):
        datas = [j for j, c in enumerate(linha) if ler_data(c) and not re.fullmatch(r"\d{5}(\.\d+)?", c.strip())]
        valores = [j for j, c in enumerate(linha) if j not in datas and ler_valor(c) is not None
                   and re.search(r"[.,]\d{2}\b", c)]
        if datas and valores:
            textos = [j for j, c in enumerate(linha) if j not in datas and j not in valores and len(c) > 3]
            mapa = {"data": datas[0], "montante": valores[0]}
            if len(valores) >= 2:
                mapa["saldo"] = valores[-1]
            if textos:
                mapa["descricao"] = max(textos, key=lambda j: len(linha[j]))
            return i, mapa
    return None


def linhas_de_tabela(tabela: list[list[str]]) -> dict:
    """Devolve {"linhas": [...], "colunas": {...}, "erro": str|None}.

    Cada linha: {"data": date, "descricao": str, "valor": Decimal, "saldo": Decimal|None}.
    """
    inicio, mapa = None, {}
    for i, linha in enumerate(tabela[:60]):
        m = _mapear_cabecalho(linha)
        if "data" in m and ("montante" in m or "debito" in m or "credito" in m):
            inicio, mapa = i + 1, m
            break
    if inicio is None:
        inf = _inferir_sem_cabecalho(tabela)
        if not inf:
            return {"linhas": [], "colunas": {}, "erro": "nao encontrei colunas de data e de valor"}
        inicio, mapa = inf

    def cel(linha: list[str], campo: str) -> str:
        i = mapa.get(campo)
        return linha[i] if i is not None and i < len(linha) else ""

    out = []
    for linha in tabela[inicio:]:
        d = ler_data(cel(linha, "data")) or ler_data(cel(linha, "data_valor"))
        if not d:
            continue
        valor = None
        if "debito" in mapa or "credito" in mapa:
            deb = ler_valor(cel(linha, "debito"))
            cre = ler_valor(cel(linha, "credito"))
            if deb is not None and deb != 0:
                valor = -abs(deb)
            elif cre is not None and cre != 0:
                valor = abs(cre)
        if valor is None and "montante" in mapa:
            valor = ler_valor(cel(linha, "montante"))
        if valor is None or valor == 0:
            continue
        desc = re.sub(r"\s+", " ", cel(linha, "descricao")).strip()
        out.append({"data": d, "descricao": desc[:300], "valor": valor,
                    "saldo": ler_valor(cel(linha, "saldo")) if "saldo" in mapa else None})
    if not out:
        return {"linhas": [], "colunas": mapa, "erro": "encontrei o cabecalho mas nenhuma linha com data e valor"}
    return {"linhas": out, "colunas": mapa, "erro": None}


def saldos_batem(linhas: list[dict]) -> bool | None:
    """True se saldo[i] = saldo[i-1] + valor[i] em (quase) todas as linhas, numa ordem ou na outra.

    None quando o extrato nao traz saldos. E a unica prova barata de que nao se
    perdeu nem inventou uma linha a ler o ficheiro.
    """
    com = [l for l in linhas if l.get("saldo") is not None]
    if len(com) < 3 or len(com) < len(linhas) * 0.8:
        return None

    def falhas(seq: list[dict]) -> int:
        n = 0
        for a, b in zip(seq, seq[1:]):
            if abs((a["saldo"] + b["valor"]) - b["saldo"]) > Decimal("0.01"):
                n += 1
        return n

    f = min(falhas(com), falhas(list(reversed(com))))
    return f == 0


# ------------------------------------------------------------- categorias

_RX_TAXA = re.compile(r"\b(comiss|imposto (do )?selo|imp\.? selo|i\.?s\.? s/|manutencao de conta|"
                      r"despesas? de manut|anuidade|juros devedores|portes|encargos)\b")
_RX_ESTADO = re.compile(r"\b(at |autoridade tributaria|dgci|financas|seg\.? social|seguranca social|igfss|"
                        r"tsu|iva|irc|irs|pagamento ao estado|pag estado|duc|imi|iuc)\b")
_RX_SALARIO = re.compile(r"\b(vencimento|ordenado|salario|remuneracao|subsidio de (ferias|natal))\b")
_RX_INTERNO = re.compile(r"\b(transf(erencia)?\.? (entre contas|interna)|conta poupanca|deposito a prazo|"
                         r"constituicao d\.?p|reforco d\.?p|liquidacao d\.?p)\b")
_RX_TRANSF = re.compile(r"\b(trf|transf|transferencia|sepa|debito direto|dd |pag\.? serv|pagamento de servicos|"
                        r"cobranca|ent\.? \d{5})\b")
_RX_LEVANT = re.compile(r"\b(levantamento|lev\.? (atm|mb)|numerario)\b")


def categorizar(descricao: str, valor: Decimal) -> tuple[str, str, str]:
    """(categoria, match_estado, tipo). Conservador: na duvida e despesa e pede fatura."""
    k = _chave(descricao)
    tipo = "transfer" if _RX_TRANSF.search(k) else "card_payment"
    if _RX_INTERNO.search(k):
        return "interno", "nao_precisa", "transfer"
    if valor > 0:
        return ("juros" if "juro" in k else "receita"), "nao_precisa", tipo
    if _RX_TAXA.search(k):
        return "taxa", "nao_precisa", "fee"
    if _RX_ESTADO.search(k + " "):
        return "estado", "nao_precisa", "transfer"
    if _RX_SALARIO.search(k):
        return "salario", "nao_precisa", "transfer"
    if _RX_LEVANT.search(k):
        return "despesa", "por_casar", "atm"
    return "despesa", "por_casar", tipo


def contraparte_de(descricao: str) -> str | None:
    """O nome util dentro do descritivo do banco ('COMPRA 1234 CONTINENTE MAFRA' -> 'CONTINENTE MAFRA')."""
    s = re.sub(r"\s+", " ", descricao or "").strip()
    s = re.sub(r"^(compra|pagamento|pag\.?|trf\.?|transf\.?|transferencia|dd|debito direto|cobranca|"
               r"sepa|mb way|mbway|pagamento de servicos|pag serv|p/|para|de)\b[\s.:\-/]*", "", s, flags=re.I)
    s = re.sub(r"^(p/|para|de|a favor de)\s+", "", s, flags=re.I)
    s = re.sub(r"^\d{2,}[\s*]*", "", s)            # numero de cartao ou referencia a cabeca
    s = re.sub(r"\b\d{2}[-/]\d{2}([-/]\d{2,4})?\b", "", s)  # datas no meio do descritivo
    s = re.sub(r"\s+", " ", s).strip(" -./*")
    return s[:80] or None


def chaves_unicas(linhas: list[dict], empresa: str, banco: str) -> list[str]:
    """Uma chave estavel por movimento, para o mesmo extrato carregado duas vezes
    (ou dois extratos com dias em comum) nao duplicar linhas.

    Com saldo, a chave e o proprio saldo depois do movimento. Sem saldo, e a
    posicao entre os movimentos iguais do mesmo dia."""
    vistos: dict[str, int] = {}
    out = []
    for l in linhas:
        base = "|".join([empresa, _chave(banco), l["data"].isoformat(), str(l["valor"]),
                         _chave(l["descricao"])])
        if l.get("saldo") is not None:
            base += "|s" + str(l["saldo"])
        else:
            n = vistos.get(base, 0)
            vistos[base] = n + 1
            base += "|#%d" % n
        out.append("ext:" + hashlib.sha1(base.encode("utf-8")).hexdigest())
    return out


# ------------------------------------------------------------------- PDF

SYSTEM_PDF = """Recebes o texto extraido de um extrato bancario portugues em PDF.
Devolve APENAS JSON puro, sem markdown, com esta forma:
{"linhas": [{"data": "AAAA-MM-DD", "descricao": "...", "valor": -12.34, "saldo": 1234.56}]}

Regras:
- Uma entrada por movimento, pela ordem do extrato. Nao inventes nem agregues linhas.
- "data" e a data do movimento (nao a data-valor). O ano vem do cabecalho do extrato quando a linha so traz dia e mes.
- "valor" e negativo para debitos (saidas) e positivo para creditos (entradas), com ponto decimal.
- "saldo" e o saldo depois do movimento, se a linha o mostrar; senao null.
- Ignora saldos iniciais e finais, totais, cabecalhos, rodapes e publicidade.
- Se o texto nao tiver movimentos, devolve {"linhas": []}."""


def texto_de_pdf(dados: bytes, max_paginas: int = 40) -> list[str]:
    from pypdf import PdfReader
    leitor = PdfReader(io.BytesIO(dados))
    paginas = []
    for p in leitor.pages[:max_paginas]:
        try:
            paginas.append(p.extract_text() or "")
        except Exception:
            paginas.append("")
    return paginas


def _json_linhas(txt: str) -> list[dict]:
    s = txt.strip()
    a, b = s.find("{"), s.rfind("}")
    if a == -1 or b <= a:
        return []
    try:
        dados = json.loads(s[a:b + 1])
    except Exception:
        return []
    out = []
    for l in dados.get("linhas") or []:
        d = ler_data(l.get("data"))
        v = ler_valor(l.get("valor"))
        if not d or v is None or v == 0:
            continue
        out.append({"data": d, "descricao": re.sub(r"\s+", " ", str(l.get("descricao") or "")).strip()[:300],
                    "valor": v, "saldo": ler_valor(l.get("saldo"))})
    return out


async def linhas_de_pdf(dados: bytes, gerar=None) -> dict:
    """PDF com texto -> linhas, pelo modelo. `gerar` e injectavel para os testes."""
    paginas = texto_de_pdf(dados)
    if not any(p.strip() for p in paginas):
        return {"linhas": [], "erro": "PDF sem texto (digitalizado); pede ao banco o extrato em CSV ou Excel"}
    if gerar is None:
        from services.llm import generate as gerar  # import tardio: os testes nao tem a chave
    linhas: list[dict] = []
    bloco, blocos = "", []
    for p in paginas:
        if len(bloco) + len(p) > 9000 and bloco:
            blocos.append(bloco)
            bloco = ""
        bloco += p + "\n"
    if bloco.strip():
        blocos.append(bloco)
    cabecalho = paginas[0][:600]
    for i, b in enumerate(blocos):
        prompt = (("Cabecalho do extrato (para o ano e a conta):\n" + cabecalho + "\n\n") if i else "") + \
            "Texto do extrato (parte %d de %d):\n%s" % (i + 1, len(blocos), b)
        try:
            txt = await gerar(system=SYSTEM_PDF, prompt=prompt, max_tokens=8000)
        except Exception as exc:
            return {"linhas": linhas, "erro": "o modelo falhou a ler o PDF: %s" % str(exc)[:120]}
        linhas += _json_linhas(txt)
    if not linhas:
        return {"linhas": [], "erro": "nao encontrei movimentos no PDF"}
    return {"linhas": linhas, "erro": None}


# -------------------------------------------------------------- leitura

async def ler(dados: bytes, nome: str = "", gerar=None) -> dict:
    """Ficheiro -> {"formato", "lido_por", "linhas", "saldos_batem", "erro"}."""
    fmt = formato_de(dados, nome)
    res: dict[str, Any] = {"formato": fmt, "lido_por": None, "linhas": [], "saldos_batem": None, "erro": None}
    try:
        if fmt == "pdf":
            r = await linhas_de_pdf(dados, gerar)
            res.update(linhas=r["linhas"], erro=r["erro"], lido_por="ia")
        elif fmt == "xls_antigo":
            res["erro"] = "Excel antigo (.xls binario) nao e lido; exporta em CSV ou .xlsx"
        elif fmt == "imagem":
            res["erro"] = "fotografia de extrato nao e lida; carrega o PDF, CSV ou Excel do banco"
        else:
            tabela = {"xlsx": tabela_de_xlsx, "html": tabela_de_html, "csv": tabela_de_csv}[fmt](dados)
            r = linhas_de_tabela(tabela)
            res.update(linhas=r["linhas"], erro=r["erro"], lido_por="regras")
    except Exception as exc:
        res["erro"] = "nao consegui ler o ficheiro: %s" % str(exc)[:140]
    if res["linhas"]:
        res["saldos_batem"] = saldos_batem(res["linhas"])
    return res


# ------------------------------------------------------------ gravacao

def _nome_seguro(nome: str) -> str:
    base = re.sub(r"[^\w.\- ]+", "-", _sem_acentos(nome or "extrato")).strip(" .-") or "extrato"
    return base[:90]


def guardar_original(dados: bytes, empresa: str, banco: str, mes: str, nome: str) -> tuple[str, str]:
    """Grava o ficheiro tal como veio. Devolve (caminho relativo, sha256)."""
    sha = hashlib.sha256(dados).hexdigest()
    pasta = FATURAS_ROOT / EXTRATOS_SUB / empresa / mes
    pasta.mkdir(parents=True, exist_ok=True)
    ext = Path(nome or "").suffix.lower() or ".bin"
    destino = pasta / ("extrato_%s_%s_%s%s" % (re.sub(r"[^a-z0-9]+", "-", _chave(banco)).strip("-"),
                                               mes, sha[:8], ext))
    if not destino.exists():
        destino.write_bytes(dados)
    return str(destino.relative_to(FATURAS_ROOT)), sha


async def garantir_tabela(conn) -> None:
    await conn.execute(DDL)


async def inscrever_linhas(conn, linhas: list[dict], empresa: str, banco: str, extrato_id: str | None) -> int:
    """Insere em movimentos_bancarios; devolve quantas eram novas."""
    novas = 0
    for l, ext_id in zip(linhas, chaves_unicas(linhas, empresa, banco)):
        cat, estado, tipo = categorizar(l["descricao"], l["valor"])
        r = await conn.execute(
            """INSERT INTO movimentos_bancarios
                 (fonte, ext_id, tx_id, empresa, conta_id, conta_nome, tipo, estado_tx, data,
                  valor, moeda, descricao, contraparte, categoria, match_estado, raw)
               VALUES ('extrato', $1, $1, $2, $3, $4, $5, 'completed', $6, $7, 'EUR', $8, $9, $10, $11, $12::jsonb)
               ON CONFLICT (ext_id) DO NOTHING""",
            ext_id, empresa, extrato_id, banco, tipo, l["data"], l["valor"], l["descricao"],
            contraparte_de(l["descricao"]), cat, estado,
            json.dumps({"saldo": str(l["saldo"]) if l.get("saldo") is not None else None,
                        "extrato_id": extrato_id}))
        if r.endswith(" 1"):
            novas += 1
    return novas
