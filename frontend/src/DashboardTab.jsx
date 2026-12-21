import { useState, useEffect, useRef, useCallback } from 'react';

const generateUUID = () =>
  typeof crypto !== 'undefined' && crypto.randomUUID
    ? crypto.randomUUID()
    : `ord-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`;

const getIstStartOfDayMs = (daysAgo = 0) => {
  const istNow = new Date(
    new Date().toLocaleString('en-US', { timeZone: 'Asia/Kolkata' })
  );
  istNow.setHours(0, 0, 0, 0);
  return istNow.getTime() - daysAgo * 24 * 60 * 60 * 1000;
};

const toIstTimestampMs = (isoStr) => {
  if (!isoStr) return 0;
  return new Date(
    new Date(isoStr).toLocaleString('en-US', { timeZone: 'Asia/Kolkata' })
  ).getTime();
};

export default function DashboardTab({
  apiBase = 'http://localhost:8000/api',
  mockStatus = { available: false, enabled: false },
  externalTradingMode,
  onModeChanged,
}) {

  const wsUrl = apiBase.replace(/^http/, 'ws').replace(/\/api\/?$/, '') + '/ws/ticks';

  const [dashboard, setDashboard] = useState(null);
  const [ticks, setTicks] = useState({});
  const [wsConnected, setWsConnected] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [reconcileResult, setReconcileResult] = useState(null);
  const [reconciling, setReconciling] = useState(false);
  const [showClosedPositions, setShowClosedPositions] = useState(false);
  const [positionsView, setPositionsView] = useState('LIVE'); // 'LIVE' | 'HISTORY'
  const [ordersRange, setOrdersRange] = useState('7D'); // 'TODAY' | '7D'
  const [pnlHistory, setPnlHistory] = useState([]);
  const [loadingHistory, setLoadingHistory] = useState(false);

  const fetchPnlHistory = useCallback(async () => {
    setLoadingHistory(true);
    try {
      const modeParam = dashboard?.trading_mode ? `?mode=${dashboard.trading_mode}` : '';
      const res = await fetch(`${apiBase}/pnl/history${modeParam}`);
      if (res.ok) {
        const data = await res.json();
        setPnlHistory(data.history || []);
      }
    } catch {
      // Ignore history fetch error
    } finally {
      setLoadingHistory(false);
    }
  }, [apiBase, dashboard?.trading_mode]);

  useEffect(() => {
    if (positionsView === 'HISTORY') {
      fetchPnlHistory();
    }
  }, [positionsView, fetchPnlHistory]);

  // Quick Order Ticket state
  const [searchQuery, setSearchQuery] = useState('');
  const [searchResults, setSearchResults] = useState([]);
  const [selectedInst, setSelectedInst] = useState(null);
  const [selectedLtp, setSelectedLtp] = useState(null);
  const [txType, setTxType] = useState('BUY');
  const [orderType, setOrderType] = useState('MARKET');
  const [product, setProduct] = useState('MIS');
  const [quantity, setQuantity] = useState(1);
  const [price, setPrice] = useState('');
  const [submittingOrder, setSubmittingOrder] = useState(false);
  const [orderFeedback, setOrderFeedback] = useState(null);

  const wsRef = useRef(null);

  const fetchDashboard = useCallback(async () => {
    try {
      const res = await fetch(`${apiBase}/dashboard`);
      if (!res.ok) throw new Error(`Dashboard error (${res.status})`);
      const data = await res.json();
      setDashboard(data);
      setError('');
    } catch (err) {
      setError(err.message || 'Failed to load dashboard');
    } finally {
      setLoading(false);
    }
  }, [apiBase]);

  useEffect(() => {
    fetchDashboard();
    const timer = setInterval(fetchDashboard, 15000);
    return () => clearInterval(timer);
  }, [fetchDashboard]);

  useEffect(() => {
  if (externalTradingMode && dashboard?.trading_mode && externalTradingMode !== dashboard.trading_mode) {
    fetchDashboard();
  }
  }, [externalTradingMode, dashboard?.trading_mode, fetchDashboard]);

  // WebSocket live tick stream (/ws/ticks)
  useEffect(() => {
    let isMounted = true;
    let reconnectTimer = null;
    let pingTimer = null;
    const connectWs = () => {
      if (!isMounted) return;
      const ws = new WebSocket(wsUrl);
      wsRef.current = ws;

      ws.onopen = () => {
        if (!isMounted) return;
        setWsConnected(true);
        pingTimer = setInterval(() => {
          if (ws.readyState === WebSocket.OPEN) ws.send('ping');
        }, 25000);
      };

      ws.onmessage = (event) => {
        if (!isMounted || event.data === 'pong') return;
        try {
          const msg = JSON.parse(event.data);
          if (msg.type === 'snapshot' && msg.data) {
            setTicks(msg.data);
          } else if (msg.type === 'ticks' && msg.data) {
            setTicks((prev) => ({ ...prev, ...msg.data }));
          }
        } catch {
          // Ignore malformed frame
        }
      };

      ws.onclose = () => {
        if (!isMounted) return;
        setWsConnected(false);
        clearInterval(pingTimer);
        reconnectTimer = setTimeout(connectWs, 3000);
      };

      ws.onerror = () => ws.close();
    };

    connectWs();

    return () => {
      isMounted = false;
      clearInterval(pingTimer);
      clearTimeout(reconnectTimer);
      if (wsRef.current) wsRef.current.close();
    };
  }, [wsUrl]);

  // Instrument autocomplete search
  useEffect(() => {
    if (!searchQuery || searchQuery.trim().length < 2) {
      setSearchResults([]);
      return;
    }
    const timer = setTimeout(async () => {
      try {
        const res = await fetch(
          `${apiBase}/instruments/search?q=${encodeURIComponent(searchQuery.trim())}&limit=10`
        );
        if (res.ok) {
          const data = await res.json();
          setSearchResults(data.results || []);
        }
      } catch {
        // Ignore search error
      }
    }, 250);
    return () => clearTimeout(timer);
  }, [searchQuery, apiBase]);

  const handleSelectInstrument = async (inst) => {
    setSelectedInst(inst);
    setSelectedLtp(null);
    setSearchQuery(`${inst.exchange}:${inst.tradingsymbol}`);
    setSearchResults([]);
    setQuantity(inst.lot_size || 1);
    setOrderFeedback(null);

    try {
      const res = await fetch(
        `${apiBase}/market/quote?exchange=${encodeURIComponent(
          inst.exchange
        )}&tradingsymbol=${encodeURIComponent(inst.tradingsymbol)}&token=${
          inst.instrument_token
        }`
      );
      if (res.ok) {
        const data = await res.json();
        if (data.ltp) setSelectedLtp(Number(data.ltp));
      }
    } catch {
      // Ignore quote error
    }
  };

  const handleModeToggle = async (targetMode) => {
    if (!dashboard || dashboard.trading_mode === targetMode) return;
    if (targetMode === 'LIVE') {
      const confirmed = window.confirm(
        'WARNING: Switching to LIVE mode will route real-money orders to Zerodha Kite.\n\nAre you sure you want to enable LIVE trading?'
      );
      if (!confirmed) return;
    }

    try {
      const res = await fetch(`${apiBase}/system/mode`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ mode: targetMode }),
      });
      if (!res.ok) throw new Error('Failed to switch trading mode');
      const data = await res.json();
      if (onModeChanged && data.trading_mode) onModeChanged(data.trading_mode);
      await fetchDashboard();
    } catch (err) {
      alert(err.message);
    }
  };

  const handleReconcile = async () => {
    setReconciling(true);
    try {
      const res = await fetch(`${apiBase}/reconcile`, { method: 'POST' });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Reconciliation failed');
      setReconcileResult(data);
      await fetchDashboard();
    } catch (err) {
      alert(err.message);
    } finally {
      setReconciling(false);
    }
  };

  const [importing, setImporting] = useState(false);

  const handleImportPositions = async () => {
    setImporting(true);
    try {
      const res = await fetch(`${apiBase}/reconcile/import`, { method: 'POST' });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Import failed');
      setReconcileResult(data.reconcile);
      await fetchDashboard();
    } catch (err) {
      alert(err.message);
    } finally {
      setImporting(false);
    }
  };

  const handlePlaceOrder = async (e) => {
    e.preventDefault();
    if (!selectedInst) {
      setOrderFeedback({
        type: 'error',
        text: 'Select an instrument from the search dropdown first.',
      });
      return;
    }

    setSubmittingOrder(true);
    setOrderFeedback(null);

    try {
      const payload = {
        client_order_id: generateUUID(),
        strategy_id: 'MANUAL',
        exchange: selectedInst.exchange,
        tradingsymbol: selectedInst.tradingsymbol,
        transaction_type: txType,
        quantity: Number(quantity),
        order_type: orderType,
        product,
        price: orderType === 'LIMIT' ? Number(price || 0) : 0,
      };

      const res = await fetch(`${apiBase}/orders`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Order rejected');

      setOrderFeedback({
        type: 'success',
        text: `${data.mode} ${data.transaction_type} ${data.quantity} ${data.tradingsymbol} → ${data.status} (${data.broker_order_id})`,
      });
      await fetchDashboard();
    } catch (err) {
      setOrderFeedback({ type: 'error', text: err.message });
    } finally {
      setSubmittingOrder(false);
    }
  };

  if (loading && !dashboard) {
    return <div className="panel">Loading OMS & Live Market Dashboard...</div>;
  }
  if (error && !dashboard) {
    return (
      <div className="panel">
        <div className="error-banner">{error}</div>
        <button className="btn-generate" onClick={fetchDashboard}>
          Retry
        </button>
      </div>
    );
  }

  const isLive = dashboard?.trading_mode === 'LIVE';
  const margins = dashboard?.margins || {};
  const positions = dashboard?.positions || [];
  const rawOrders = dashboard?.orders || [];
  const ordersCutoffMs = getIstStartOfDayMs(ordersRange === 'TODAY' ? 0 : 6);
  const orders = rawOrders.filter(
    (ord) => ord.created_at && toIstTimestampMs(ord.created_at) >= ordersCutoffMs
  );
  const auditEvents = dashboard?.audit_events || [];
  const indexTokens = [
    { token: '256265', label: 'NIFTY 50' },
    { token: '260105', label: 'NIFTY BANK' },
  ];

  const totalUnrealized = positions.reduce(
    (acc, p) => acc + Number(p.unrealized_pnl || 0),
    0
  );
  const totalRealized = positions.reduce(
    (acc, p) => acc + Number(p.realized_pnl || 0),
    0
  );

  return (
    <div className="oms-dashboard">
      {/* Top Control & Ticker Strip */}
      <div className="oms-topbar">
        <div className="ticker-strip">
          {indexTokens.map(({ token, label }) => {
            const t = ticks[token];
            return (
              <div key={token} className="ticker-pill">
                <span className="ticker-name">{label}</span>
                <span className="ticker-ltp">
                  {t
                    ? `₹${Number(t.ltp).toLocaleString('en-IN', {
                        minimumFractionDigits: 2,
                      })}`
                    : '—'}
                </span>
                {t && (
                  <span className={t.change >= 0 ? 'pos-text' : 'neg-text'}>
                    {t.change >= 0 ? '+' : ''}
                    {Number(t.change).toFixed(2)}%
                  </span>
                )}
              </div>
            );
          })}
          <span className={`ws-badge ${wsConnected ? 'ws-on' : 'ws-off'}`}>
            {wsConnected ? '● Stream Live' : '○ Reconnecting'}
          </span>
        </div>

        <div className="mode-controls">
          <div className="mode-switch">
            {['PAPER', 'MOCK', 'LIVE'].map((m) => {
              const isMockLocked =
                m === 'MOCK' && (!mockStatus?.available || !mockStatus?.enabled);
              const activeClass =
                dashboard?.trading_mode === m
                  ? m === 'PAPER'
                    ? 'active-paper'
                    : m === 'MOCK'
                    ? 'active-mock'
                    : 'active-live'
                  : '';

              return (
                <button
                  key={m}
                  type="button"
                  disabled={isMockLocked}
                  className={activeClass}
                  title={
                    isMockLocked
                      ? !mockStatus?.available
                        ? 'Mock Broker container is offline'
                        : 'Enable Mock API in Mock Lab tab first'
                      : `Switch to ${m} mode`
                  }
                  onClick={() => handleModeToggle(m)}
                >
                  {m}
                </button>
              );
            })}
          </div>
          <button
            type="button"
            className="btn-logout"
            onClick={handleReconcile}
            disabled={reconciling}
          >
            {reconciling ? 'Reconciling...' : 'Reconcile Broker'}
          </button>
        </div>
      </div>

      {/* Reconciliation Result Banner */}
      {reconcileResult && (
        <div
          className={`reconcile-banner ${
            reconcileResult.is_clean ? 'banner-ok' : 'banner-warn'
          }`}
        >
          <div>
            <strong>
              {reconcileResult.is_clean
                ? '✓ Broker & Local OMS Positions Match 1:1'
                : `⚠️ Reconciliation Flagged ${reconcileResult.position_mismatches.length} Position Mismatch(es) & ${reconcileResult.untracked_broker_orders} External Order(s)`}
            </strong>
            {!reconcileResult.is_clean && (
              <div className="mismatch-list">
                {reconcileResult.position_mismatches.map((m) => (
                  <span
                    key={`${m.exchange}-${m.tradingsymbol}`}
                    className="mismatch-chip"
                  >
                    {m.tradingsymbol}: Broker {m.broker_qty} vs Local {m.local_qty}
                  </span>
                ))}
              </div>
            )}
            {!reconcileResult.is_clean && (
              <div style={{ marginTop: '0.65rem' }}>
                <button
                  type="button"
                  className="btn-logout"
                  onClick={handleImportPositions}
                  disabled={importing}
                >
                  {importing
                    ? 'Importing into LIVE Positions...'
                    : 'Import Broker Positions into LIVE OMS'}
                </button>
              </div>
            )}
          </div>
          <button
            type="button"
            className="banner-close"
            onClick={() => setReconcileResult(null)}
          >
            ✕
          </button>
        </div>
      )}

      {/* KPI Summary Cards */}
      <div className="profile-grid" style={{ marginTop: 0 }}>
        <div className="info-box">
          <div className="info-label">Available Cash</div>
          <div className="info-value">
            ₹
            {Number(margins.available_cash || 0).toLocaleString('en-IN', {
              maximumFractionDigits: 2,
            })}
          </div>
          <div className="kpi-sub">
            Net Margin: ₹
            {Number(margins.net || 0).toLocaleString('en-IN', {
              maximumFractionDigits: 0,
            })}
          </div>
        </div>

        <div className="info-box">
          <div className="info-label">{dashboard.trading_mode} Total P&L</div>
          <div
            className={`info-value ${
              totalRealized + totalUnrealized >= 0 ? 'pos-text' : 'neg-text'
            }`}
          >
            {totalRealized + totalUnrealized >= 0 ? '+' : ''}₹
            {(totalRealized + totalUnrealized).toFixed(2)}
          </div>
          <div className="kpi-sub">
            Realized: ₹{totalRealized.toFixed(2)} • Unrealized: ₹
            {totalUnrealized.toFixed(2)}
          </div>
        </div>

        <div className="info-box">
          <div className="info-label">KiteTicker Feed</div>
          <div className="info-value">
            {dashboard.websocket?.connected ? 'Connected' : 'Off-Market / Idle'}
          </div>
          <div className="kpi-sub">
            {dashboard.websocket?.subscribed_count || 0} subscribed •{' '}
            {dashboard.websocket?.cached_ticks || 0} cached
          </div>
        </div>

        <div className="info-box">
          <div className="info-label">Instrument Master</div>
          <div className="info-value">
            {Number(dashboard.instruments?.total_instruments || 0).toLocaleString()}
          </div>
          <div className="kpi-sub">
            Synced: {dashboard.instruments?.synced_date || 'Pending'}
          </div>
        </div>
      </div>
      {/* Main Workspace: Quick Order Ticket + Positions */}
      <div className="oms-workspace">
        <section className="panel">
          <h3 style={{ marginBottom: '0.9rem' }}>
            Quick Order Ticket ({dashboard.trading_mode})
          </h3>
          <form onSubmit={handlePlaceOrder}>
            <div className="form-group autocomplete-wrap">
              <label>Instrument Search (NSE / NFO)</label>
              <input
                type="text"
                placeholder="Type INFY, NIFTY, BANKNIFTY..."
                value={searchQuery}
                onChange={(e) => {
                  setSearchQuery(e.target.value);
                  setSelectedInst(null);
                }}
              />
              {searchResults.length > 0 && (
                <ul className="autocomplete-list">
                  {searchResults.map((item) => (
                    <li
                      key={item.instrument_token}
                      onClick={() => handleSelectInstrument(item)}
                    >
                      <strong>{item.tradingsymbol}</strong>
                      <span>
                        {item.exchange} • Lot: {item.lot_size}
                      </span>
                    </li>
                  ))}
                </ul>
              )}
            </div>

            {selectedInst && (() => {
              const liveTick = ticks[String(selectedInst.instrument_token)];
              const displayLtp = liveTick ? Number(liveTick.ltp) : selectedLtp;
              const estValue = displayLtp ? displayLtp * Number(quantity || 0) : null;

              return (
                <div className="selected-inst-meta">
                  <div>
                    Token: <code>{selectedInst.instrument_token}</code> • Lot Size:{' '}
                    <strong>{selectedInst.lot_size}</strong> • Tick:{' '}
                    {selectedInst.tick_size}
                  </div>
                  <div style={{ marginTop: '0.25rem' }}>
                    LTP:{' '}
                    <strong>
                      {displayLtp != null
                        ? `₹${displayLtp.toLocaleString('en-IN', {
                            minimumFractionDigits: 2,
                          })}`
                        : 'Fetching...'}
                    </strong>
                    {estValue != null && (
                      <span>
                        {' '}
                        • Est. Value: ₹
                        {estValue.toLocaleString('en-IN', {
                          maximumFractionDigits: 2,
                        })}
                      </span>
                    )}
                  </div>
                </div>
              );
            })()}

            <div className="oms-form-row">
              <div className="form-group">
                <label>Side</label>
                <select
                  className="oms-select"
                  value={txType}
                  onChange={(e) => setTxType(e.target.value)}
                >
                  <option value="BUY">BUY</option>
                  <option value="SELL">SELL</option>
                </select>
              </div>
              <div className="form-group">
                <label>Product</label>
                <select
                  className="oms-select"
                  value={product}
                  onChange={(e) => setProduct(e.target.value)}
                >
                  <option value="MIS">MIS (Intraday)</option>
                  <option value="NRML">NRML (Overnight)</option>
                  <option value="CNC">CNC (Delivery)</option>
                </select>
              </div>
            </div>
            <div className="oms-form-row">
              <div className="form-group">
                <label>Order Type</label>
                <select
                  className="oms-select"
                  value={orderType}
                  onChange={(e) => setOrderType(e.target.value)}
                >
                  <option value="MARKET">MARKET</option>
                  <option value="LIMIT">LIMIT</option>
                </select>
              </div>
              <div className="form-group">
                <label>Quantity</label>
                <input
                  type="number"
                  min={selectedInst?.lot_size || 1}
                  step={selectedInst?.lot_size || 1}
                  value={quantity}
                  onChange={(e) => setQuantity(e.target.value)}
                />
              </div>
            </div>
            {orderType === 'LIMIT' && (
              <div className="form-group">
                <label>Limit Price (₹)</label>
                <input
                  type="number"
                  step="0.05"
                  value={price}
                  onChange={(e) => setPrice(e.target.value)}
                  required
                />
              </div>
            )}

            <button
              type="submit"
              disabled={submittingOrder}
              className={`btn-primary ${txType === 'BUY' ? 'btn-buy' : 'btn-sell'}`}
            >
              {submittingOrder
                ? 'Submitting...'
                : `${txType} ${
                    selectedInst ? selectedInst.tradingsymbol : 'Order'
                  } (${dashboard.trading_mode})`}
            </button>

            {orderFeedback && (
              <div
                className={`order-feedback ${
                  orderFeedback.type === 'error' ? 'fb-err' : 'fb-ok'
                }`}
              >
                {orderFeedback.text}
              </div>
            )}
          </form>
        </section>

        <section className="panel">
          <div className="panel-header">
            <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
              <h3 style={{ margin: 0 }}>
                {positionsView === 'LIVE'
                  ? `Positions (${dashboard.trading_mode})`
                  : `Daily P&L History (${dashboard.trading_mode})`}
              </h3>
              <div className="mode-switch" style={{ marginLeft: '0.5rem' }}>
                <button
                  type="button"
                  className={positionsView === 'LIVE' ? 'active-paper' : ''}
                  onClick={() => setPositionsView('LIVE')}
                >
                  Today
                </button>
                <button
                  type="button"
                  className={positionsView === 'HISTORY' ? 'active-paper' : ''}
                  onClick={() => setPositionsView('HISTORY')}
                >
                  History
                </button>
              </div>
            </div>

            <div style={{ display: 'flex', alignItems: 'center', gap: '0.65rem' }}>
              {positionsView === 'LIVE' && (
                <label
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: '0.35rem',
                    fontSize: '0.8rem',
                    color: 'var(--text-secondary)',
                    cursor: 'pointer',
                  }}
                >
                  <input
                    type="checkbox"
                    checked={showClosedPositions}
                    onChange={(e) => setShowClosedPositions(e.target.checked)}
                  />
                  Show closed (0 qty)
                </label>
              )}
              <button
                type="button"
                className="btn-logout"
                onClick={positionsView === 'LIVE' ? fetchDashboard : fetchPnlHistory}
              >
                Refresh
              </button>
            </div>
          </div>

          {positionsView === 'HISTORY' ? (
            loadingHistory ? (
              <p className="subtitle">Loading historical daily P&amp;L...</p>
            ) : pnlHistory.length === 0 ? (
              <p className="subtitle">
                No completed {dashboard.trading_mode} trade history found.
              </p>
            ) : (
              <div className="table-wrapper">
                <table className="signals-table">
                  <thead>
                    <tr>
                      <th style={{ whiteSpace: 'nowrap' }}>Date (IST)</th>
                      <th className="num">Trades</th>
                      <th className="num" style={{ whiteSpace: 'nowrap' }}>W / L</th>
                      <th>Contracts</th>
                      <th className="num" style={{ whiteSpace: 'nowrap' }}>Realized P&amp;L</th>
                    </tr>
                  </thead>
                  <tbody>
                    {pnlHistory.map((day) => {
                      const pnl = Number(day.realized_pnl || 0);
                      return (
                        <tr key={day.date_ist}>
                          <td className="ticker-cell" style={{ whiteSpace: 'nowrap' }}>
                            {day.date_ist}
                          </td>
                          <td className="num">{day.trades_count}</td>
                          <td className="num" style={{ whiteSpace: 'nowrap' }}>
                            <span className="pos-text">{day.winning_exits}</span> /{' '}
                            <span className="neg-text">{day.losing_exits}</span>
                          </td>
                          <td style={{ fontSize: '0.8rem', color: 'var(--text-secondary)' }}>
                            {(day.symbols || []).join(', ')}
                          </td>
                          <td
                            className={`num ${pnl >= 0 ? 'pos-text' : 'neg-text'}`}
                            style={{ whiteSpace: 'nowrap' }}
                          >
                            <strong>
                              {pnl >= 0 ? '+' : ''}₹{pnl.toFixed(2)}
                            </strong>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )
          ) : (
            (() => {
              const visiblePositions = showClosedPositions
                ? positions
                : positions.filter((p) => Number(p.net_qty) !== 0);

              if (visiblePositions.length === 0) {
                return (
                  <p className="subtitle">
                    No open {dashboard.trading_mode} positions.
                  </p>
                );
              }

              return (
                <div className="table-wrapper">
                  <table className="signals-table">
                    <thead>
                      <tr>
                        <th>Symbol</th>
                        <th>Prod</th>
                        <th className="num">Qty</th>
                        <th className="num">Avg</th>
                        <th className="num">LTP</th>
                        <th className="num">Total P&amp;L</th>
                      </tr>
                    </thead>
                    <tbody>
                      {visiblePositions.map((pos) => {
                        const liveTick = ticks[String(pos.instrument_token)];
                        const ltp = liveTick ? Number(liveTick.ltp) : Number(pos.ltp);
                        const unrealized =
                          pos.net_qty !== 0
                            ? (ltp - Number(pos.avg_price)) * Number(pos.net_qty)
                            : 0;
                        const totalPnl = Number(pos.realized_pnl) + unrealized;
                        return (
                          <tr key={pos.id}>
                            <td className="ticker-cell">
                              {pos.tradingsymbol}{' '}
                              <span className="sub-tag">{pos.exchange}</span>
                            </td>
                            <td>{pos.product}</td>
                            <td
                              className={`num ${
                                pos.net_qty > 0
                                  ? 'pos-text'
                                  : pos.net_qty < 0
                                  ? 'neg-text'
                                  : ''
                              }`}
                            >
                              {pos.net_qty}
                            </td>
                            <td className="num">₹{Number(pos.avg_price).toFixed(2)}</td>
                            <td className="num">₹{ltp.toFixed(2)}</td>
                            <td
                              className={`num ${
                                totalPnl >= 0 ? 'pos-text' : 'neg-text'
                              }`}
                            >
                              <strong>
                                {totalPnl >= 0 ? '+' : ''}₹{totalPnl.toFixed(2)}
                              </strong>
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              );
            })()
          )}
        </section>
      </div>

      {/* Bottom Section: Recent Orders */}
      <section className="panel" style={{ marginTop: '1rem' }}>
        <div className="panel-header" style={{ marginBottom: '0.9rem' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
            <h3 style={{ margin: 0 }}>
              Recent Orders ({dashboard.trading_mode}) [{orders.length}]
            </h3>
            <div className="mode-switch" style={{ marginLeft: '0.5rem' }}>
              <button
                type="button"
                className={ordersRange === 'TODAY' ? 'active-paper' : ''}
                onClick={() => setOrdersRange('TODAY')}
              >
                Today
              </button>
              <button
                type="button"
                className={ordersRange === '7D' ? 'active-paper' : ''}
                onClick={() => setOrdersRange('7D')}
              >
                7 Days
              </button>
            </div>
          </div>
        </div>
        {orders.length === 0 ? (
          <p className="subtitle">
            No orders placed in {dashboard.trading_mode} mode{' '}
            {ordersRange === 'TODAY' ? 'today' : 'in the last 7 days'}.
          </p>
        ) : (
          <div
            className="table-wrapper orders-scroll"
            style={{ maxHeight: '420px', overflowY: 'auto' }}
          >
            <table className="signals-table">
              <thead>
                <tr>
                  <th>{ordersRange === 'TODAY' ? 'Time (IST)' : 'Date & Time (IST)'}</th>
                  <th>Symbol</th>
                  <th>Side</th>
                  <th className="num">Qty</th>
                  <th className="num">Fill</th>
                  <th>Status</th>
                </tr>
              </thead>
              <tbody>
                {orders.map((ord) => (
                  <tr key={ord.client_order_id}>
                    <td
                      style={{
                        color: 'var(--text-secondary)',
                        fontSize: '0.8rem',
                        whiteSpace: 'nowrap',
                      }}
                    >
                      {ord.created_at
                        ? ordersRange === 'TODAY'
                          ? new Date(ord.created_at).toLocaleTimeString('en-IN', {
                              timeZone: 'Asia/Kolkata',
                              hour: '2-digit',
                              minute: '2-digit',
                              second: '2-digit',
                            })
                          : new Date(ord.created_at).toLocaleString('en-IN', {
                              timeZone: 'Asia/Kolkata',
                              day: '2-digit',
                              month: 'short',
                              hour: '2-digit',
                              minute: '2-digit',
                              second: '2-digit',
                            })
                        : '—'}
                    </td>
                    <td className="ticker-cell">{ord.tradingsymbol}</td>
                    <td
                      className={
                        ord.transaction_type === 'BUY' ? 'pos-text' : 'neg-text'
                      }
                    >
                      {ord.transaction_type}
                    </td>
                    <td className="num">
                      {ord.filled_qty}/{ord.quantity}
                    </td>
                    <td className="num">
                      {ord.average_price > 0
                        ? `₹${Number(ord.average_price).toFixed(2)}`
                        : '—'}
                    </td>
                    <td>
                      <span
                        className={`status-pill st-${ord.status.toLowerCase()}`}
                      >
                        {ord.status}
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}
