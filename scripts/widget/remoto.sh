#!/bin/bash
# Corre NA VPS. Publica o conector de leitura do widget, com copia de seguranca e reversao automatica.
# Uso: bash remoto.sh <pasta com mcp_widget.py>
set -u
O="$1"; A=/opt/omnai-stack/agents; S=bak-widget-20261222; U=http://127.0.0.1:8010
BASE_MAIN=00ff64c6d33a9864f1778aa0c02dea1f   # main.py sem linhas em branco, no ramo de origem
BASE_GATE=ae909b4472fe92a1062fb4ea71a682ac
NOVO=83eef2ac4e95f7f3d5651cad2528ebfd
cd "$A" || exit 1
cod(){ curl -s -o /dev/null -w '%{http_code}' -m 10 "$@"; }
[ "$(md5sum < "$O/mcp_widget.py" | cut -c1-32)" = "$NOVO" ] || { echo "ABORTADO: mcp_widget.py chegou alterado"; exit 2; }
[ -f /opt/omnai-stack/secrets/pwa_gate.json ] || { echo "ABORTADO: portao desligado"; exit 2; }
[ ! -e mcp_widget.py ] || { echo "ABORTADO: mcp_widget.py ja existe em producao"; exit 2; }
[ "$(tr -d '\r' < main.py | grep -v '^[[:space:]]*$' | md5sum | cut -c1-32)" = "$BASE_MAIN" ] || { echo "ABORTADO: main.py mudou"; exit 2; }
[ "$(tr -d '\r' < pwa_gate.py | md5sum | cut -c1-32)" = "$BASE_GATE" ] || { echo "ABORTADO: pwa_gate.py mudou"; exit 2; }
echo "-- producao igual ao ramo (fora linhas em branco)"
saude(){ for i in $(seq 1 20); do sleep 3; curl -s -m 5 $U/health | grep -q '"status":"ok"' && return 0; done; return 1; }
reverter(){ echo "!! A REVERTER: $1"; cp -p main.py.$S main.py; cp -p pwa_gate.py.$S pwa_gate.py
  mv mcp_widget.py mcp_widget.py.falhou 2>/dev/null; docker logs --tail 20 omnai_agents 2>&1
  docker restart omnai_agents >/dev/null; saude && echo "versao anterior de volta" || echo "ATENCAO: app sem resposta"; exit 3; }
cp -p main.py main.py.$S && cp -p pwa_gate.py pwa_gate.py.$S || exit 1
cp "$O/mcp_widget.py" mcp_widget.py && chmod 644 mcp_widget.py || reverter copia
python3 - <<'PY' || reverter alteracao
def troca(p, a, b):
    s = open(p, encoding="utf-8", newline="").read()
    assert s.count(a) == 1, p
    open(p, "w", encoding="utf-8", newline="").write(s.replace(a, b))
troca("main.py", "app.include_router(_mcp_router)\n", """app.include_router(_mcp_router)
# 22-12-2026: conector so de leitura para o widget do iPhone, em /mcp-widget (OAuth, 1 tool).
from mcp_widget import router as _mcp_widget_router  # noqa: E402
app.include_router(_mcp_widget_router)
""")
troca("pwa_gate.py", '"/static/", "/entrar", "/sair")', '''"/static/", "/entrar", "/sair",
                   # descoberta OAuth do conector do widget (mcp_widget.py); so metadados publicos
                   "/.well-known/oauth-")''')
PY
docker exec omnai_agents python -c "
import ast
for f in ('main.py','pwa_gate.py','mcp_widget.py'): ast.parse(open('/app/'+f, encoding='utf-8').read())
import mcp_widget; print('sintaxe e imports ok')" || reverter imports
docker restart omnai_agents >/dev/null; saude || reverter saude
a=$(cod -X POST -H 'content-type: application/json' -d '{}' $U/mcp-widget); b=$(cod $U/.well-known/oauth-authorization-server)
c=$(cod $U/api/hoje); d=$(cod $U/.well-known/oauth-protected-resource/mcp-widget)
echo "-- widget sem sessao $a | metadados $b $d | api sem sessao $c"
[ "$a $b $d $c" = "401 200 200 401" ] || reverter verificacao
echo "-- dados reais, so contagens:"
docker exec -i omnai_agents python - <<'PY' || reverter dados
import asyncio, json, mcp_widget
d = asyncio.run(mcp_widget.resumo())
print(json.dumps({"totais": d["totais"], "outros_na_app": d["outros_na_app"], "empresas": d["empresas"],
                  "bytes": len(json.dumps(d))}, ensure_ascii=False))
PY
echo PUBLICADO
