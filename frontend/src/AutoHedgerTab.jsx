import { useState, useEffect, useCallback } from 'react';

export default function AutoHedgerTab({
  apiBase,
  mockStatus = { available: false, enabled: false },
}) {
const [mode, setMode] = useState('PAPER');
const [manualOverride, setManualOverride] = useState(false);

const syncBackendMode = useCallback(() => {
  if (manualOverride) return;
  fetch(`${apiBase}/system/mode`)
    .then((r) => (r.ok ? r.json() : null))
    .then((d) => {
      const active = d?.trading_mode || d?.mode;
      if (active) setMode(active);
    })
    .catch(() => {});
}, [apiBase, manualOverride]);


useEffect(() => {
  syncBackendMode();
}, [syncBackendMode]);


  const [exposure, setExposure] = useState(null);
  const [status, setStatus] = useState(null);
  const [events, setEvents] = useState([]);
  const [configForm, setConfigForm] = useState(null);

  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [triggering, setTriggering] = useState(false);
  const [feedback, setFeedback] = useState({ type: '', text: '' });

  const fetchAll = useCallback(async () => {
    syncBackendMode();
    try {
      const [expRes, stRes, evRes] = await Promise.all([
        fetch(`${apiBase}/greeks/exposure?mode=${mode}`),
        fetch(`${apiBase}/hedger/status`),
        fetch(`${apiBase}/hedger/events?mode=${mode}&limit=30`),
      ]);

      if (expRes.ok) {
        const expData = await expRes.json();
        setExposure(expData);
      }
      if (stRes.ok) {
        const stData = await stRes.json();
        setStatus(stData);
        setConfigForm((prev) =>
          prev
            ? { ...prev, enabled: stData.config?.enabled ?? prev.enabled }
            : stData.config
        );
      }
      if (evRes.ok) {
        const evData = await evRes.json();
        setEvents(evData.events || evData || []);
      }
    } catch (err) {
      setFeedback({ type: 'err', text: `Failed to load hedger data: ${err.message}` });
    } finally {
      setLoading(false);
    }
  }, [apiBase, mode]);

  useEffect(() => {
    fetchAll();
    const timer = setInterval(fetchAll, 3000);
    return () => clearInterval(timer);
  }, [fetchAll]);

  const handleToggleEnabled = async () => {
    if (!configForm) return;
    const nextEnabled = !configForm.enabled;
    setSaving(true);
    setFeedback({ type: '', text: '' });
    try {
      const res = await fetch(`${apiBase}/hedger/config`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...configForm, enabled: nextEnabled }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Failed to toggle AutoHedger');
      setConfigForm(data.config || { ...configForm, enabled: nextEnabled });
      if (nextEnabled) setManualOverride(false);
      setFeedback({
        type: 'ok',
        text: `AutoHedger ${nextEnabled ? 'ENABLED' : 'DISABLED'}.`,
      });
      fetchAll();
    } catch (err) {
      setFeedback({ type: 'err', text: err.message });
    } finally {
      setSaving(false);
    }
  };

  const handleSaveConfig = async (e) => {
    e.preventDefault();
    if (!configForm) return;
    setSaving(true);
    setFeedback({ type: '', text: '' });
    try {
      const payload = {
        ...configForm,
      max_net_delta_lots: Number(configForm.max_net_delta_lots),
      target_net_delta_lots: Number(configForm.target_net_delta_lots ?? configForm.target_delta_lots ?? 0.5),
      hedge_wing_offset_strikes: Number(configForm.hedge_wing_offset_strikes ?? configForm.otm_offset_strikes ?? 4),
      cooldown_seconds: Number(configForm.cooldown_seconds),
      };
      const res = await fetch(`${apiBase}/hedger/config`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Failed to save hedger settings');
      setConfigForm(data.config || payload);
      setFeedback({ type: 'ok', text: 'AutoHedger thresholds saved.' });
      fetchAll();
    } catch (err) {
      setFeedback({ type: 'err', text: err.message });
    } finally {
      setSaving(false);
    }
  };

  const handleForceEvaluate = async () => {
    setTriggering(true);
    setFeedback({ type: '', text: '' });
    try {
      const res = await fetch(`${apiBase}/hedger/evaluate`, {
        method: 'POST',
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Evaluation failed');
      const count = data.actions_taken ?? 0;
      setFeedback({
        type: 'ok',
        text:
          count > 0
            ? `AutoHedger executed ${count} protective order(s) in ${mode} mode.`
            : `Portfolio checked (${mode}) — within safety thresholds, 0 hedges needed.`,
      });
      fetchAll();
    } catch (err) {
      setFeedback({ type: 'err', text: err.message });
    } finally {
      setTriggering(false);
    }
  };

  const formatIstTime = (isoStr) => {
    if (!isoStr) return '—';
    const normalized = isoStr.includes('T') ? isoStr : isoStr.replace(' ', 'T') + 'Z';
    const d = new Date(normalized);
    if (Number.isNaN(d.getTime())) return isoStr;
    return d.toLocaleTimeString('en-IN', {
      timeZone: 'Asia/Kolkata',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hour12: false,
    });
  };

  if (loading && !exposure) {
    return <section className="panel">Loading Option Greeks &amp; AutoHedger...</section>;
  }

  const buckets = exposure?.by_underlying || [];
  const legs = exposure?.legs || [];
  const totals = exposure?.totals || {
    net_delta_lots: 0,
    net_gamma: 0,
    net_theta: 0,
    net_vega: 0,
  };

  const isEnabled = Boolean(configForm?.enabled);

  return (
    <div className="oms-dashboard">
      {/* Top Status & Mode Bar */}
      <div className="oms-topbar">
        <div className="ticker-strip">
          <span
            className={`ws-badge ${isEnabled ? 'ws-on' : 'ws-off'}`}
          >
            {isEnabled ? '● AUTO-HEDGER ARMED' : '○ AUTO-HEDGER PAUSED'}
          </span>
          {status?.worker_alive !== undefined && (
            <span className="kpi-sub">
              Worker: <strong>{status.worker_alive ? 'Running' : 'Stopped'}</strong>
            </span>
          )}
          {status?.last_error && (
            <span className="neg-text" style={{ fontSize: '0.8rem' }}>
              Last Error: {status.last_error}
            </span>
          )}
        </div>

        <div className="mode-controls">
          <div
            className="mode-switch"
            title={
              isEnabled
                ? 'Pause AutoHedger first before switching PAPER / MOCK / LIVE view'
                : 'Switch PAPER / MOCK / LIVE exposure view'
            }
            style={isEnabled ? { opacity: 0.6, cursor: 'not-allowed' } : undefined}
          >
            {['PAPER', 'MOCK', 'LIVE'].map((m) => {
              const isMockLocked =
                m === 'MOCK' && (!mockStatus?.available || !mockStatus?.enabled);
              const activeClass =
                mode === m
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
                  disabled={isEnabled || isMockLocked}
                  className={activeClass}
                  title={
                    isMockLocked
                      ? !mockStatus?.available
                        ? 'Mock Broker container is offline'
                        : 'Enable Mock API in Mock Lab tab first'
                      : `View ${m} exposure`
                  }
                  onClick={() => {
                    setManualOverride(true);
                    setMode(m);
                  }}
                >
                  {m}
                </button>
              );
            })}
          </div>
          <button
            type="button"
            className={isEnabled ? 'btn-strat-pause' : 'btn-strat-start'}
            onClick={handleToggleEnabled}
            disabled={saving || !configForm}
          >
            {isEnabled ? 'Pause Hedger' : 'Arm Hedger'}
          </button>

          <button
            type="button"
            className="btn-logout"
            onClick={handleForceEvaluate}
            disabled={triggering}
          >
            {triggering ? 'Checking...' : 'Run Check Now'}
          </button>
        </div>
      </div>

      {feedback.text && (
        <div className={`order-feedback ${feedback.type === 'ok' ? 'fb-ok' : 'fb-err'}`}>
          {feedback.text}
        </div>
      )}

      {/* Portfolio Greeks Summary KPIs */}
      <div className="profile-grid" style={{ marginTop: 0 }}>
        <div className="info-box">
          <div className="info-label">Net Portfolio Delta</div>
          <div
            className={`info-value ${
              Math.abs(Number(totals.net_delta_lots || 0)) >
              Number(configForm?.max_net_delta_lots || 2)
                ? 'neg-text'
                : ''
            }`}
          >
            {Number(totals.net_delta_lots || 0) >= 0 ? '+' : ''}
            {Number(totals.net_delta_lots || 0).toFixed(2)} lots
          </div>
          <div className="kpi-sub">
            Limit: ±{Number(configForm?.max_net_delta_lots || 0).toFixed(2)} lots
          </div>
        </div>

        <div className="info-box">
          <div className="info-label">Net Theta (Daily Decay)</div>
          <div
            className={`info-value ${
              Number(totals.net_theta || 0) >= 0 ? 'pos-text' : 'neg-text'
            }`}
          >
            {Number(totals.net_theta || 0) >= 0 ? '+' : ''}₹
            {Number(totals.net_theta || 0).toFixed(2)}
          </div>
          <div className="kpi-sub">Per-day time decay</div>
        </div>

        <div className="info-box">
          <div className="info-label">Net Vega (1% IV Move)</div>
          <div className="info-value">
            {Number(totals.net_vega || 0) >= 0 ? '+' : ''}₹
            {Number(totals.net_vega || 0).toFixed(2)}
          </div>
          <div className="kpi-sub">Volatility sensitivity</div>
        </div>

        <div className="info-box">
          <div className="info-label">Net Gamma</div>
          <div className="info-value">{Number(totals.net_gamma || 0).toFixed(4)}</div>
          <div className="kpi-sub">Delta acceleration</div>
        </div>
      </div>

      {/* Per-Underlying Exposure Cards */}
      <section className="panel">
        <div className="panel-header">
          <div>
            <h3>Underlying Greeks &amp; Naked Wing Exposure ({mode})</h3>
            <p className="subtitle" style={{ marginBottom: 0 }}>
              Real-time Black-76 option risk grouped by underlying index/stock.
            </p>
          </div>
          <button type="button" className="btn-logout" onClick={fetchAll}>
            Refresh
          </button>
        </div>

        {buckets.length === 0 ? (
          <p className="subtitle" style={{ marginBottom: 0 }}>
            No open option or futures positions in {mode} mode.
          </p>
        ) : (
          <div className="table-wrapper">
            <table className="signals-table">
              <thead>
                <tr>
                  <th>Underlying</th>
                  <th className="num">Spot</th>
                  <th className="num">Net Delta (Lots)</th>
                  <th className="num">Gamma</th>
                  <th className="num">Theta</th>
                  <th className="num">Vega</th>
                  <th className="num">Naked Short CE / PE</th>
                </tr>
              </thead>
              <tbody>
                {buckets.map((b) => {
                  const deltaLots = Number(b.net_delta_lots || 0);
                  const breach =
                    Math.abs(deltaLots) > Number(configForm?.max_net_delta_lots || 2);
                  const nakedCe = Number(b.naked_short_ce_lots || 0);
                  const nakedPe = Number(b.naked_short_pe_lots || 0);

                  return (
                    <tr key={b.underlying}>
                      <td className="ticker-cell">{b.underlying}</td>
                      <td className="num">₹{Number(b.spot || 0).toFixed(2)}</td>
                      <td className={`num ${breach ? 'neg-text' : 'pos-text'}`}>
                        <strong>
                          {deltaLots >= 0 ? '+' : ''}
                          {deltaLots.toFixed(2)}
                        </strong>
                      </td>
                      <td className="num">{Number(b.net_gamma || 0).toFixed(4)}</td>
                      <td
                        className={`num ${
                          Number(b.net_theta || 0) >= 0 ? 'pos-text' : 'neg-text'
                        }`}
                      >
                        ₹{Number(b.net_theta || 0).toFixed(2)}
                      </td>
                      <td className="num">₹{Number(b.net_vega || 0).toFixed(2)}</td>
                      <td className="num">
                        <span className={nakedCe > 0 ? 'neg-text' : ''}>
                          {nakedCe.toFixed(1)} CE
                        </span>{' '}
                        /{' '}
                        <span className={nakedPe > 0 ? 'neg-text' : ''}>
                          {nakedPe.toFixed(1)} PE
                        </span>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}

        {/* Option Legs Breakdown */}
        {legs.length > 0 && (
          <div style={{ marginTop: '1.25rem' }}>
            <h4
              style={{
                fontSize: '0.9rem',
                marginBottom: '0.6rem',
                color: 'var(--text-secondary)',
              }}
            >
              Open Contract Greeks Breakdown
            </h4>
            <div className="table-wrapper">
              <table className="signals-table">
                <thead>
                  <tr>
                    <th>Contract</th>
                    <th className="num">Net Qty</th>
                    <th className="num">IV %</th>
                    <th className="num">Unit Delta</th>
                    <th className="num">Pos Delta (Lots)</th>
                    <th className="num">Theta</th>
                    <th className="num">Vega</th>
                  </tr>
                </thead>
                <tbody>
                  {legs.map((leg) => (
                    <tr key={`${leg.tradingsymbol}-${leg.product}`}>
                      <td className="ticker-cell">
                        {leg.tradingsymbol}{' '}
                        <span className="sub-tag">{leg.product}</span>
                      </td>
                      <td
                        className={`num ${
                          Number(leg.net_qty) >= 0 ? 'pos-text' : 'neg-text'
                        }`}
                      >
                        {leg.net_qty}
                      </td>
                      <td className="num">
                        {leg.iv ? `${(Number(leg.iv) * 100).toFixed(1)}%` : '—'}
                      </td>
                      <td className="num">{Number(leg.unit_delta || 0).toFixed(3)}</td>
                      <td className="num">
                        {Number(leg.position_delta_lots || 0).toFixed(2)}
                      </td>
                      <td className="num">
                        ₹{Number(leg.position_theta || 0).toFixed(2)}
                      </td>
                      <td className="num">
                        ₹{Number(leg.position_vega || 0).toFixed(2)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}
      </section>

      {/* Hedge Event Audit History (Shown Above Guardrail Rules When Present) */}
      {events.length > 0 && (
        <section className="panel">
          <div className="panel-header">
            <h3>AutoHedger Execution History ({mode})</h3>
          </div>

          <div className="table-wrapper orders-scroll">
            <table className="signals-table">
              <thead>
                <tr>
                  <th>Time (IST)</th>
                  <th>Action</th>
                  <th>Contract</th>
                  <th>Side</th>
                  <th className="num">Qty</th>
                  <th className="num">Delta Shift</th>
                  <th>Reason</th>
                </tr>
              </thead>
              <tbody>
                {events.map((ev, idx) => (
                  <tr key={ev.id ?? idx}>
                    <td>{formatIstTime(ev.created_at || ev.timestamp)}</td>
                    <td>
                      <span className="badge">{ev.action_type}</span>
                    </td>
                    <td className="ticker-cell">{ev.tradingsymbol}</td>
                    <td>
                      <span
                        className={`status-pill ${
                          ev.transaction_type === 'BUY' ? 'st-complete' : 'st-rejected'
                        }`}
                      >
                        {ev.transaction_type}
                      </span>
                    </td>
                    <td className="num">{ev.quantity}</td>
                    <td className="num">
                      {Number(ev.delta_before || 0).toFixed(2)} →{' '}
                      {Number(ev.delta_after_est || 0).toFixed(2)}
                    </td>
                    <td>{ev.trigger_reason}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}

      {/* AutoHedger Configuration Form */}
      {configForm && (
        <section className="panel">
          <div className="panel-header">
            <div>
              <h3>AutoHedger Guardrail Rules</h3>
              <p className="subtitle" style={{ marginBottom: 0 }}>
                Configure automatic OTM wing purchases when directional Delta or naked short
                options breach limits.
              </p>
            </div>
          </div>

          <form onSubmit={handleSaveConfig}>
            <div className="risk-grid">
              <div className="control-item">
                <label>Max Net Delta Breach (Lots)</label>
                <input
                  type="number"
                  step="0.1"
                  min="0.1"
                  value={configForm.max_net_delta_lots ?? 1.5}
                  onChange={(e) =>
                    setConfigForm({ ...configForm, max_net_delta_lots: e.target.value })
                  }
                />
              </div>

              <div className="control-item">
                <label>Target Post-Hedge Delta (Lots)</label>
                <input
                  type="number"
                  step="0.1"
                  min="0"
                  value={configForm.target_net_delta_lots ?? 0.5}
                  onChange={(e) =>
                    setConfigForm({ ...configForm, target_net_delta_lots: e.target.value })
                  }
                />
              </div>

              <div className="control-item">
                <label>OTM Wing Offset (Strikes Away)</label>
                <input
                  type="number"
                  step="1"
                  min="1"
                  max="20"
                  value={configForm.hedge_wing_offset_strikes ?? 4}
                  onChange={(e) =>
                    setConfigForm({ ...configForm, hedge_wing_offset_strikes: e.target.value })
                  }
                />
              </div>
              <div className="control-item">
                <label>Hedge Cooldown (Seconds)</label>
                <input
                  type="number"
                  step="1"
                  min="5"
                  value={configForm.cooldown_seconds ?? 30}
                  onChange={(e) =>
                    setConfigForm({ ...configForm, cooldown_seconds: e.target.value })
                  }
                />
              </div>

              <div className="control-item">
                <label>Hedge Product Type</label>
                <select
                  className="oms-select"
                  style={{ padding: '0.52rem 0.75rem' }}
                  value={configForm.product || 'MIS'}
                  onChange={(e) =>
                    setConfigForm({ ...configForm, product: e.target.value })
                  }
                >
                  <option value="MIS">MIS (Intraday)</option>
                  <option value="NRML">NRML (Overnight)</option>
                </select>
              </div>
            </div>

            <div className="hedger-toggles-row">
              <label className="flatten-check" style={{ paddingBottom: 0 }}>
                <input
                  type="checkbox"
                  checked={Boolean(configForm.protect_naked_shorts)}
                  onChange={(e) =>
                    setConfigForm({
                      ...configForm,
                      protect_naked_shorts: e.target.checked,
                    })
                  }
                />
                Auto-buy OTM wings for naked short options
              </label>

              <label className="flatten-check" style={{ paddingBottom: 0 }}>
                <input
                  type="checkbox"
                  checked={Boolean(configForm.auto_unwind_excess)}
                  onChange={(e) =>
                    setConfigForm({
                      ...configForm,
                      auto_unwind_excess: e.target.checked,
                    })
                  }
                />
                Auto-unwind excess hedges when primary legs close
              </label>
            </div>

            <button
              type="submit"
              className="btn-generate"
              style={{ marginTop: '0.9rem' }}
              disabled={saving}
            >
              {saving ? 'Saving Rules...' : 'Save AutoHedger Rules'}
            </button>
          </form>
        </section>
      )}
    </div>
  );
}
