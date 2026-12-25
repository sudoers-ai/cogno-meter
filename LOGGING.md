# Logging — convenção desta lib

Esta biblioteca **emite** logs; o **host configura** (handlers, formato, nível,
contexto de tenant). Regras:

1. Use `logging.getLogger(__name__)` no topo do módulo. Nada de handlers,
   formatters, `basicConfig` ou um `get_logger` próprio.
2. Mensagem = só o fato de domínio, em `key=value`, sempre lazy:
   `logger.debug("event=meter total_tokens=%d overage_tokens=%d", t, o)`.
   NÃO coloque tenant_id / timestamp / channel na mensagem — o host injeta
   via contextvars + Filter no root logger (carimbado em todo LogRecord).
3. Níveis:
   - **ERROR**  → nunca aqui; erro fatal vira exceção e propaga (host loga ERROR).
   - **WARNING**→ condição recuperada/tratada (fallback, parse coercion, verify falho).
   - **INFO**   → marco caro e raro; NÃO happy-path por request.
   - **DEBUG**  → trace de fidelidade total (cálculos). DEV-ONLY, jamais ligado
                  em produção multi-tenant. Redija secrets (apikey).
4. Controle de nível é por pacote: `logging.getLogger("cogno_meter").setLevel(...)`.

O host anexa o handler (TenantFilter + JsonFormatter) ao root logger real;
veja `cogno/core/logging.py` no host como referência.

## Notes specific to cogno-meter

The arithmetic is **pure** (data in, `Bill`/cost out): the caller logs the result, and what is logged
here is DEBUG (rate resolution, cost per modality) plus a WARNING when the price book cannot price a
model. The subscription rules log nothing.

What reaches the network logs these, and **an exception is always logged by its class name, never by
its text** — that text is written by somebody else (a remote server, a database driver) and may carry
an address or a credential:

| Event | Level | Fields | Meaning |
| --- | --- | --- | --- |
| `fx_ptax_ok` | INFO | `requested`, `quoted`, `rate` | the day's quote was fetched (once per day) |
| `fx_ptax_error` | WARNING | `day`, `error` | the central bank could not be read |
| `fx_ptax_unavailable` | WARNING | `reason` | the `fx` extra is not installed |
| `fx_lookup_failed` | WARNING | `error` | a store or fetcher raised; the next step answers |
| `fx_rate_refused` | WARNING | `step` | the store or the fetcher answered something that is not a rate; the next step answers |
| `fx_stale_rate` | WARNING | `day`, `rate` | no quote for the day: the last known rate is used |
| `fx_fallback_rate` | WARNING | `day`, `rate` | nothing known: the fixed rate is used |
