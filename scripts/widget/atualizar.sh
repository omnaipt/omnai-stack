#!/bin/bash
# Corre NA VPS. Atualiza so o mcp_widget.py para a v2, com copia de seguranca e reversao automatica.
set -u
O="$1"; A=/opt/omnai-stack/agents; S=bak-widget-v1; U=http://127.0.0.1:8010
ANTERIOR=83eef2ac4e95f7f3d5651cad2528ebfd
NOVO=823cc860d5c1c0d749e83b52c18b50a5
cd "$A" || exit 1
soma(){ md5sum < "$1" | cut -c1-32; }
cod(){ curl -s -o /dev/null -w '%{http_code}' -m 10 "$@"; }
[ "$(soma "$O/mcp_widget.py")" = "$NOVO" ] || { echo "ABORTADO: ficheiro chegou alterado"; exit 2; }
[ "$(soma mcp_widget.py)" = "$ANTERIOR" ] || { echo "ABORTADO: mcp_widget.py mudou em producao"; exit 2; }
saude(){ for i in $(seq 1 20); do sleep 3; curl -s -m 5 $U/health | grep -q '"status":"ok"' && return 0; done; return 1; }
reverter(){ echo "!! A REVERTER: $1"; cp -p mcp_widget.py.$S mcp_widget.py; docker logs --tail 20 omnai_agents 2>&1
  docker restart omnai_agents >/dev/null; saude && echo "versao anterior de volta" || echo "ATENCAO: app sem resposta"; exit 3; }
cp -p mcp_widget.py mcp_widget.py.$S || exit 1
cp "$O/mcp_widget.py" mcp_widget.py && chmod 644 mcp_widget.py || reverter copia
docker exec omnai_agents python -c "import mcp_widget; print('imports ok', len(mcp_widget.TOOLS), 'tools')" || reverter imports
docker restart omnai_agents >/dev/null; saude || reverter saude
r="$(cod -X POST -H 'content-type: application/json' -d '{}' $U/mcp-widget) $(cod $U/.well-known/oauth-authorization-server) $(cod $U/api/hoje)"
echo "-- widget sem sessao, metadados, api sem sessao: $r"; [ "$r" = "401 200 401" ] || reverter verificacao
echo "-- dados reais, so contagens (nenhuma escrita):"
docker exec -i omnai_agents python - <<'PY' || reverter dados
import asyncio, json, mcp_widget
d = asyncio.run(mcp_widget.resumo())
print(json.dumps({"totais": d["totais"], "prioridades": len(d["prioridades"]), "outros": len(d["despachar"]),
                  "bytes": len(json.dumps(d))}))
PY
echo ATUALIZADO
