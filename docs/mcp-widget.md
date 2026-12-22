# Conector do widget (22-12-2026, v2)

Servidor MCP separado em `https://agents.omnai.pt/mcp-widget`, só para o widget do iPhone.
Código em `agents/mcp_widget.py`, testes em `tests/test_mcp_widget.py`.

| Tema | Decisão |
|---|---|
| Leitura | `hoje_resumo`: prioridades do dia ainda abertas, outros cartões a despachar, tarefas abertas e totais |
| Escrita | `concluir_tarefa`, `concluir_cartao` (iguais ao "Feito" da app) e `criar_tarefa` |
| Excluído | Detalhe e metadata dos cartões, bancos e valores. Montantes e IBAN nos títulos passam a `[valor]` e `[IBAN]` (melhor esforço, por expressão regular). Das faturas sai só o número por validar |
| Acesso | OAuth (PKCE S256), com a frase do portão da PWA. Só aceita os endereços de retorno do Claude |
| Validade | Acesso 1 hora, renovação 90 dias a contar do último uso |
| Revogar | Mudar a frase ou a chave em `/secrets/pwa_gate.json`. Revoga todos os acessos, sem reiniciar |
| Sem portão | Responde 503 |

A v2 invalida os acessos dados à v1, que eram só de leitura: é preciso voltar a ligar o conector.

## Limitações

- Os tokens não ficam guardados: não dá para revogar um só, nem detetar uma renovação copiada.
- O limite de tentativas e os códigos usados vivem em memória. Exige um só processo uvicorn, como hoje.

## Publicar

`scripts/widget/remoto.sh` fez a primeira publicação. `scripts/widget/atualizar.sh` passa da v1 à v2.
Ambos confirmam a versão em produção, guardam cópia, verificam e revertem sozinhos em caso de falha.

## Ligar ao Claude

Definições > Conectores > Adicionar conector personalizado, com o nome `App Hoje` e o endereço
`https://agents.omnai.pt/mcp-widget`. O Claude abre a página da app, onde se escreve a frase de acesso.
