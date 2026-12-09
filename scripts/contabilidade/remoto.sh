#!/bin/bash
# Corre NA VPS. Publica o modulo de pacotes contabilisticos com copia de seguranca e reversao automatica.
set -u
A=/opt/omnai-stack/agents; S=bak-contab-20261209; T=/root/contab_20261209.tgz
cd $A || exit 1
echo "-- montagem do codigo:"; docker inspect omnai_agents --format '{{range .Mounts}}{{.Source}} -> {{.Destination}}{{"\n"}}{{end}}' | grep -E "agents|faturas"
docker inspect omnai_agents --format '{{range .Mounts}}{{.Source}}>{{.Destination}} {{end}}' | grep -q "$A>/app " || { echo "ABORTADO: /app nao esta montado a partir de $A"; exit 2; }
if [ -f /opt/omnai-stack/secrets/pwa_gate.json ]; then echo "-- portao PWA: LIGADO"; else
  echo "-- portao PWA: DESLIGADO"
  [ "${FORCAR:-0}" = 1 ] || { echo "ABORTADO: sem portao, o envio de ficheiros ficava aberto a internet"; exit 4; }
fi
if grep -q contabilidade_api main.py; then echo "ja publicado antes: so actualizo ficheiros"; else
  md5sum -c /root/base.md5 || { echo "ABORTADO: a producao mudou desde a copia desta manha"; exit 2; }
fi
[ -f static/home.html.$S ] || md5sum -c /root/base_home.md5 || { echo "ABORTADO: home.html mudou em producao"; exit 2; }
for f in main.py services/movimentos_db.py services/faturas_db.py services/faturas_index.py workers/drive_sync.py static/faturas.html static/home.html config/bancos.json; do [ -f $f.$S ] || cp -p $f $f.$S; done
reverter(){ echo "!! A REVERTER"; for f in main.py services/movimentos_db.py services/faturas_db.py services/faturas_index.py workers/drive_sync.py static/faturas.html static/home.html config/bancos.json; do cp -p $f.$S $f; done
  rm -f contabilidade_api.py contabilidade_envio.py services/extratos.py static/contabilidade.html; docker restart omnai_agents >/dev/null; sleep 8
  curl -s -m 10 http://127.0.0.1:8010/health | head -c 80; echo; exit 3; }
tar xzf $T -C $A || exit 1
grep -q contabilidade_api main.py || cat >> main.py <<'PY'


# 09-12-2026: pacotes contabilisticos por empresa, envio de fatura e de extrato pela app.
from contabilidade_api import router as _contab_router  # noqa: E402
app.include_router(_contab_router)
PY
# As fotografias precisam do Pillow. Estava no requirements.txt mas a imagem nunca foi
# reconstruida: o pip feito a mao perdeu-se quando o container foi recriado.
docker exec omnai_agents python -c "import PIL, pillow_heif" 2>/dev/null || {
  echo "-- a instalar Pillow no container (faltava)"; docker exec omnai_agents pip install -q "pillow>=10.4" "pillow-heif>=0.18" 2>&1 | tail -2; }
docker exec omnai_agents python -c "import PIL, pillow_heif; print('Pillow', PIL.__version__)" || { echo "ABORTADO: Pillow nao instalou"; exit 5; }
docker exec omnai_agents python -c "
import ast
for f in ('main.py','contabilidade_api.py','contabilidade_envio.py','services/extratos.py','services/movimentos_db.py','services/faturas_db.py','services/faturas_index.py','workers/drive_sync.py'): ast.parse(open('/app/'+f).read())
import json, contabilidade_api, services.extratos, workers.drive_sync, services.faturas_index
json.load(open('/app/config/bancos.json'))
print('sintaxe e imports ok')" || reverter
docker restart omnai_agents >/dev/null
for i in $(seq 1 20); do sleep 3; curl -s -m 5 http://127.0.0.1:8010/health | grep -q '"status":"ok"' && break; done
curl -s -m 5 http://127.0.0.1:8010/health | grep -q '"status":"ok"' || reverter
echo "-- health ok; pagina: $(curl -s -o /dev/null -w '%{http_code}' -m 10 http://127.0.0.1:8010/contabilidade)  painel sem sessao: $(curl -s -o /dev/null -w '%{http_code}' -m 10 http://127.0.0.1:8010/api/contab/painel)"
docker exec -i omnai_agents python - <<'PY' || reverter
import asyncio, json
import contabilidade_api as c
async def main():
    r = json.loads((await c.api_painel("2026-11")).body)
    for e in r["empresas"]:
        print(" ", e["empresa"], "|", e["estado"], "|", "; ".join(f["texto"] for f in e["faltas"]),
              "| faturas no pacote:", e["faturas"]["validadas"] + e["faturas"]["entregues"])
    print("  prazo", r["prazo"], "dias", r["dias_para_prazo"])
    from services import movimentos_db
    print("  listar() antigo (so OMNAI):", len(await movimentos_db.listar(mes="2026-11")))
asyncio.run(main())
PY
docker logs --since 2m omnai_agents 2>&1 | grep -iE "error|traceback" | tail -5
echo "-- contas de envio e ambitos dos tokens (so os ambitos):"
docker exec -i omnai_agents python - <<'PY'
import json
from services import gmail
for conta in gmail.GMAIL_ACCOUNTS:
    try:
        t = json.loads(gmail._token_path(conta).read_text())
        print("  ", conta, "|", ", ".join(x.rsplit("/", 1)[-1] for x in (t.get("scopes") or [])))
    except Exception as exc:
        print("  ", conta, "| sem token:", type(exc).__name__)
import contabilidade_envio as e
for emp in ("OMNAI", "Sopato", "ENI", "Pessoal"):
    print("   por omissao", emp, e.destino_por_omissao(emp))
print("   contas de envio:", e.contas_envio())
PY
echo "-- copia no Drive das faturas carregadas hoje (o envio para o Drive falhava por erro meu):"
docker exec -i omnai_agents python - <<'PY'
import asyncio, os
from pathlib import Path
import asyncpg
from services import drive
async def main():
    c = await asyncpg.connect(os.getenv("POSTGRES_DSN") or os.getenv("DATABASE_URL"))
    linhas = await c.fetch("select empresa, periodo, ficheiro from faturas where motivo like 'carregada na app%' or motivo = 'recibo de pagamento, nao e a fatura' and criado_em > now() - interval '1 day'")
    ok = falhou = 0
    for r in linhas:
        f = Path(os.getenv("FATURAS_DIR", "/faturas")) / r["ficheiro"]
        if not f.is_file() or not r["periodo"]:
            continue
        try:
            drive.upload_bytes(f.read_bytes(), f.name, r["empresa"], r["periodo"],
                               subpasta="_recibos" if "/_recibos/" in r["ficheiro"] else None)
            ok += 1
        except Exception as exc:
            falhou += 1; print("   falhou", f.name, type(exc).__name__, str(exc)[:100])
    print("   no Drive:", ok, "| falharam:", falhou)
asyncio.run(main())
PY
echo "PUBLICADO"
