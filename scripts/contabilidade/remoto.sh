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
[ -f services/responsabilidade_david.py.$S ] || md5sum -c /root/base_resp.md5 || { echo "ABORTADO: responsabilidade_david.py mudou em producao"; exit 2; }
[ -f services/responsabilidade_david.py.$S ] || cp -p services/responsabilidade_david.py services/responsabilidade_david.py.$S
for f in main.py services/movimentos_db.py services/faturas_db.py services/faturas_index.py workers/drive_sync.py static/faturas.html static/home.html config/bancos.json; do [ -f $f.$S ] || cp -p $f $f.$S; done
reverter(){ echo "!! A REVERTER"; for f in main.py services/movimentos_db.py services/faturas_db.py services/faturas_index.py workers/drive_sync.py static/faturas.html static/home.html config/bancos.json; do cp -p $f.$S $f; done
  cp -p services/responsabilidade_david.py.$S services/responsabilidade_david.py; rm -f contabilidade_api.py contabilidade_envio.py services/alertas_reconciliar.py services/extratos.py static/contabilidade.html; docker restart omnai_agents >/dev/null; sleep 8
  curl -s -m 10 http://127.0.0.1:8010/health | head -c 80; echo; exit 3; }
tar xzf $T -C $A || exit 1
grep -q contabilidade_api main.py || cat >> main.py <<'PY'


# 09-12-2026: pacotes contabilisticos por empresa, envio de fatura e de extrato pela app.
from contabilidade_api import router as _contab_router  # noqa: E402
app.include_router(_contab_router)
PY
grep -q aviso_efatura_trimestral main.py || cat >> main.py <<'PY'

# 09-12-2026: aviso trimestral para validar o e-fatura pessoal (so cria um cartao no Hoje).
from workers import aviso_efatura_trimestral as _aviso_efatura  # noqa: E402
WORKERS["aviso-efatura-trimestral"] = _aviso_efatura.run
PY
grep -q alertas_reconciliar main.py || cat >> main.py <<'PY'

# 09-12-2026: os workers que criam alertas passam a fechar, logo a seguir, os que ja
# estao feitos (pacote entregue, fatura corrigida, email respondido, entidade sem fecho).
from services import alertas_reconciliar as _alertas  # noqa: E402
for _k in ("alerta-fecho-contabilistico-dia1", "alerta-extractos-bancarios-dia3", "alerta-deadline-contabilidade-dia9",
           "ciclo-fecho-dia1", "ciclo-fecho-dia3", "ciclo-fecho-dia9", "verificacao-recibos-sopato",
           "revolut-sync", "fecho-pacote", "arquivo-faturas", "drive-sync"):
    if _k in WORKERS:
        WORKERS[_k] = _alertas.depois_de(WORKERS[_k])
for _k in ("email-scan", "inbox-sweep-morning", "inbox-sweep-midday", "inbox-sweep-evening"):
    if _k in WORKERS:
        WORKERS[_k] = _alertas.depois_de(WORKERS[_k], com_email=True)
# O briefing da manha limpa primeiro, para nao listar como prioridade o que ja esta feito.
WORKERS["briefing-carlos"] = _alertas.depois_de(WORKERS["briefing-carlos"], com_email=True, antes=True)
PY
SCH=/opt/omnai-stack/schedules/schedules.json
[ -f $SCH.$S ] || cp -p $SCH $SCH.$S
python3 - "$SCH" <<'PY'
import json, sys
p = sys.argv[1]; d = json.load(open(p, encoding="utf-8"))
if not any(x.get("taskId") == "aviso-efatura-trimestral" for x in d):
    d.append({"taskId": "aviso-efatura-trimestral",
              "description": "Aviso trimestral: validar as faturas pessoais no e-fatura (cartao no Hoje; nao entra no Portal)",
              "schedule": "At 09:00 AM, on day 5 of January, April, July and October",
              "cronExpression": "0 9 5 1,4,7,10 *", "timezone": "Europe/Lisbon", "owner": "ana", "enabled": True})
    json.dump(d, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print("-- agendamento aviso-efatura-trimestral acrescentado")
PY
# As fotografias precisam do Pillow. Estava no requirements.txt mas a imagem nunca foi
# reconstruida: o pip feito a mao perdeu-se quando o container foi recriado.
docker exec omnai_agents python -c "import PIL, pillow_heif" 2>/dev/null || {
  echo "-- a instalar Pillow no container (faltava)"; docker exec omnai_agents pip install -q "pillow>=10.4" "pillow-heif>=0.18" 2>&1 | tail -2; }
docker exec omnai_agents python -c "import PIL, pillow_heif; print('Pillow', PIL.__version__)" || { echo "ABORTADO: Pillow nao instalou"; exit 5; }
docker exec omnai_agents python -c "
import ast
for f in ('main.py','contabilidade_api.py','contabilidade_envio.py','services/extratos.py','services/movimentos_db.py','services/faturas_db.py','services/faturas_index.py','workers/drive_sync.py','workers/aviso_efatura_trimestral.py','services/alertas_reconciliar.py','services/responsabilidade_david.py'): ast.parse(open('/app/'+f).read())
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
        print(" ", e["empresa"], "|", e["estado"], "|", e["periodo"]["rotulo"], "ate", e["periodo"]["prazo"], "|", "; ".join(f["texto"] for f in e["faltas"]),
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
echo "-- alertas: o que fecha sozinho (ja aplicado, com emails):"
docker exec -i omnai_agents python - <<'PY'
import asyncio, sys
sys.stdout.reconfigure(encoding="utf-8")
from services import alertas_reconciliar as a
async def main():
    r = await a.reconciliar(aplicar=True, com_email=True)
    for f in r["fechados"]:
        print("   %-9s %-22s %-8s %s  <- %s" % (f["estado"], f["tipo"], f["empresa"], f["titulo"][:70], f["motivo"]))
    print("   vistos:", r["abertos_vistos"], "| fechados:", len(r["fechados"]))
    from services import faturas_db
    pool = await faturas_db._get_pool()
    async with pool.acquire() as c:
        print("   ficam abertos:")
        for x in await c.fetch("select tipo, empresa, urgencia, criado_em::date d, left(titulo,95) t from briefing_items where status in ('open','snoozed') order by tipo, criado_em"):
            print("     ", " | ".join(str(v) for v in x))
asyncio.run(main())
PY
echo "-- aviso trimestral do e-fatura:"
docker exec -i omnai_agents python - <<'PY'
import json
from datetime import datetime
from zoneinfo import ZoneInfo
from services import scheduler
d = json.load(open("/app/schedules/schedules.json", encoding="utf-8"))
e = next(x for x in d if x["taskId"] == "aviso-efatura-trimestral")
t = scheduler._parse_cron(e["cronExpression"], e["timezone"])
print("   proxima execucao:", t.get_next_fire_time(None, datetime.now(ZoneInfo("Europe/Lisbon"))))
import urllib.request
h = json.load(urllib.request.urlopen("http://127.0.0.1:8000/health", timeout=10))
print("   worker registado:", "aviso-efatura-trimestral" in h.get("workers_implemented", []), "| agendamentos carregados:", h.get("schedules_loaded"))
PY
echo "PUBLICADO"
