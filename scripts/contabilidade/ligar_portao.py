#!/usr/bin/env python3
"""Liga o portao da app (agents.omnai.pt). A frase so e escrita aqui, por ti; nao passa por mais lado nenhum."""
import getpass, json, os, secrets, sys
F = "/opt/omnai-stack/secrets/pwa_gate.json"
if os.path.exists(F):
    sys.exit("O portao ja esta ligado (%s existe). Nao mexi em nada." % F)
a = getpass.getpass("Frase de acesso (minimo 12 caracteres): ").strip()
if len(a) < 12:
    sys.exit("Frase curta de mais. Nao gravei nada.")
if a != getpass.getpass("Repete a frase: ").strip():
    sys.exit("As frases nao coincidem. Nao gravei nada.")
fd = os.open(F, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as f:
    json.dump({"frase": a, "chave": secrets.token_hex(32)}, f, ensure_ascii=False)
print("Portao ligado. A app pede a frase uma vez por dispositivo (90 dias).")
