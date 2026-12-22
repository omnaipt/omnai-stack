# Conector de leitura do widget (22-12-2026)

Servidor MCP separado em `https://agents.omnai.pt/mcp-widget`, só para o widget do iPhone.
Código em `agents/mcp_widget.py`, testes em `tests/test_mcp_widget.py`.

| Tema | Decisão |
|---|---|
| Tools | Uma: `hoje_resumo`, sem argumentos, marcada `readOnlyHint` |
| Conteúdo | Emails por responder, cartões a tratar (lista de tipos permitidos) e tarefas abertas, com contagens por empresa |
| Excluído | Faturas, fechos, recibos e tipos de cartão novos: só contam em `outros_na_app`. Montantes e IBAN nos títulos passam a `[valor]` e `[IBAN]` (melhor esforço, por expressão regular) |
| Acesso | OAuth (PKCE S256), com a frase do portão da PWA. Só aceita os endereços de retorno do Claude |
| Validade | Acesso 1 hora, renovação 90 dias a contar do último uso |
| Revogar | Mudar a frase ou a chave em `/secrets/pwa_gate.json`. Revoga todos os acessos, sem reiniciar |
| Sem portão | Responde 503 |

## Limitações

- Os tokens não ficam guardados: não dá para revogar um só, nem detetar uma renovação copiada.
- O limite de tentativas e os códigos usados vivem em memória. Exige um só processo uvicorn, como hoje.

## Publicar

Copiar `agents/mcp_widget.py`, aplicar as alterações a `agents/main.py` e `agents/pwa_gate.py`
(com cópia dos originais), validar os imports no contentor e reiniciar `omnai_agents`. Sem dependências novas
nem alterações à base de dados. Confirmar depois:

- `GET /health` responde 200
- `POST /mcp-widget` sem sessão responde 401
- `GET /.well-known/oauth-authorization-server` responde 200
- `GET /api/hoje` sem sessão continua a responder 401

Reverter: repor `main.py` e `pwa_gate.py` e reiniciar.

## Ligar ao Claude

Definições > Conectores > Adicionar conector personalizado, com o nome `App Hoje` e o endereço
`https://agents.omnai.pt/mcp-widget`. O Claude abre a página da app, onde se escreve a frase de acesso.
