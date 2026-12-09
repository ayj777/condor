/**
 * The open-positions page: both books, and a close that does not send
 * until the confirmation step.
 *
 * @vitest-environment jsdom
 */

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ServerContext } from "@/hooks/useServer";
import { api, type AccountSummary, type OpenPosition } from "@/lib/api";

import { Positions } from "./Positions";

vi.mock("@/lib/api", () => ({
  api: {
    getOpenPositions: vi.fn(),
    closePosition: vi.fn(),
  },
}));

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean;
}

const getOpenPositions = api.getOpenPositions as ReturnType<typeof vi.fn>;
const closePosition = api.closePosition as ReturnType<typeof vi.fn>;

function row(over: Partial<OpenPosition>): OpenPosition {
  return {
    kind: "perpetual",
    account: "master_account",
    connector: "mexc_perpetual",
    trading_pair: "BTC-USDT",
    side: "LONG",
    amount: 1,
    closable: 1,
    entry_price: 90000,
    mark_price: 91000,
    unrealized_pnl: 1000,
    leverage: 5,
    value: 91000,
    quote: "USDT",
    min_order_size: 0.001,
    min_notional: 5,
    amount_step: 0.001,
    price_step: 0.1,
    market_ok: true,
    ...over,
  };
}

const PERP = row({});
const SHORT = row({
  trading_pair: "ETH-USDT",
  side: "SHORT",
  amount: 2,
  closable: 2,
  entry_price: 3100,
  mark_price: 3000,
  unrealized_pnl: 200,
  leverage: 3,
  value: 6000,
});
const SPOT = row({
  kind: "spot",
  connector: "mexc",
  trading_pair: "SOL-USDT",
  side: "HOLD",
  amount: 4,
  closable: 4,
  entry_price: 120,
  mark_price: 140,
  unrealized_pnl: 80,
  leverage: null,
  value: 560,
  min_order_size: 0.01,
  min_notional: 5,
  amount_step: 0.01,
  price_step: 0.01,
  market_ok: false,
});

let container: HTMLDivElement;
let root: Root;

async function flush() {
  for (let i = 0; i < 6; i++) {
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0));
    });
  }
}

async function render(
  positions: OpenPosition[] = [PERP, SHORT, SPOT],
  summaries: AccountSummary[] = [],
) {
  getOpenPositions.mockResolvedValue({ positions, summaries, errors: [] });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  await act(async () => {
    root.render(
      <QueryClientProvider client={client}>
        <ServerContext value={{ server: "local", setServer: () => {} }}>
          <Positions />
        </ServerContext>
      </QueryClientProvider>,
    );
  });
  await flush();
}

function button(text: string): HTMLButtonElement {
  const found = [...document.querySelectorAll("button")].find((el) =>
    el.textContent?.includes(text),
  );
  if (!(found instanceof HTMLButtonElement)) throw new Error(`missing ${text}`);
  return found;
}

function click(text: string) {
  act(() => {
    button(text).dispatchEvent(new MouseEvent("click", { bubbles: true }));
  });
}

function typeInto(label: string, value: string) {
  const input = document.querySelector<HTMLInputElement>(
    `input[aria-label="${label}"]`,
  );
  if (!input) throw new Error(`missing ${label}`);
  const setter = Object.getOwnPropertyDescriptor(
    HTMLInputElement.prototype,
    "value",
  )!.set!;
  act(() => {
    setter.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

function open(pair: string) {
  const row = document.querySelector<HTMLElement>(`[data-pair="${pair}"]`);
  const close = row?.querySelector("button");
  if (!close) throw new Error(`no close for ${pair}`);
  act(() => {
    close.dispatchEvent(new MouseEvent("click", { bubbles: true }));
  });
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  getOpenPositions.mockReset();
  closePosition.mockReset();
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

describe("open positions", () => {
  it("shows net balance and unrealized pnl for each venue", async () => {
    await render(
      [PERP],
      [
        {
          account: "master_account",
          connector: "binance_perpetual",
          quote: "USDT",
          net_balance: 15039.66,
          unrealized_pnl: -6242.63,
        },
        {
          account: "master_account",
          connector: "mexc_perpetual",
          quote: "USDT",
          net_balance: null,
          unrealized_pnl: 12.5,
        },
      ],
    );
    const cards = [...container.querySelectorAll("[data-account-summary]")];
    expect(cards).toHaveLength(2);
    expect(cards[0].textContent).toContain("Wallet plus unrealized PnL");
    expect(cards[0].textContent).toContain("15,039.66");
    expect(cards[0].textContent).toContain("-6,242.63");
    expect(cards[1].textContent).toContain("n/a");
    expect(cards[1].textContent).toContain("12.5");
    expect(cards[1].getAttribute("data-connector")).toBe("mexc_perpetual");
  });

  it("lists perpetual and spot rows with account, connector and pair", async () => {
    await render();
    const text = container.textContent || "";
    expect(text).toContain("Perpetual");
    expect(text).toContain("Spot");
    expect(text).toContain("mexc_perpetual");
    expect(text).toContain("mexc");
    expect(text).toContain("master_account");
    expect(text).toContain("BTC-USDT");
    expect(text).toContain("SOL-USDT");
    expect(text).toContain("LONG");
    expect(text).toContain("SHORT");
    expect(text).toContain("5x");
    expect(container.querySelectorAll("[data-position-row]").length).toBe(3);
  });

  it("does not send until the confirmation step, then sells the spot holding", async () => {
    closePosition.mockResolvedValue({
      status: "ok",
      order_id: "oid-1",
      trade_type: "SELL",
      amount: 1,
      price: 140,
      order_type: "LIMIT",
      trading_pair: "SOL-USDT",
      connector: "mexc",
      account: "master_account",
    });
    await render();
    open("SOL-USDT");
    expect(document.querySelector("[data-close-dialog] input[type=checkbox]")).toBeNull();
    click("25%");
    click("Review close");
    const dialog = document.querySelector("[data-close-dialog]")?.textContent || "";
    expect(dialog).toContain("Sell 1 SOL");
    expect(dialog).toContain("at 140 USDT");
    expect(dialog).toContain("Estimated notional");
    expect(dialog).toContain("140 USDT");
    expect(closePosition).not.toHaveBeenCalled();

    await act(async () => {
      button("Send order").dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    await flush();
    expect(closePosition).toHaveBeenCalledTimes(1);
    expect(closePosition).toHaveBeenCalledWith("local", {
      kind: "spot",
      account: "master_account",
      connector: "mexc",
      trading_pair: "SOL-USDT",
      side: "HOLD",
      amount: 1,
      order_type: "LIMIT",
      price: 140,
    });
    expect(document.body.textContent).toContain("Order sent");
    expect(document.body.textContent).toContain("oid-1");
  });

  it("buys to close a short and refuses a size above the position", async () => {
    await render();
    open("ETH-USDT");
    click("Review close");
    expect(document.body.textContent).toContain("Buy");
    expect(document.body.textContent).toContain("close the short");
    expect(closePosition).not.toHaveBeenCalled();
    click("Back");
    typeInto("Size", "9");
    click("Review close");
    expect(document.body.textContent).toContain("larger than the open position");
    expect(closePosition).not.toHaveBeenCalled();
    expect(document.body.textContent).not.toContain("Send order");
  });

  it("shows the exchange error and does not claim the order was sent", async () => {
    closePosition.mockRejectedValue(new Error("insufficient balance"));
    await render();
    open("BTC-USDT");
    click("Review close");
    await act(async () => {
      button("Send order").dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    await flush();
    expect(document.body.textContent).toContain("insufficient balance");
    expect(document.body.textContent).not.toContain("Order sent");
  });
});
