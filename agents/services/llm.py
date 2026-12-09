"""Wrapper fino da API da Anthropic."""
from __future__ import annotations

import os
import time
from typing import Optional

import structlog
from anthropic import AsyncAnthropic

log = structlog.get_logger()

_client: Optional[AsyncAnthropic] = None
MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6")
# 16-10-2026: modelo barato para classificar emails e extrair metadados.
MODEL_RAPIDO = os.getenv("ANTHROPIC_MODEL_RAPIDO", "claude-haiku-5-5")

_ultimo_ok = 0.0


def _get_client() -> AsyncAnthropic:
    global _client
    if _client is None:
        api_key = os.getenv("ANTHROPIC_API_KEY", "")
        if not api_key:
            raise RuntimeError("ANTHROPIC_API_KEY nao definido")
        _client = AsyncAnthropic(api_key=api_key)
    return _client


async def avisar_erro(exc: Exception) -> None:
    """16-10-2026: sem saldo, os agentes falhavam em silencio (o classificador
    devolvia keep e o job dizia ok). Passa a haver cartao P0, um so por area."""
    if "credit balance" not in str(exc).lower():
        return
    try:
        from services.avarias import reportar
        await reportar(
            area="anthropic:saldo",
            titulo="Anthropic sem saldo: agentes parados",
            detalhe=("A API da Anthropic recusou um pedido por falta de credito. "
                     "Enquanto isto durar, o classificador deixa os emails na caixa "
                     "sem classificar, o briefing sai sem resumo e o Ask da Palaestra "
                     "falha.\n\nCarregar creditos na consola, Plans & Billing.\n\n"
                     "Erro: %s" % str(exc)[:300]),
            urgencia="P0",
        )
    except Exception as e2:
        log.warning("llm.avaria_saldo_falhou", err=str(e2))


async def avisar_ok() -> None:
    global _ultimo_ok
    if time.time() - _ultimo_ok < 600:
        return
    _ultimo_ok = time.time()
    try:
        from services.avarias import resolvida
        await resolvida("anthropic:saldo")
    except Exception:
        pass


async def generate(
    system: str,
    prompt: str,
    max_tokens: int = 2048,
    model: str | None = None,
    effort: str | None = None,
) -> str:
    modelo = model or MODEL
    try:
        if effort or modelo.startswith("claude-haiku-5"):
            # 16-10-2026: o SDK instalado (0.39) nao conhece output_config nem
            # blocos de thinking. Pedido em bruto e leitura do JSON a mao.
            kwargs = dict(model=modelo, max_tokens=max_tokens, system=system,
                          messages=[{"role": "user", "content": prompt}])
            if effort:
                kwargs["extra_body"] = {"output_config": {"effort": effort}}
            raw = await _get_client().messages.with_raw_response.create(**kwargs)
            data = raw.http_response.json()
            texto = "\n".join(b.get("text", "") for b in data.get("content", [])
                              if b.get("type") == "text" and isinstance(b.get("text"), str)).strip()
        else:
            msg = await _get_client().messages.create(
                model=modelo,
                max_tokens=max_tokens,
                system=system,
                messages=[{"role": "user", "content": prompt}],
            )
            # 31-07-2026: alguns blocos tem o atributo text mas a None, e o join
            # rebentava com "expected str instance, NoneType found".
            parts = [b.text for b in msg.content
                     if isinstance(getattr(b, "text", None), str)]
            texto = "\n".join(parts).strip()
    except Exception as exc:
        await avisar_erro(exc)
        raise
    await avisar_ok()
    return texto
