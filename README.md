# Bot de trading simulado (Alpaca paper)

Experimento educativo, inspirado en un vídeo de YouTube: ¿puede un bot de trading
casero ganar a comprar el índice y no hacer nada? **Opera solo con dinero
simulado** (cuenta *paper* de Alpaca). No es consejo de inversión.

El diario con todas las operaciones y la comparación con SPY está en
[`trader/experimento.md`](trader/experimento.md).

## Cómo funciona

GitHub Actions lo ejecuta cada día de bolsa (`.github/workflows/bot.yml`):

| Hora Nueva York | Qué hace |
|---|---|
| 9:00–9:30 | Escanea el mercado (rupturas del máximo de 20 días, banderas...) |
| 9:45–15:30 | Cada 5 min busca rupturas del rango de apertura. Si una pasa los filtros, compra con stop y objetivo (orden *bracket*) |
| 15:50 | Cancela órdenes pendientes y cierra todo |
| 16:05 | Anota el resultado del día y lo compara con SPY |

Filtros antes de comprar: señal de menos de 10 min, simulación de 10.000
escenarios con resultado medio positivo, precio no alejado de la entrada, y las
reglas de `trader/config.json` (1.000 $ de presupuesto, pérdida máx. 10 $ por
operación y 30 $ por día, 3 operaciones al día, solo al alza, nada abierto por
la noche). Una posición a la vez.

## Protecciones

- La URL de la cuenta real de Alpaca no está en el código; además comprueba que
  la cuenta sea *paper* (número `PA...`).
- **Parada de emergencia:** crea un archivo `trader/STOP` (desde la web de
  GitHub: *Add file → Create new file*). Bórralo para reactivarlo.
- Si encuentra una posición que no abrió él, se detiene y crea `trader/STOP`.
- Las claves van en *Settings → Secrets and variables → Actions*
  (`ALPACA_API_KEY`, `ALPACA_SECRET_KEY`), nunca en el código.

## Ejecutarlo a mano

*Actions → Bot de trading simulado → Run workflow*. Marca «Simulacro» para que
no envíe órdenes.

## Créditos

Los scripts de `skills/` son las skills `trader-*` (escáner, entrada, salida,
time machine, tamaño y riesgo). Usan datos gratuitos de Yahoo Finance y de
Nasdaq Trader.
