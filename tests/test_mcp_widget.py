"""Testes do conector de leitura do widget (agents/mcp_widget.py). Dados ficticios."""
import asyncio
import base64
import hashlib
import json
import sys
import types
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agents"))
import mcp_widget as w  # noqa: E402
import pwa_gate  # noqa: E402

AGORA = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)
CB = w.REDIRECTS[0]
VERIF = "v" * 50
DESAFIO = base64.urlsafe_b64encode(hashlib.sha256(VERIF.encode()).digest()).rstrip(b"=").decode()
PEDIDO = {"response_type": "code", "client_id": w.CLIENT_ID, "redirect_uri": CB,
          "code_challenge": DESAFIO, "code_challenge_method": "S256", "state": "e&1",
          "resource": w.RECURSO}


def cartao(i, tipo, **k):
    return {"id": i, "tipo": tipo, "urgencia": "P2", "empresa": "OMNAI", "titulo": f"T{i}",
            "link_origem": None, "espera_desde": AGORA - timedelta(days=3), "prazo": None,
            "detalhe": "SEGREDO", "metadata": '{"valor_base": 99}', **k}


FILA = [
    cartao(1, "email_actionable", urgencia="P0", link_origem="https://mail.google.com/mail/u/#all/x"),
    cartao(2, "email_actionable", empresa="Previnsa", link_origem="https://exemplo.pt/x"),
    cartao(3, "concurso_novo", empresa="JMSoares", prazo=date(2026, 12, 30)),
    cartao(4, "email_fatura_pendente"), cartao(5, "fecho_pacote"), cartao(6, "tipo_do_futuro"),
]
TAREFAS = [
    {"id": 7, "titulo": "Pagar 1.250,50 € ao fornecedor", "empresa": "Sopato", "prioridade": "P1",
     "prazo": date(2026, 12, 20)},
    {"id": 8, "titulo": "Ligar", "empresa": None, "prioridade": "P2", "prazo": None},
]


@pytest.fixture
def c(tmp_path, monkeypatch):
    f = tmp_path / "pwa_gate.json"
    f.write_text(json.dumps({"frase": "frase de teste", "chave": "ab" * 32}))
    monkeypatch.setattr(pwa_gate, "CONFIG_FILE", f)
    w._falhas.clear()
    w._codigos_usados.clear()

    async def fila(limit=60):
        return FILA

    async def tarefas(limit=300):
        return TAREFAS
    pk = types.ModuleType("services")
    pk.briefing_db = types.SimpleNamespace(list_hoje=fila)
    pk.fazer_db = types.SimpleNamespace(listar=tarefas)
    monkeypatch.setitem(sys.modules, "services", pk)
    app = FastAPI()
    app.include_router(w.router)
    pwa_gate.install(app)
    cli = TestClient(app, base_url="https://agents.omnai.pt", follow_redirects=False)
    cli.ficheiro = f
    return cli


def codigo(c):
    r = c.post("/mcp-widget/oauth/autorizar", data={**PEDIDO, "frase": "frase de teste"})
    assert r.status_code == 303 and r.headers["location"].startswith(CB + "?")
    q = parse_qs(urlsplit(r.headers["location"]).query)
    assert q["state"] == ["e&1"]
    return q["code"][0]


def trocar(c, cod, **k):
    return c.post("/mcp-widget/oauth/token", data={
        "grant_type": "authorization_code", "client_id": w.CLIENT_ID, "code": cod,
        "redirect_uri": CB, "code_verifier": VERIF, **k})


def chamar(c, tok, metodo, params=None):
    return c.post("/mcp-widget", headers={"Authorization": f"Bearer {tok}"},
                  json={"jsonrpc": "2.0", "id": 1, "method": metodo, "params": params or {}})


def test_descoberta_a_partir_do_401(c):
    r = c.post("/mcp-widget", json={})
    assert r.status_code == 401
    url = r.headers["www-authenticate"].split('resource_metadata="')[1].split('"')[0]
    m = c.get(url).json()
    assert m["resource"] == w.RECURSO
    s = c.get(m["authorization_servers"][0] + "/.well-known/oauth-authorization-server").json()
    r = c.post(s["registration_endpoint"], json={"redirect_uris": [CB]})
    assert r.status_code == 201 and r.json()["client_id"] == w.CLIENT_ID


def test_so_o_claude_se_regista(c):
    for corpo in ({"redirect_uris": ["https://mau.example/cb"]}, {"redirect_uris": []}, {}, []):
        assert c.post("/mcp-widget/oauth/registar", json=corpo).status_code == 400


def test_fluxo_completo_e_renovacao(c):
    t = trocar(c, codigo(c)).json()
    assert chamar(c, t["access_token"], "initialize").json()["result"]["serverInfo"]
    r = c.post("/mcp-widget/oauth/token", data={"grant_type": "refresh_token",
               "client_id": w.CLIENT_ID, "refresh_token": t["refresh_token"]})
    assert chamar(c, r.json()["access_token"], "ping").status_code == 200
    # um token de renovacao nao serve de acesso, nem o contrario
    assert chamar(c, t["refresh_token"], "ping").status_code == 401


def test_codigo_uma_so_vez_e_com_pkce(c):
    cod = codigo(c)
    assert trocar(c, cod, code_verifier="x" * 50).status_code == 400
    assert trocar(c, cod, redirect_uri=w.REDIRECTS[1]).status_code == 400
    assert trocar(c, cod).status_code == 200
    assert trocar(c, cod).status_code == 400


def test_pedidos_maus_nao_redirecionam(c):
    for mau in ({"redirect_uri": "https://mau.example/cb"}, {"client_id": "x"},
                {"code_challenge_method": "plain"}, {"code_challenge": ""},
                {"resource": "https://agents.omnai.pt/mcp"}):
        r = c.get("/mcp-widget/oauth/autorizar", params={**PEDIDO, **mau})
        assert r.status_code == 400 and "location" not in r.headers


def test_formulario_escapa_e_nao_abre_em_moldura(c):
    r = c.get("/mcp-widget/oauth/autorizar", params={**PEDIDO, "state": '"><script>'})
    assert r.status_code == 200 and "<script>" not in r.text
    assert r.headers["x-frame-options"] == "DENY"


def test_limite_de_tentativas_por_endereco(c):
    def tentar(frase, ip):
        return c.post("/mcp-widget/oauth/autorizar", data={**PEDIDO, "frase": frase},
                      headers={"X-Forwarded-For": f"9.9.9.9, {ip}"}).status_code
    assert [tentar("errada", "1.1.1.1") for _ in range(5)] == [401] * 5
    assert tentar("frase de teste", "1.1.1.1") == 429
    assert tentar("frase de teste", "2.2.2.2") == 303


def test_mudar_a_frase_revoga(c):
    t = trocar(c, codigo(c)).json()["access_token"]
    c.ficheiro.write_text(json.dumps({"frase": "outra", "chave": "ab" * 32}))
    assert chamar(c, t, "ping").status_code == 401


def test_expira_e_nao_se_falsifica(c, monkeypatch):
    t = trocar(c, codigo(c)).json()["access_token"]
    corpo, mac = t.split(".")
    for mau in (corpo + "." + "A" * len(mac), "a.b", "é.b", "", corpo):
        assert w._ler("acesso", mau) is None
    real = w.time.time
    monkeypatch.setattr(w.time, "time", lambda: real() + w.VALIDADE_ACESSO + 5)
    assert w._ler("acesso", t) is None


def test_sem_portao_falha_fechado(c):
    c.ficheiro.unlink()
    assert c.post("/mcp-widget", json={}).status_code == 503
    assert c.get("/mcp-widget/oauth/autorizar", params=PEDIDO).status_code == 503
    assert trocar(c, "a.b").status_code == 503


def test_uma_tool_so_de_leitura(c):
    t = trocar(c, codigo(c)).json()["access_token"]
    tools = chamar(c, t, "tools/list").json()["result"]["tools"]
    assert [x["name"] for x in tools] == ["hoje_resumo"]
    assert tools[0]["annotations"]["readOnlyHint"] is True
    assert "error" in chamar(c, t, "tools/call", {"name": "fatura_accao"}).json()
    r = chamar(c, t, "tools/call", {"name": "hoje_resumo", "arguments": {}}).json()["result"]
    assert json.loads(r["content"][0]["text"]) == r["structuredContent"]


def test_conteudo(c):
    d = asyncio.run(w.resumo(AGORA))
    assert d["totais"] == {"responder": 2, "tratar": 1, "fazer": 2}
    assert d["outros_na_app"] == 3
    assert d["responder"][0]["link"].startswith("https://mail.google.com/")
    assert d["responder"][1]["link"] == w.BASE + "/hoje"
    assert d["responder"][0]["dias_espera"] == 3 and d["responder"][0]["urgente"]
    assert d["fazer"][0]["atrasada"] and not d["fazer"][1]["atrasada"]
    assert d["fazer"][0]["titulo"] == "Pagar [valor] ao fornecedor"
    assert {e["empresa"] for e in d["empresas"]} == {"OMNAI", "Previnsa", "JMSoares", "Sopato", "Sem empresa"}
    assert "SEGREDO" not in json.dumps(d) and "valor_base" not in json.dumps(d)


@pytest.mark.parametrize("antes,depois", [
    ("Proposta de €12 500 aceite", "Proposta de [valor] aceite"),
    ("Orçamento 45 mil euros", "Orçamento [valor]"),
    ("EUR 300", "[valor]"),
    ("IBAN PT50 0000 0000 0000 0000 0000 0", "IBAN [IBAN]"),
    ("Reunião dia 23 às 10h30, sala 4", "Reunião dia 23 às 10h30, sala 4"),
    ("Contrato 2026/114 para 3 moradias", "Contrato 2026/114 para 3 moradias"),
])
def test_montantes_fora(antes, depois):
    assert w._limpar(antes) == depois


def test_erro_da_base_nao_revela_detalhe(c):
    async def rebenta(limit=60):
        raise RuntimeError("postgresql://user:pass@host")
    sys.modules["services"].briefing_db.list_hoje = rebenta
    t = trocar(c, codigo(c)).json()["access_token"]
    r = chamar(c, t, "tools/call", {"name": "hoje_resumo"})
    assert r.json()["result"]["isError"] and "postgresql" not in r.text


def test_notificacao_lote_e_get(c):
    t = trocar(c, codigo(c)).json()["access_token"]
    h = {"Authorization": f"Bearer {t}"}
    assert c.post("/mcp-widget", headers=h, json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
    r = c.post("/mcp-widget", headers=h, json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"},
                                               {"jsonrpc": "2.0", "method": "x"}])
    assert len(r.json()) == 1
    assert c.post("/mcp-widget", headers=h, content=b"{").status_code == 400
    assert c.get("/mcp-widget").status_code == 405


def test_portao_continua_a_fechar_o_resto(c):
    assert c.get("/api/hoje").status_code == 401
    assert c.get("/.well-known/outra-coisa").status_code == 303
