import { useState, useEffect, useCallback } from 'react';

function formatIst(ts) {
  if (!ts) return '—';
  const d = new Date(ts);
  if (Number.isNaN(d.getTime())) return String(ts);
  return d.toLocaleString('en-IN', {
    timeZone: 'Asia/Kolkata',
    day: '2-digit',
    month: 'short',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  });
}

function EquityCurveChart({ points, initialCapital }) {
  if (!points || points.length < 2) {
    return (
      <div className="empty-chart-box">
        Run a backtest or select a run from history to view its equity curve.
      </div>
    );
  }

  const width = 760;
  const height = 210;
  const padX = 16;
  const padY = 18;

  const values = points.map((p) => Number(p.equity ?? p.value ?? initialCapital));
  const minVal = Math.min(...values, initialCapital);
  const maxVal = Math.max(...values, initialCapital);
  const span = maxVal - minVal || 1;

  const toX = (idx) =>
    padX + (idx / (values.length - 1)) * (width - padX * 2);
  const toY = (val) =>
    height - padY - ((val - minVal) / span) * (height - padY * 2);

  const polyline = values
    .map((v, idx) => `${toX(idx).toFixed(1)},${toY(v).toFixed(1)}`)
    .join(' ');

  const baselineY = toY(initialCapital).toFixed(1);
  const finalVal = values[values.length - 1];
  const isProfit = finalVal >= initialCapital;
  const strokeColor = isProfit ? '#4ade80' : '#f87171';

  return (
    <div className="equity-chart-wrap">
      <div className="equity-chart-legend">
        <span>
          Peak: <strong>₹{maxVal.toLocaleString('en-IN', { maximumFractionDigits: 2 })}</strong>
        </span>
        <span>
          Baseline: <strong>₹{Number(initialCapital).toLocaleString('en-IN')}</strong>
        </span>
        <span>
          Trough: <strong>₹{minVal.toLocaleString('en-IN', { maximumFractionDigits: 2 })}</strong>
        </span>
      </div>
      <svg
        viewBox={`0 0 ${width} ${height}`}
        className="equity-svg"
        preserveAspectRatio="none"
      >
        <line
          x1={padX}
          y1={baselineY}
          x2={width - padX}
          y2={baselineY}
          stroke="#30363d"
          strokeDasharray="4 4"
          strokeWidth="1.5"
        />
        <polyline
          fill="none"
          stroke={strokeColor}
          strokeWidth="2.5"
          points={polyline}
        />
      </svg>
    </div>
  );
}

const UNDERLYING_SPOT_MAP = {
  NIFTY: { exchange: 'NSE', tradingsymbol: 'NIFTY 50' },
  BANKNIFTY: { exchange: 'NSE', tradingsymbol: 'NIFTY BANK' },
  FINNIFTY: { exchange: 'NSE', tradingsymbol: 'NIFTY FIN SERVICE' },
  MIDCPNIFTY: { exchange: 'NSE', tradingsymbol: 'NIFTY MID SELECT' },
  SENSEX: { exchange: 'BSE', tradingsymbol: 'SENSEX' },
  BANKEX: { exchange: 'BSE', tradingsymbol: 'BANKEX' },
};
export default function BacktestRecoveryTab({ apiBase }) {
  // Sub-section navigation: 'backtest' | 'recovery' | 'burnin'
  const [subView, setSubView] = useState('backtest');
  const [banner, setBanner] = useState(null);

  // --- Phase 4B: Backtester State ---
  const [strategies, setStrategies] = useState([]);
  const [declarativeMap, setDeclarativeMap] = useState({});
  const [btForm, setBtForm] = useState({
    data_source: 'kite_historical',
    strategy_id: 'EQUITY_TICK_BREAKOUT',
    exchange: 'NSE',
    tradingsymbol: 'INFY',
    interval: '5minute',
    days: 5,
    initial_capital: 100000,
  });
  const [runningBt, setRunningBt] = useState(false);
  const [activeRun, setActiveRun] = useState(null);
  const [btHistory, setBtHistory] = useState([]);
  const [recordedSymbols, setRecordedSymbols] = useState([]);

  // --- Phase 4A: Crash Recovery State ---
  const [recoveryStatus, setRecoveryStatus] = useState(null);
  const [recoveryLogs, setRecoveryLogs] = useState([]);
  const [reconciling, setReconciling] = useState(false);

  // --- Phase 4C: Paper Burn-In Readiness State ---
  const [burnInStats, setBurnInStats] = useState(null);

  const loadAll = useCallback(async () => {
    try {
      const [stratRes, declRes, histRes, recStatRes, recLogRes, ordRes, riskRes, tickSymRes] =
        await Promise.all([
          fetch(`${apiBase}/strategies`),
          fetch(`${apiBase}/declarative-strategies`),
          fetch(`${apiBase}/backtest/history?limit=15`),
          fetch(`${apiBase}/recovery/status`),
          fetch(`${apiBase}/recovery/logs?limit=15`),
          fetch(`${apiBase}/orders?mode=PAPER&limit=250`),
          fetch(`${apiBase}/risk/status?mode=PAPER`),
          fetch(`${apiBase}/backtest/recorded-symbols`),
        ]);

      if (tickSymRes.ok) {
        const tData = await tickSymRes.json();
        setRecordedSymbols(tData.symbols || []);
      }

      if (declRes.ok) {
        const dData = await declRes.json();
        const dMap = {};
        for (const item of dData.strategies || []) {
          dMap[item.strategy_id] = item;
        }
        setDeclarativeMap(dMap);
      }

      if (stratRes.ok) {
        const sData = await stratRes.json();
        const list = sData.strategies || [];
        setStrategies(list);
        if (list.length > 0 && !list.some((s) => s.strategy_id === btForm.strategy_id)) {
          setBtForm((prev) => ({ ...prev, strategy_id: list[0].strategy_id }));
        }
      }

      if (histRes.ok) {
        const hData = await histRes.json();
        const runs = hData.runs || [];
        setBtHistory(runs);
        if (!activeRun && runs.length > 0 && runs[0].run_id) {
          const detailRes = await fetch(`${apiBase}/backtest/${runs[0].run_id}`);
          if (detailRes.ok) setActiveRun(await detailRes.json());
        }
      }

      if (recStatRes.ok) setRecoveryStatus(await recStatRes.json());
      if (recLogRes.ok) {
        const lData = await recLogRes.json();
        setRecoveryLogs(lData.logs || []);
      }

      if (ordRes.ok && riskRes.ok) {
        const oData = await ordRes.json();
        const rData = await riskRes.json();
        const orders = oData.orders || [];
        const completed = orders.filter(
          (o) => (o.status || '').toUpperCase() === 'COMPLETE'
        );
        const rejected = orders.filter(
          (o) => (o.status || '').toUpperCase() === 'REJECTED'
        );

        const uniqueDays = new Set(
          completed
            .map((o) => (o.created_at || o.timestamp || '').slice(0, 10))
            .filter(Boolean)
        );
        setBurnInStats({
          totalPaperOrders: orders.length,
          completedPaperOrders: completed.length,
          rejectedPaperOrders: rejected.length,
          activePaperDays: uniqueDays.size,
          dailyPnl: rData.pnl || {},
          limits: rData.limits || {},
        });
      }
    } catch (err) {
      setBanner({ type: 'warn', text: `Failed to load Phase 4 telemetry: ${err.message}` });
    }
  }, [apiBase, btForm.strategy_id, activeRun]);

  useEffect(() => {
    loadAll();
  }, [loadAll]);

  const handleRunBacktest = async (e) => {
    e.preventDefault();
    setRunningBt(true);
    setBanner(null);

    try {
      const res = await fetch(`${apiBase}/backtest/run`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          data_source: btForm.data_source,
          strategy_id: btForm.strategy_id,
          exchange: btForm.exchange.trim().toUpperCase(),
          tradingsymbol: btForm.tradingsymbol.trim().toUpperCase(),
          interval: btForm.interval,
          days: Number(btForm.days),
          initial_capital: Number(btForm.initial_capital),
          use_synthetic_fallback: false,
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Backtest failed');

      setActiveRun(data);
      setBanner({
        type: 'ok',
        text: `Backtest ${data.run_id} completed (${data.metrics?.completed_roundtrips ?? 0} round-trips).`,
      });

      const histRes = await fetch(`${apiBase}/backtest/history?limit=15`);
      if (histRes.ok) {
        const hData = await histRes.json();
        setBtHistory(hData.runs || []);
      }
    } catch (err) {
      setBanner({ type: 'warn', text: err.message });
    } finally {
      setRunningBt(false);
    }
  };

  const handleSelectRun = async (runId) => {
    try {
      const res = await fetch(`${apiBase}/backtest/${runId}`);
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Could not load run');
      setActiveRun(data);
    } catch (err) {
      setBanner({ type: 'warn', text: err.message });
    }
  };

  const handleManualReconcile = async () => {
    setReconciling(true);
    setBanner(null);
    try {
      const res = await fetch(`${apiBase}/recovery/reconcile?halt_on_drift=true`, {
        method: 'POST',
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Recovery reconciliation failed');

      setBanner({
        type: data.has_drift ? 'warn' : 'ok',
        text: data.has_drift
          ? `Drift detected during manual recovery check (${data.drift_count || 1} mismatch).`
          : 'Ledger & broker reconciliation passed with zero drift.',
      });
      await loadAll();
    } catch (err) {
      setBanner({ type: 'warn', text: err.message });
    } finally {
      setReconciling(false);
    }
  };
  const metrics = activeRun?.metrics || null;
  const trades = activeRun?.trades || [];
  const equityCurve = activeRun?.equity_curve || [];
  const selectedDecl = declarativeMap[btForm.strategy_id] || null;
  const isOptionsStrategy =
    btForm.strategy_id === 'NIFTY_1M_MOMENTUM_OPT' || Boolean(selectedDecl);

  // Burn-in readiness gates
  const burnInChecks = burnInStats
    ? [
        {
          label: 'Minimum 5 Paper Trading Days Logged',
          current: `${burnInStats.activePaperDays} / 5 days`,
          passed: burnInStats.activePaperDays >= 5,
        },
        {
          label: 'Minimum 25 Completed Paper Executions',
          current: `${burnInStats.completedPaperOrders} / 25 fills`,
          passed: burnInStats.completedPaperOrders >= 25,
        },
        {
          label: 'Crash Recovery & Ledger Drift Clean',
          current:
            recoveryStatus && !recoveryStatus.has_drift && !recoveryStatus.unclean_shutdown
              ? 'Clean Sync'
              : 'Needs Verification',
          passed: Boolean(
            recoveryStatus && !recoveryStatus.has_drift && !recoveryStatus.unclean_shutdown
          ),
        },
        {
          label: 'At Least 1 Historical Strategy Backtest Verified',
          current: `${btHistory.length} run(s) stored`,
          passed: btHistory.length >= 1,
        },
        {
          label: 'Kill Switch Armed & Not Tripped',
          current: burnInStats.limits?.kill_switch_active ? 'TRIPPED' : 'Ready',
          passed: !burnInStats.limits?.kill_switch_active,
        },
      ]
    : [];

  const passedGates = burnInChecks.filter((c) => c.passed).length;

  return (
    <div className="oms-dashboard">
      {/* Top Sub-Navigation Bar */}
      <div className="oms-topbar">
        <div className="mode-switch">
          <button
            type="button"
            className={subView === 'backtest' ? 'active-paper' : ''}
            onClick={() => setSubView('backtest')}
          >
            Strategy Backtester
          </button>
          <button
            type="button"
            className={subView === 'recovery' ? 'active-paper' : ''}
            onClick={() => setSubView('recovery')}
          >
            Crash Recovery &amp; Drift
          </button>
          <button
            type="button"
            className={subView === 'burnin' ? 'active-paper' : ''}
            onClick={() => setSubView('burnin')}
          >
            Paper Burn-In Gate ({passedGates}/{burnInChecks.length || 5})
          </button>
        </div>

        <button type="button" className="btn-logout" onClick={loadAll}>
          Refresh Telemetry
        </button>
      </div>

      {banner && (
        <div
          className={`reconcile-banner ${
            banner.type === 'ok' ? 'banner-ok' : 'banner-warn'
          }`}
        >
          <span>{banner.text}</span>
          <button
            type="button"
            className="banner-close"
            onClick={() => setBanner(null)}
          >
            ✕
          </button>
        </div>
      )}
      {/* ==================== SUB-VIEW 1: HISTORICAL BACKTESTER ==================== */}
      {subView === 'backtest' && (
        <>
          <section className="panel">
            <div className="panel-header">
              <div>
                <h3>Historical Strategy Backtester</h3>
                <p className="subtitle" style={{ marginBottom: 0 }}>
                  Replay your live &amp; custom strategies bar-by-bar with realistic slippage &amp; ₹20/order brokerage.
                </p>
              </div>
            </div>
            <form className="scanner-controls" onSubmit={handleRunBacktest}>
              <div className="control-item">
                <label>Strategy</label>
                <select
                  className="oms-select"
                  style={{ padding: '0.52rem 0.7rem' }}
                  value={btForm.strategy_id}
                  onChange={(e) => {
                    const nextStrat = e.target.value;
                    const decl = declarativeMap[nextStrat];
                    if (decl) {
                      const spotCfg = UNDERLYING_SPOT_MAP[decl.definition?.underlying] || {
                        exchange: 'NSE',
                        tradingsymbol: 'NIFTY 50',
                      };
                      setBtForm((prev) => ({
                        ...prev,
                        strategy_id: nextStrat,
                        exchange: spotCfg.exchange,
                        tradingsymbol: spotCfg.tradingsymbol,
                        interval: prev.data_source === 'local_ticks' ? '1second' : prev.interval,
                      }));
                    } else if (nextStrat === 'NIFTY_1M_MOMENTUM_OPT') {
                      setBtForm((prev) => ({
                        ...prev,
                        strategy_id: nextStrat,
                        exchange: 'NSE',
                        tradingsymbol: 'NIFTY 50',
                      }));
                    } else {
                      setBtForm((prev) => ({
                        ...prev,
                        strategy_id: nextStrat,
                      }));
                    }
                  }}
                >
                  {strategies.length > 0 ? (
                    strategies.map((s) => (
                      <option key={s.strategy_id} value={s.strategy_id}>
                        {s.strategy_id}
                        {declarativeMap[s.strategy_id] ? ' [CUSTOM]' : ''}
                      </option>
                    ))
                  ) : (
                    <>
                      <option value="EQUITY_TICK_BREAKOUT">EQUITY_TICK_BREAKOUT</option>
                      <option value="NIFTY_1M_MOMENTUM_OPT">NIFTY_1M_MOMENTUM_OPT</option>
                    </>
                  )}
                </select>
              </div>
              <div className="control-item">
                <label>Data Source</label>
                <select
                  className="oms-select"
                  style={{ padding: '0.52rem 0.7rem' }}
                  value={btForm.data_source}
                  onChange={(e) => {
                    const src = e.target.value;
                    setBtForm((prev) => ({
                      ...prev,
                      data_source: src,
                      interval: src === 'local_ticks' ? '1second' : '5minute',
                      ...(src === 'local_ticks' && !selectedDecl
                        ? {
                            strategy_id: 'NIFTY_1M_MOMENTUM_OPT',
                            exchange: 'NSE',
                            tradingsymbol: 'NIFTY 50',
                            days: 1,
                          }
                        : {}),
                    }));
                  }}
                >
                  <option value="kite_historical">Kite Historical (REST)</option>
                  <option value="local_ticks">Local Recorded Ticks (TimescaleDB)</option>
                </select>
              </div>
              <div className="control-item">
                <label>Exchange</label>
                <select
                  className="oms-select"
                  style={{ padding: '0.52rem 0.7rem' }}
                  value={btForm.exchange}
                  disabled={isOptionsStrategy}
                  onChange={(e) =>
                    setBtForm({ ...btForm, exchange: e.target.value })
                  }
                >
                  <option value="NSE">NSE</option>
                  <option value="NFO">NFO</option>
                  <option value="BSE">BSE</option>
                </select>
              </div>
              <div className="control-item">
                <label>Trading Symbol</label>
                <input
                  type="text"
                  value={btForm.tradingsymbol}
                  disabled={isOptionsStrategy}
                  required={!isOptionsStrategy}
                  onChange={(e) =>
                    setBtForm({ ...btForm, tradingsymbol: e.target.value })
                  }
                  placeholder="INFY"
                />
              </div>
              {btForm.data_source !== 'local_ticks' && (
                <div className="control-item">
                  <label>Candle Interval</label>
                  <select
                    className="oms-select"
                    style={{ padding: '0.52rem 0.7rem' }}
                    value={btForm.interval}
                    onChange={(e) =>
                      setBtForm({ ...btForm, interval: e.target.value })
                    }
                  >
                    <option value="minute">1 Minute</option>
                    <option value="3minute">3 Minute</option>
                    <option value="5minute">5 Minute</option>
                    <option value="15minute">15 Minute</option>
                    <option value="day">Day</option>
                  </select>
                </div>
              )}

              <div className="control-item">
                <label>Lookback (Days)</label>
                <input
                  type="number"
                  min="1"
                  max="365"
                  value={btForm.days}
                  onChange={(e) => setBtForm({ ...btForm, days: e.target.value })}
                  required
                />
              </div>

              <div className="control-item">
                <label>Initial Capital (₹)</label>
                <input
                  type="number"
                  min="10000"
                  step="5000"
                  value={btForm.initial_capital}
                  onChange={(e) =>
                    setBtForm({ ...btForm, initial_capital: e.target.value })
                  }
                  required
                />
              </div>

              <button type="submit" className="btn-generate" disabled={runningBt}>
                {runningBt ? 'Running Replay...' : 'Run Backtest'}
              </button>
            </form>
            {btForm.data_source === 'local_ticks' && (
              <div
                className="kpi-sub"
                style={{
                  marginTop: '-0.5rem',
                  marginBottom: '1rem',
                  padding: '0.55rem 0.75rem',
                  background: 'var(--bg-surface-hover)',
                  borderRadius: '6px',
                }}
              >
                {recordedSymbols.length === 0 ? (
                  <span>No local ticks recorded in TimescaleDB yet. Record a session first.</span>
                ) : (
                  (() => {
                    const spotRec =
                      recordedSymbols.find(
                        (s) => s.trading_symbol === btForm.tradingsymbol.toUpperCase()
                      ) || recordedSymbols[0];
                    const optCount = recordedSymbols.filter(
                      (s) => s.instrument_role === 'CE' || s.instrument_role === 'PE'
                    ).length;
                    return (
                      <span>
                        <strong>Recorded Window ({spotRec.trading_symbol}):</strong>{' '}
                        {formatIst(spotRec.min_timestamp)} → {formatIst(spotRec.max_timestamp)}{' '}
                        ({spotRec.tick_count.toLocaleString('en-IN')} spot ticks, {optCount} CE/PE contracts captured)
                      </span>
                    );
                  })()
                )}
              </div>
            )}
            {/* KPI Summary Cards */}
            {metrics && (
              <>
                <div className="profile-grid" style={{ marginBottom: '1.25rem' }}>
                  <div className="info-box">
                    <div className="info-label">Net P&amp;L ({metrics.return_pct}%)</div>
                    <div
                      className={`info-value ${
                        Number(metrics.net_pnl) >= 0 ? 'pos-text' : 'neg-text'
                      }`}
                    >
                      {Number(metrics.net_pnl) >= 0 ? '+' : ''}₹
                      {Number(metrics.net_pnl).toLocaleString('en-IN', {
                        minimumFractionDigits: 2,
                        maximumFractionDigits: 2,
                      })}
                    </div>
                    <div className="kpi-sub">
                      Final: ₹{Number(metrics.final_equity).toLocaleString('en-IN')}
                    </div>
                  </div>

                  <div className="info-box">
                    <div className="info-label">Win Rate &amp; Round-Trips</div>
                    <div className="info-value">{metrics.win_rate_pct}%</div>
                    <div className="kpi-sub">
                      {metrics.completed_roundtrips} trades ({metrics.total_orders} orders)
                    </div>
                  </div>

                  <div className="info-box">
                    <div className="info-label">Max Drawdown</div>
                    <div className="info-value neg-text">
                      -₹{Number(metrics.max_drawdown_amt).toLocaleString('en-IN')}
                    </div>
                    <div className="kpi-sub">{metrics.max_drawdown_pct}% of capital</div>
                  </div>

                  <div className="info-box">
                    <div className="info-label">Profit Factor / Sharpe</div>
                    <div className="info-value">
                      {metrics.profit_factor} / {metrics.sharpe_ratio}
                    </div>
                    <div className="kpi-sub">
                      Source: {activeRun?.data_source || 'historical'}
                    </div>
                  </div>
                </div>

                {/* SVG Equity Curve */}
                <EquityCurveChart
                  points={equityCurve}
                  initialCapital={metrics.initial_capital}
                />
              </>
            )}
          </section>

          {/* Simulated Trade Log */}
          {trades.length > 0 && (
            <section className="panel">
              <div className="panel-header">
                <h3>Simulated Trades ({activeRun?.run_id})</h3>
              </div>
              <div className="table-wrapper orders-scroll">
                <table className="signals-table">
                  <thead>
                    <tr>
                      <th>Time</th>
                      <th>Contract</th>
                      <th>Side</th>
                      <th className="num">Qty</th>
                      <th className="num">Fill Price</th>
                      <th className="num">Charges</th>
                      <th className="num">Realized P&amp;L</th>
                      <th>Reason</th>
                    </tr>
                  </thead>
                  <tbody>
                    {(() => {
                      let posQty = 0;
                      let avgEntry = 0;

                      return trades.map((t, idx) => {
                        const side = (t.side || t.transaction_type || '').toUpperCase();
                        const qty = Number(t.quantity || 0);
                        const fillPrice = Number(t.fill_price ?? t.price ?? 0);
                        const charges = Number(t.fees ?? t.brokerage ?? t.charges ?? 0);

                        let computedPnl =
                          t.is_close && t.net_pnl != null
                            ? Number(t.net_pnl)
                            : t.realized_pnl ?? t.pnl ?? null;
                        let tradeRole = t.is_close ? 'Exit' : 'Signal Entry';

                        if (computedPnl == null && t.is_close == null && qty > 0) {
                          if (side === 'BUY') {
                            if (posQty < 0) {
                              const closedQty = Math.min(qty, Math.abs(posQty));
                              computedPnl = (avgEntry - fillPrice) * closedQty - charges;
                              tradeRole = 'Short Cover Exit';
                              posQty += qty;
                              if (posQty > 0) avgEntry = fillPrice;
                            } else {
                              avgEntry =
                                (avgEntry * posQty + fillPrice * qty) / (posQty + qty);
                              posQty += qty;
                            }
                          } else if (side === 'SELL') {
                            if (posQty > 0) {
                              const closedQty = Math.min(qty, posQty);
                              computedPnl = (fillPrice - avgEntry) * closedQty - charges;
                              tradeRole = 'Long Exit';
                              posQty -= qty;
                              if (posQty < 0) avgEntry = fillPrice;
                            } else {
                              avgEntry =
                                (avgEntry * Math.abs(posQty) + fillPrice * qty) /
                                (Math.abs(posQty) + qty);
                              posQty -= qty;
                            }
                          }
                        }

                        const reason =
                          t.reason || t.signal_reason || t.tag || tradeRole;

                        return (
                          <tr key={t.order_id ?? idx}>
                            <td>{formatIst(t.timestamp)}</td>
                            <td className="ticker-cell">{t.tradingsymbol || activeRun?.tradingsymbol}</td>
                            <td>
                              <span
                                className={`status-pill ${
                                  side === 'BUY' ? 'st-complete' : 'st-rejected'
                                }`}
                              >
                                {side || '—'}
                              </span>
                            </td>
                            <td className="num">{qty}</td>
                            <td className="num">₹{fillPrice.toFixed(2)}</td>
                            <td className="num">₹{charges.toFixed(2)}</td>
                            <td
                              className={`num ${
                                Number(computedPnl || 0) > 0
                                  ? 'pos-text'
                                  : Number(computedPnl || 0) < 0
                                  ? 'neg-text'
                                  : ''
                              }`}
                            >
                              {computedPnl != null
                                ? `${Number(computedPnl) >= 0 ? '+' : ''}₹${Number(
                                    computedPnl
                                  ).toFixed(2)}`
                                : 'Open'}
                            </td>
                            <td>{reason}</td>
                          </tr>
                        );
                      });
                    })()}
                  </tbody>
                </table>
              </div>
            </section>
          )}

          {/* Stored Backtest Runs */}
          <section className="panel">
            <div className="panel-header">
              <h3>Recent Backtest History</h3>
            </div>
            {btHistory.length === 0 ? (
              <p className="subtitle" style={{ marginBottom: 0 }}>
                No saved backtests yet. Run one above to benchmark your strategy.
              </p>
            ) : (
              <div className="table-wrapper orders-scroll">
                <table className="signals-table">
                  <thead>
                    <tr>
                      <th>Run ID</th>
                      <th>Strategy</th>
                      <th>Symbol</th>
                      <th>Source</th>
                      <th>Interval</th>
                      <th className="num">Net P&amp;L</th>
                      <th className="num">Win Rate</th>
                      <th className="num">Max DD</th>
                      <th>Created</th>
                    </tr>
                  </thead>
                  <tbody>
                    {btHistory.map((r) => {
                      const m = r.metrics || r;
                      const isSelected = activeRun?.run_id === r.run_id;
                      return (
                        <tr
                          key={r.run_id}
                          style={{
                            cursor: 'pointer',
                            background: isSelected ? 'var(--bg-surface-hover)' : undefined,
                          }}
                          onClick={() => handleSelectRun(r.run_id)}
                        >
                          <td className="ticker-cell">
                            {r.run_id} {isSelected && <span className="sub-tag">Viewing</span>}
                          </td>
                          <td>{r.strategy_id}</td>
                          <td>
                            {r.exchange}:{r.tradingsymbol}
                          </td>
                          <td>
                            <span
                              className={`status-pill ${
                                r.data_source === 'local_ticks' ? 'st-complete' : 'st-open'
                              }`}
                            >
                              {r.data_source === 'local_ticks' ? 'LOCAL TICKS' : 'KITE'}
                            </span>
                          </td>
                          <td>
                            {r.interval} ({r.days}d)
                          </td>
                          <td
                            className={`num ${
                              Number(m.net_pnl || 0) >= 0 ? 'pos-text' : 'neg-text'
                            }`}
                          >
                            ₹{Number(m.net_pnl || 0).toFixed(2)}
                          </td>
                          <td className="num">{m.win_rate_pct ?? 0}%</td>
                          <td className="num">
                            {m.max_drawdown_pct != null
                              ? `${Number(m.max_drawdown_pct).toFixed(2)}%`
                              : '—'}
                          </td>
                          <td>{formatIst(r.created_at)}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        </>
      )}

      {/* ==================== SUB-VIEW 2: CRASH RECOVERY & DRIFT ==================== */}
      {subView === 'recovery' && (
        <>
          <section className="panel">
            <div className="panel-header">
              <div>
                <h3>Crash Recovery &amp; State Reconciliation</h3>
                <p className="subtitle" style={{ marginBottom: 0 }}>
                  Detects unclean container restarts and verifies SQLite ledger vs. Zerodha positions.
                </p>
              </div>
              <button
                type="button"
                className="btn-generate"
                onClick={handleManualReconcile}
                disabled={reconciling}
              >
                {reconciling ? 'Reconciling...' : 'Run Recovery Check Now'}
              </button>
            </div>

            {recoveryStatus && (
              <div className="profile-grid">
                <div className="info-box">
                  <div className="info-label">Last Shutdown State</div>
                  <div
                    className={`info-value ${
                      recoveryStatus.unclean_shutdown ? 'neg-text' : 'pos-text'
                    }`}
                  >
                    {recoveryStatus.unclean_shutdown
                      ? 'UNCLEAN (Crash/Kill)'
                      : 'Clean Shutdown'}
                  </div>
                  <div className="kpi-sub">
                    Trigger: {recoveryStatus.last_trigger || 'BOOT'}
                  </div>
                </div>

                <div className="info-box">
                  <div className="info-label">Ledger Drift Status</div>
                  <div
                    className={`info-value ${
                      recoveryStatus.has_drift ? 'neg-text' : 'pos-text'
                    }`}
                  >
                    {recoveryStatus.has_drift ? 'DRIFT DETECTED' : 'Zero Drift'}
                  </div>
                  <div className="kpi-sub">
                    Last Checked: {formatIst(recoveryStatus.last_checked_at)}
                  </div>
                </div>
                <div className="info-box">
                  <div className="info-label">Strategies Restored</div>
                  <div className="info-value">
                    {recoveryStatus.restored_strategies ?? 0}
                  </div>
                  <div className="kpi-sub">Auto-paused if drift breached</div>
                </div>
              </div>
            )}
          </section>

          <section className="panel">
            <div className="panel-header">
              <h3>Recovery Audit Log</h3>
            </div>
            {recoveryLogs.length === 0 ? (
              <p className="subtitle" style={{ marginBottom: 0 }}>
                No recovery snapshots recorded yet.
              </p>
            ) : (
              <div className="table-wrapper orders-scroll">
                <table className="signals-table">
                  <thead>
                    <tr>
                      <th>Time (IST)</th>
                      <th>Trigger</th>
                      <th>Shutdown</th>
                      <th>Drift</th>
                      <th>Summary</th>
                    </tr>
                  </thead>
                  <tbody>
                    {recoveryLogs.map((log, idx) => (
                      <tr key={log.id ?? idx}>
                        <td>{formatIst(log.created_at || log.timestamp)}</td>
                        <td>
                          <span className="badge">{log.trigger_type}</span>
                        </td>
                        <td>
                          <span
                            className={`status-pill ${
                              log.unclean_shutdown ? 'st-rejected' : 'st-complete'
                            }`}
                          >
                            {log.unclean_shutdown ? 'UNCLEAN' : 'CLEAN'}
                          </span>
                        </td>
                        <td>
                          <span
                            className={`status-pill ${
                              log.has_drift ? 'st-rejected' : 'st-complete'
                            }`}
                          >
                            {log.has_drift ? 'DRIFT' : 'SYNCED'}
                          </span>
                        </td>
                        <td>{log.summary || log.details || '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        </>
      )}

      {/* ==================== SUB-VIEW 3: PAPER BURN-IN GATE ==================== */}
      {subView === 'burnin' && (
        <section className="panel">
          <div className="panel-header">
            <div>
              <h3>Paper Burn-In Readiness Checklist</h3>
              <p className="subtitle" style={{ marginBottom: 0 }}>
                Automated go-live safety gate tracking multi-day PAPER execution discipline before switching to LIVE capital.
              </p>
            </div>
            <div className="scan-summary">
              Passed: <strong>{passedGates} / {burnInChecks.length}</strong>
            </div>
          </div>

          <div className="burnin-list">
            {burnInChecks.map((item, idx) => (
              <div key={idx} className="burnin-row">
                <div>
                  <div style={{ fontWeight: 600 }}>{item.label}</div>
                  <div className="kpi-sub">{item.current}</div>
                </div>
                <span
                  className={`status-pill ${
                    item.passed ? 'st-complete' : 'st-open'
                  }`}
                >
                  {item.passed ? 'PASSED' : 'IN PROGRESS'}
                </span>
              </div>
            ))}
          </div>
        </section>
      )}
    </div>
  );
}
