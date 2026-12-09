"""Monta static/contabilidade.html a partir do cabecalho e estilos do faturas.html vivo,
e aplica os dois remendos pequenos (faturas.html e main.py). Idempotente."""
import pathlib
import sys

agents = pathlib.Path(sys.argv[1])
aqui = pathlib.Path(__file__).parent

base = (agents / "static" / "faturas.html").read_text(encoding="utf-8")
i, j = base.index("<style>"), base.index("</style>")
head = base[:i].replace("<title>Faturas</title>", "<title>Pacotes</title>")
style = base[i:j] + (aqui / "extra.css").read_text(encoding="utf-8") + "</style>\n"
(agents / "static" / "contabilidade.html").write_text(
    head + style + (aqui / "body.html").read_text(encoding="utf-8"), encoding="utf-8")

p = agents / "static" / "faturas.html"
s = p.read_text(encoding="utf-8")
if "/contabilidade" not in s:
    a = '''      () => { vista = vista === "validar" ? "resumo" : "validar"; carregar(); });'''
    assert s.count(a) == 1, "faturas.html mudou: nao encontro o sitio do botao"
    s = s.replace(a, a + '''\n  add("Pacotes", false, () => location.href = "/contabilidade");''')
    p.write_text(s, encoding="utf-8")

p = agents / "main.py"
s = p.read_text(encoding="utf-8")
if "contabilidade_api" not in s:
    s = s.rstrip("\n") + '''

# 09-12-2026: pacotes contabilisticos por empresa, envio de fatura e de extrato pela app.
from contabilidade_api import router as _contab_router  # noqa: E402
app.include_router(_contab_router)
'''
    p.write_text(s, encoding="utf-8")
print("montado")
