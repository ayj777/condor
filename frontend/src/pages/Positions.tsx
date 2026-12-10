import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Layers, RefreshCw } from "lucide-react";
import { useState } from "react";

import { NoServerCard } from "@/components/NoServerCard";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import { useServer } from "@/hooks/useServer";
import {
  api,
  type AccountSummary,
  type ClosePositionResult,
  type OpenPosition,
} from "@/lib/api";

/**
 * Every open position on the selected server.
 *
 * A perpetual row is the exchange book. A spot row is a non-quote holding.
 * Close is a real order: a sell for a long or a spot holding, a buy for a
 * short. Nothing is sent until the confirmation step.
 */

const TH =
  "px-3 py-2.5 text-left text-[11px] font-medium uppercase tracking-wider text-[var(--color-text-muted)]";
const THR = `${TH} text-right`;
const TD = "px-3 py-2.5";
const TDR = `${TD} text-right font-mono tabular-nums`;

function stepDecimals(step: number): number {
  if (!(step > 0) || !Number.isFinite(step)) return 8;
  const text = step.toExponential();
  const exp = Number(text.split("e")[1] || 0);
  if (exp < 0) return Math.min(8, -exp);
  const plain = step.toString();
  const dot = plain.indexOf(".");
  return dot === -1 ? 0 : Math.min(8, plain.length - dot - 1);
}

function floorToStep(amount: number, step: number): number {
  if (!(amount > 0)) return 0;
  if (!(step > 0)) return amount;
  return Math.floor(amount / step + 1e-9) * step;
}

function roundToStep(amount: number, step: number): number {
  if (!(amount > 0)) return 0;
  if (!(step > 0)) return amount;
  return Math.round(amount / step) * step;
}

function formatIn(amount: number, step: number): string {
  if (!(amount > 0)) return "0";
  const places = step > 0 ? stepDecimals(step) : 8;
  return amount.toFixed(places).replace(/\.?0+$/, "") || "0";
}

function formatCell(value: number | null | undefined, unit = ""): string {
  if (value == null || !Number.isFinite(value)) return "n/a";
  const abs = Math.abs(value);
  const text =
    abs >= 1000
      ? value.toLocaleString("en-US", { maximumFractionDigits: 2 })
      : abs >= 1
        ? value.toLocaleString("en-US", { maximumFractionDigits: 4 })
        : value.toPrecision(4);
  return unit ? `${text} ${unit}` : text;
}

function onStep(amount: number, step: number): boolean {
  if (!(step > 0)) return true;
  const steps = amount / step;
  return Math.abs(steps - Math.round(steps)) <= 1e-6;
}

function closeSide(row: OpenPosition): "SELL" | "BUY" {
  return row.kind === "perpetual" && row.side === "SHORT" ? "BUY" : "SELL";
}

function closeVerb(row: OpenPosition): string {
  return closeSide(row) === "BUY" ? "Buy" : "Sell";
}

function closeProblem(
  row: OpenPosition,
  amount: number,
  price: number,
  orderType: "LIMIT" | "MARKET",
): string | null {
  if (!Number.isFinite(amount) || amount <= 0) return "Size must be greater than 0.";
  if (row.closable <= 0) return "None of this position is available to close.";
  const slack = Math.max(1e-8, Math.abs(row.closable) * 1e-9);
  if (amount > row.closable + slack) return "Size is larger than the open position.";
  if (!onStep(Math.min(amount, row.closable), row.amount_step)) {
    return `Size must be a multiple of ${formatIn(row.amount_step, row.amount_step)}.`;
  }
  if (row.min_order_size > 0 && amount < row.min_order_size) {
    return `Order size is below the minimum of ${formatIn(row.min_order_size, row.amount_step)}.`;
  }
  if (orderType === "MARKET") {
    if (!row.market_ok) {
      return "This connector does not accept a market close. Use a limit price.";
    }
    if (!(row.mark_price && row.mark_price > 0) && row.min_notional > 0) {
      return "Cannot estimate the notional, so a market close was not sent.";
    }
  } else {
    if (!Number.isFinite(price) || price <= 0) return "Price must be greater than 0.";
    if (!onStep(price, row.price_step)) {
      return `Price must be a multiple of ${formatIn(row.price_step, row.price_step)}.`;
    }
  }
  const px = orderType === "MARKET" ? row.mark_price || 0 : price;
  if (row.min_notional > 0 && px > 0 && amount * px < row.min_notional) {
    const unit = row.quote || "quote";
    return `Order notional is below the minimum of ${formatIn(row.min_notional, 0)} ${unit}.`;
  }
  return null;
}

function SideBadge({ side }: { side: string }) {
  const upper = side.toUpperCase();
  const long = upper === "LONG" || upper === "BUY";
  const short = upper === "SHORT" || upper === "SELL";
  if (!long && !short) return <span className="text-[var(--color-text-muted)]">n/a</span>;
  const color = long ? "var(--color-green)" : "var(--color-red)";
  const bg = long ? "rgba(34,197,94,0.14)" : "rgba(239,68,68,0.14)";
  return (
    <span className="rounded px-1.5 py-0.5 text-[10px] font-bold" style={{ color, backgroundColor: bg }}>
      {long ? "LONG" : "SHORT"}
    </span>
  );
}

function AccountSummaries({ rows }: { rows: AccountSummary[] }) {
  if (!rows.length) return null;
  return (
    <div className="grid gap-3 sm:grid-cols-2">
      {rows.map((row) => {
        const pnl = row.unrealized_pnl;
        return (
          <div
            key={`${row.account}-${row.connector}-${row.quote}`}
            data-account-summary
            data-connector={row.connector}
            className="rounded-lg border border-[var(--color-border)] bg-[var(--color-surface)] px-4 py-3"
          >
            <div className="text-sm font-medium">{row.connector}</div>
            <div className="text-xs text-[var(--color-text-muted)]">{row.account}</div>
            <div className="mt-2 flex items-baseline justify-between gap-3">
              <div>
                <div className="text-[11px] uppercase tracking-wider text-[var(--color-text-muted)]">
                  Net balance
                </div>
                <div className="text-[10px] text-[var(--color-text-muted)]">
                  Wallet plus unrealized PnL
                </div>
              </div>
              <div className="font-mono tabular-nums" data-net-balance>
                {formatCell(row.net_balance, row.quote)}
              </div>
            </div>
            <div className="mt-2 flex items-baseline justify-between gap-3">
              <div className="text-[11px] uppercase tracking-wider text-[var(--color-text-muted)]">
                uPnL
              </div>
              <div
                className="font-mono tabular-nums"
                data-upnl
                style={{
                  color:
                    pnl == null ? undefined : pnl >= 0 ? "var(--color-green)" : "var(--color-red)",
                }}
              >
                {formatCell(pnl, row.quote)}
              </div>
            </div>
          </div>
        );
      })}
    </div>
  );
}

function PositionTable({
  title,
  note,
  rows,
  onClose,
}: {
  title: string;
  note: string;
  rows: OpenPosition[];
  onClose: (row: OpenPosition) => void;
}) {
  if (!rows.length) return null;
  const perp = rows[0].kind === "perpetual";
  return (
    <section>
      <div className="mb-2 flex items-baseline justify-between gap-4">
        <h2 className="text-sm font-semibold">{title}</h2>
        <span className="text-xs text-[var(--color-text-muted)]">{note}</span>
      </div>
      <div className="overflow-x-auto rounded-lg border border-[var(--color-border)]">
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-[var(--color-border)] bg-[var(--color-surface)]">
              <th className={TH}>Account</th>
              <th className={TH}>Connector</th>
              <th className={TH}>Pair</th>
              {perp && <th className={TH}>Side</th>}
              <th className={THR}>Size</th>
              <th className={THR}>{perp ? "Entry" : "Avg cost"}</th>
              <th className={THR}>Mark</th>
              {perp ? (
                <>
                  <th className={THR}>Unrealized PnL</th>
                  <th className={THR}>Leverage</th>
                </>
              ) : (
                <th className={THR}>Value</th>
              )}
              <th className={TH} />
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => {
              const quote = row.quote || "";
              const pnl = row.unrealized_pnl;
              const locked = row.closable < row.amount;
              return (
                <tr
                  key={`${row.kind}-${row.account}-${row.connector}-${row.trading_pair}-${row.side}`}
                  data-position-row
                  data-kind={row.kind}
                  data-pair={row.trading_pair}
                  className="border-b border-[var(--color-border)]/40 last:border-0"
                >
                  <td className={TD}>{row.account}</td>
                  <td className={`${TD} text-[var(--color-text-muted)]`}>{row.connector}</td>
                  <td className={`${TD} font-medium`}>{row.trading_pair}</td>
                  {perp && (
                    <td className={TD}>
                      <SideBadge side={row.side} />
                    </td>
                  )}
                  <td className={TDR}>
                    {formatCell(row.amount)}
                    {locked && (
                      <div className="text-[10px] text-[var(--color-text-muted)]">
                        {formatCell(row.closable)} free
                      </div>
                    )}
                  </td>
                  <td className={TDR}>{formatCell(row.entry_price, quote)}</td>
                  <td className={TDR}>{formatCell(row.mark_price, quote)}</td>
                  {perp ? (
                    <>
                      <td
                        className={TDR}
                        style={{
                          color:
                            pnl == null
                              ? undefined
                              : pnl >= 0
                                ? "var(--color-green)"
                                : "var(--color-red)",
                        }}
                      >
                        {formatCell(pnl, quote)}
                      </td>
                      <td className={TDR}>
                        {row.leverage == null ? "n/a" : `${row.leverage}x`}
                      </td>
                    </>
                  ) : (
                    <td className={TDR}>{formatCell(row.value, quote)}</td>
                  )}
                  <td className={TD}>
                    <button
                      type="button"
                      disabled={row.closable <= 0}
                      title={
                        row.closable <= 0
                          ? "None of this position is available to close."
                          : "Close this position"
                      }
                      onClick={() => onClose(row)}
                      className="rounded-md border border-[var(--color-border)] px-2 py-1 text-xs font-medium hover:bg-[var(--color-surface-hover)] disabled:opacity-40"
                    >
                      Close
                    </button>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function CloseDialog({
  row,
  server,
  onDismiss,
}: {
  row: OpenPosition;
  server: string;
  onDismiss: () => void;
}) {
  const queryClient = useQueryClient();
  const cap = row.closable;
  const [sizeText, setSizeText] = useState(formatIn(floorToStep(cap, row.amount_step), row.amount_step));
  const [priceText, setPriceText] = useState(
    row.mark_price && row.mark_price > 0
      ? formatIn(roundToStep(row.mark_price, row.price_step), row.price_step)
      : "",
  );
  const [orderType, setOrderType] = useState<"LIMIT" | "MARKET">("LIMIT");
  const [phase, setPhase] = useState<"edit" | "confirm" | "done">("edit");
  const [error, setError] = useState("");
  const [pending, setPending] = useState(false);
  const [result, setResult] = useState<ClosePositionResult | null>(null);
  useEscapeKey(!pending, onDismiss);

  const amount = Number(sizeText);
  const price = Number(priceText);
  const quote = row.quote || "";
  const notionalPrice = orderType === "MARKET" ? row.mark_price || 0 : price;
  const notional =
    Number.isFinite(amount) && notionalPrice > 0 ? amount * notionalPrice : null;

  function setPercent(pct: number) {
    const next = Math.min(floorToStep(cap * pct, row.amount_step), cap);
    setSizeText(formatIn(next, row.amount_step));
    setError("");
  }

  function review() {
    const problem = closeProblem(row, amount, price, orderType);
    if (problem) {
      setError(problem);
      return;
    }
    setError("");
    setPhase("confirm");
  }

  async function send() {
    const problem = closeProblem(row, amount, price, orderType);
    if (problem) {
      setError(problem);
      setPhase("edit");
      return;
    }
    if (pending) return;
    setPending(true);
    setError("");
    try {
      const sent = await api.closePosition(server, {
        kind: row.kind,
        account: row.account,
        connector: row.connector,
        trading_pair: row.trading_pair,
        side: row.side,
        amount: Math.min(amount, cap),
        order_type: orderType,
        price: orderType === "LIMIT" ? price : null,
      });
      setResult(sent);
      setPhase("done");
      queryClient.invalidateQueries({ queryKey: ["open-positions", server] });
      queryClient.invalidateQueries({ queryKey: ["portfolio", server] });
      queryClient.invalidateQueries({ queryKey: ["consolidated-positions", server] });
    } catch (err) {
      setError(err instanceof Error ? err.message : "The order was not sent.");
      setPhase("confirm");
    } finally {
      setPending(false);
    }
  }

  const verb = closeVerb(row);
  const priceLine =
    orderType === "MARKET"
      ? "at market"
      : `at ${formatIn(price, row.price_step)} ${quote}`.trim();

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
      onClick={() => {
        if (!pending) onDismiss();
      }}
    >
      <div
        data-close-dialog
        className="w-full max-w-md rounded-xl border border-[var(--color-border)] bg-[var(--color-bg)] p-5 shadow-2xl"
        onClick={(event) => event.stopPropagation()}
      >
        <h2 className="text-lg font-semibold">
          Close {row.trading_pair}
        </h2>
        <p className="mt-1 text-sm text-[var(--color-text-muted)]">
          {row.connector} · {row.account}
          {row.kind === "perpetual" ? ` · ${row.side}` : " · spot holding"}
        </p>

        {phase === "edit" && (
          <div className="mt-4 space-y-3">
            <label className="block text-xs text-[var(--color-text-muted)]">
              Size
              <input
                aria-label="Size"
                value={sizeText}
                onChange={(event) => setSizeText(event.target.value)}
                className="mt-1 w-full rounded-md border border-[var(--color-border)] bg-[var(--color-surface)] px-3 py-2 text-sm"
              />
            </label>
            <div className="flex gap-2">
              {[0.25, 0.5, 1].map((pct) => (
                <button
                  key={pct}
                  type="button"
                  onClick={() => setPercent(pct)}
                  className="rounded-md border border-[var(--color-border)] px-2 py-1 text-xs"
                >
                  {pct * 100}%
                </button>
              ))}
              <span className="self-center text-xs text-[var(--color-text-muted)]">
                of {formatCell(cap)}
                {cap < row.amount ? ` (${formatCell(row.amount)} open)` : ""}
              </span>
            </div>
            <label className="block text-xs text-[var(--color-text-muted)]">
              Limit price
              <input
                aria-label="Limit price"
                value={priceText}
                disabled={orderType === "MARKET"}
                onChange={(event) => setPriceText(event.target.value)}
                className="mt-1 w-full rounded-md border border-[var(--color-border)] bg-[var(--color-surface)] px-3 py-2 text-sm disabled:opacity-50"
              />
            </label>
            {row.market_ok && (
              <label className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={orderType === "MARKET"}
                  onChange={(event) =>
                    setOrderType(event.target.checked ? "MARKET" : "LIMIT")
                  }
                />
                Market order
              </label>
            )}
            {error && <p className="text-sm text-[var(--color-red)]">{error}</p>}
            <div className="flex justify-end gap-2">
              <button type="button" onClick={onDismiss} className="px-3 py-2 text-sm">
                Cancel
              </button>
              <button
                type="button"
                onClick={review}
                className="rounded-lg bg-[var(--color-primary)] px-3 py-2 text-sm font-medium text-white"
              >
                Review close
              </button>
            </div>
          </div>
        )}

        {phase === "confirm" && (
          <div className="mt-4 space-y-3">
            <p className="text-sm">
              {verb} {formatIn(Math.min(amount, cap), row.amount_step)}{" "}
              {row.trading_pair.split("-")[0]} {priceLine}
              {row.kind === "perpetual" && row.side === "SHORT"
                ? " to close the short."
                : "."}{" "}
              {notional != null
                ? `Estimated notional ${formatCell(notional, quote)}.`
                : "Estimated notional is unavailable."}
            </p>
            <p className="text-xs text-[var(--color-text-muted)]">
              This sends an order on {row.connector}.
            </p>
            {error && <p className="text-sm text-[var(--color-red)]">{error}</p>}
            <div className="flex justify-end gap-2">
              <button
                type="button"
                disabled={pending}
                onClick={() => setPhase("edit")}
                className="px-3 py-2 text-sm"
              >
                Back
              </button>
              <button
                type="button"
                disabled={pending}
                onClick={() => void send()}
                className="rounded-lg bg-[var(--color-red)] px-3 py-2 text-sm font-medium text-white disabled:opacity-40"
              >
                {pending ? "Sending..." : "Send order"}
              </button>
            </div>
          </div>
        )}

        {phase === "done" && result && (
          <div className="mt-4 space-y-3">
            <p className="text-sm">
              Order sent. {result.trade_type} {formatCell(result.amount)}{" "}
              {result.trading_pair}
              {result.order_type === "MARKET"
                ? " at market"
                : ` at ${formatCell(result.price, quote)}`}
              .
              {result.order_id ? ` Order id ${result.order_id}.` : ""}
            </p>
            <div className="flex justify-end">
              <button
                type="button"
                onClick={onDismiss}
                className="rounded-lg bg-[var(--color-primary)] px-3 py-2 text-sm font-medium text-white"
              >
                Done
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

export function Positions() {
  const { server } = useServer();
  const queryClient = useQueryClient();
  const [selected, setSelected] = useState<OpenPosition | null>(null);
  const [refreshing, setRefreshing] = useState(false);

  const { data, isLoading, error } = useQuery({
    queryKey: ["open-positions", server],
    queryFn: () => api.getOpenPositions(server!),
    enabled: !!server,
  });

  if (!server) {
    return <NoServerCard message="Select a server to see open positions." />;
  }

  const rows = data?.positions ?? [];
  const perps = rows
    .filter((row) => row.kind === "perpetual")
    .sort((a, b) => (b.value ?? 0) - (a.value ?? 0));
  const spots = rows
    .filter((row) => row.kind === "spot")
    .sort((a, b) => (b.value ?? 0) - (a.value ?? 0));

  async function refresh() {
    if (!server || refreshing) return;
    setRefreshing(true);
    try {
      const next = await api.getOpenPositions(server, true);
      queryClient.setQueryData(["open-positions", server], next);
    } finally {
      setRefreshing(false);
    }
  }

  return (
    <div className="space-y-6">
      <div className="flex items-start justify-between gap-4">
        <div>
          <h1 className="text-lg font-semibold">Open positions</h1>
          <p className="text-sm text-[var(--color-text-muted)]">
            Perpetual positions and spot holdings on this server. Closing sends an order.
          </p>
        </div>
        <button
          type="button"
          onClick={() => void refresh()}
          disabled={refreshing}
          className="inline-flex items-center gap-1.5 rounded-md border border-[var(--color-border)] px-3 py-1.5 text-sm disabled:opacity-40"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${refreshing ? "animate-spin" : ""}`} />
          Refresh
        </button>
      </div>

      {error && (
        <p className="text-sm text-[var(--color-red)]">
          {error instanceof Error ? error.message : "Open positions could not be read."}
        </p>
      )}
      {(data?.errors ?? []).map((line) => (
        <p key={line} className="text-sm text-[var(--color-red)]">
          {line}
        </p>
      ))}

      <AccountSummaries rows={data?.summaries ?? []} />

      {isLoading && !data ? (
        <div className="rounded-lg border border-[var(--color-border)] bg-[var(--color-surface)] p-4 space-y-3">
          {Array.from({ length: 4 }).map((_, i) => (
            <div key={i} className="h-4 rounded bg-[var(--color-border)] animate-pulse" />
          ))}
        </div>
      ) : !perps.length && !spots.length ? (
        <div className="flex flex-col items-center gap-2 py-16 text-[var(--color-text-muted)]">
          <Layers className="h-10 w-10" />
          <p>No open positions.</p>
        </div>
      ) : (
        <div className="space-y-6">
          <PositionTable
            title="Perpetual"
            note="Exchange positions: side, size, entry, mark, unrealized PnL, leverage."
            rows={perps}
            onClose={setSelected}
          />
          <PositionTable
            title="Spot"
            note="Non-quote holdings. Avg cost is shown when the exchange reports it."
            rows={spots}
            onClose={setSelected}
          />
        </div>
      )}

      {selected && (
        <CloseDialog
          row={selected}
          server={server}
          onDismiss={() => setSelected(null)}
        />
      )}
    </div>
  );
}
