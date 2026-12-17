import { useState, useEffect, useCallback } from 'react';
import DeclarativeStrategyBuilder from './DeclarativeStrategyBuilder';

export default function StrategiesTab({ apiBase }) {
  const [tradingMode, setTradingMode] = useState('PAPER');
  const [riskLimits, setRiskLimits] = useState(null);
  const [pnlStats, setPnlStats] = useState(null);
  const [limitsForm, setLimitsForm] = useState({
    max_daily_loss: '',
    max_open_positions: '',
    max_order_quantity: '',
    max_order_value: '',
    allowed_exchanges: '',
    symbol_allowlist: '',
    flatten_options_on_kill_switch: false,
  });

  const [strategies, setStrategies] = useState([]);
  const [editingParams, setEditingParams] = useState({});
  const [paramDrafts, setParamDrafts] = useState({});

  const [declarativeMap, setDeclarativeMap] = useState({});
  const [builderOpen, setBuilderOpen] = useState(false);
  const [editingDeclarative, setEditingDeclarative] = useState(null);

  const [killReason, setKillReason] = useState('Manual Kill Switch from Strategies UI');
  const [killFlatten, setKillFlatten] = useState(true);
  const [confirmKill, setConfirmKill] = useState(false);

  const [loading, setLoading] = useState(true);
  const [busyAction, setBusyAction] = useState('');
  const [feedback, setFeedback] = useState(null);

  const showFeedback = (type, text) => {
    setFeedback({ type, text });
  };

  const loadAll = useCallback(
    async (syncForm = false) => {
      try {
        const [modeRes, riskRes, stratRes, declRes] = await Promise.all([
          fetch(`${apiBase}/system/mode`),
          fetch(`${apiBase}/risk/status`),
          fetch(`${apiBase}/strategies`),
          fetch(`${apiBase}/declarative-strategies`),
        ]);

        const modeData = await modeRes.json();
        const riskData = await riskRes.json();
        const stratData = await stratRes.json();

        if (modeRes.ok) setTradingMode(modeData.trading_mode || 'PAPER');
        if (riskRes.ok) {
          setRiskLimits(riskData.limits);
          setPnlStats(riskData.pnl);
          if (syncForm && riskData.limits) {
            setLimitsForm({
              max_daily_loss: riskData.limits.max_daily_loss ?? 10000,
              max_open_positions: riskData.limits.max_open_positions ?? 10,
              max_order_quantity: riskData.limits.max_order_quantity ?? 1800,
              max_order_value: riskData.limits.max_order_value ?? 500000,
              allowed_exchanges: (riskData.limits.allowed_exchanges || []).join(', '),
              symbol_allowlist: (riskData.limits.symbol_allowlist || []).join(', '),
              flatten_options_on_kill_switch: Boolean(
                riskData.limits.flatten_options_on_kill_switch ?? false
              ),
            });
          }
        }
        if (stratRes.ok) {
          setStrategies(stratData.strategies || []);
        }
        if (declRes.ok) {
          const declData = await declRes.json();
          const map = {};
          for (const item of declData.strategies || []) {
            map[item.strategy_id] = item;
          }
          setDeclarativeMap(map);
        }
      } catch (err) {
        showFeedback('err', `Failed to load strategies/risk state: ${err.message}`);
      } finally {
        setLoading(false);
      }
    },
    [apiBase]
  );

  useEffect(() => {
    loadAll(true);
    const timer = setInterval(() => loadAll(false), 4000);
    return () => clearInterval(timer);
  }, [loadAll]);
  const handleSaveLimits = async (e) => {
    e.preventDefault();
    setBusyAction('save_limits');
    setFeedback(null);

    try {
      const payload = {
        max_daily_loss: Number(limitsForm.max_daily_loss),
        max_open_positions: Number(limitsForm.max_open_positions),
        max_order_quantity: Number(limitsForm.max_order_quantity),
        max_order_value: Number(limitsForm.max_order_value),
        allowed_exchanges: limitsForm.allowed_exchanges
          .split(',')
          .map((s) => s.trim().toUpperCase())
          .filter(Boolean),
        symbol_allowlist: limitsForm.symbol_allowlist
          .split(',')
          .map((s) => s.trim().toUpperCase())
          .filter(Boolean),
        flatten_options_on_kill_switch: Boolean(limitsForm.flatten_options_on_kill_switch),
      };

      const res = await fetch(`${apiBase}/risk/limits`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Failed to update risk limits');

      setRiskLimits(data.limits);
      showFeedback('ok', 'Pre-trade risk limits updated and saved to SQLite.');
      await loadAll(true);
    } catch (err) {
      showFeedback('err', err.message);
    } finally {
      setBusyAction('');
    }
  };

  const handleTriggerKillSwitch = async () => {
    setBusyAction('kill_switch');
    setFeedback(null);

    try {
      const res = await fetch(`${apiBase}/risk/kill-switch`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          reason: killReason.trim() || 'Manual emergency kill switch triggered',
          flatten: killFlatten,
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Kill switch failed');

      const flattenedCount = (data.flattened_positions || []).length;
      showFeedback(
        'err',
        `KILL SWITCH ACTIVATED (${data.status}). Strategies paused; ${flattenedCount} open position(s) flattened.`
      );
      setConfirmKill(false);
      await loadAll(false);
    } catch (err) {
      showFeedback('err', err.message);
    } finally {
      setBusyAction('');
    }
  };

  const handleResetKillSwitch = async () => {
    setBusyAction('reset_kill');
    setFeedback(null);

    try {
      const res = await fetch(`${apiBase}/risk/reset`, { method: 'POST' });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Reset failed');

      setRiskLimits(data.limits);
      showFeedback('ok', 'Kill Switch reset. Trading and strategy starts are re-enabled.');
      await loadAll(false);
    } catch (err) {
      showFeedback('err', err.message);
    } finally {
      setBusyAction('');
    }
  };
  const handleStrategyAction = async (strategyId, action, prevStatus) => {
    setBusyAction(`${strategyId}:${action}`);
    setFeedback(null);

    try {
      const res = await fetch(`${apiBase}/strategies/${strategyId}/${action}`, {
        method: 'POST',
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || `Failed to ${action} strategy`);

      const verb =
        action === 'start'
          ? prevStatus === 'PAUSED'
            ? 'RESUMED'
            : 'STARTED'
          : action === 'pause'
          ? 'PAUSED'
          : 'STOPPED';
      const modeTag = data.mode ? ` [${data.mode}]` : '';
      showFeedback(
        action === 'start' ? 'ok' : 'err',
        `Alert: ${data.name || strategyId}${modeTag} ${verb}.`
      );
      await loadAll(false);
    } catch (err) {
      showFeedback('err', err.message);
    } finally {
      setBusyAction('');
    }
  };

  const openParamEditor = (strat) => {
    setEditingParams((prev) => ({ ...prev, [strat.strategy_id]: true }));
    setParamDrafts((prev) => ({
      ...prev,
      [strat.strategy_id]: { ...(strat.params || {}) },
    }));
  };

  const closeParamEditor = (strategyId) => {
    setEditingParams((prev) => ({ ...prev, [strategyId]: false }));
  };

  const handleParamChange = (strategyId, key, rawVal, originalVal) => {
    let parsed = rawVal;
    if (typeof originalVal === 'number') {
      parsed = rawVal === '' ? '' : Number(rawVal);
    } else if (typeof originalVal === 'boolean') {
      parsed = rawVal === 'true';
    } else if (Array.isArray(originalVal)) {
      parsed = rawVal
        .split(',')
        .map((s) => s.trim())
        .filter(Boolean);
    }

    setParamDrafts((prev) => ({
      ...prev,
      [strategyId]: {
        ...(prev[strategyId] || {}),
        [key]: parsed,
      },
    }));
  };

  const handleSaveParams = async (strategyId) => {
    setBusyAction(`${strategyId}:params`);
    setFeedback(null);

    try {
      const res = await fetch(`${apiBase}/strategies/${strategyId}/params`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ params: paramDrafts[strategyId] || {} }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Failed to update strategy parameters');

      closeParamEditor(strategyId);
      showFeedback('ok', `Updated parameters for ${strategyId}.`);
      await loadAll(false);
    } catch (err) {
      showFeedback('err', err.message);
    } finally {
      setBusyAction('');
    }
  };

  const handleDeleteDeclarative = async (strategyId) => {
    if (!window.confirm(`Delete custom strategy ${strategyId}?`)) return;
    setBusyAction(`${strategyId}:delete`);
    setFeedback(null);
    try {
      const res = await fetch(`${apiBase}/declarative-strategies/${strategyId}`, {
        method: 'DELETE',
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Failed to delete strategy');
      if (editingDeclarative?.strategy_id === strategyId) {
        setBuilderOpen(false);
        setEditingDeclarative(null);
      }
      showFeedback('ok', `Deleted declarative strategy ${strategyId}.`);
      await loadAll(false);
    } catch (err) {
      showFeedback('err', err.message);
    } finally {
      setBusyAction('');
    }
  };
  if (loading) {
    return (
      <section className="panel">
        <p className="subtitle">Loading Risk Engine &amp; Strategy Runner...</p>
      </section>
    );
  }

  const totalPnl = Number(pnlStats?.total_pnl || 0);
  const maxDailyLoss = Number(riskLimits?.max_daily_loss || 10000);
  const lossUsed = totalPnl < 0 ? Math.abs(totalPnl) : 0;
  const lossPct = maxDailyLoss > 0 ? Math.min(100, (lossUsed / maxDailyLoss) * 100) : 0;
  const killActive = Boolean(riskLimits?.kill_switch_active);

  return (
    <div className="oms-dashboard">
      <div className="oms-topbar">
        <div className="ticker-strip">
          <div className="ticker-pill">
            <span className="ticker-name">ACTIVE MODE</span>
            <span className={`status-pill ${tradingMode === 'LIVE' ? 'st-rejected' : 'st-open'}`}>
              {tradingMode}
            </span>
          </div>

          <div className="ticker-pill">
            <span className="ticker-name">DAILY P&amp;L ({tradingMode})</span>
            <span className={`ticker-ltp ${totalPnl >= 0 ? 'pos-text' : 'neg-text'}`}>
              {totalPnl >= 0 ? '+' : ''}₹{totalPnl.toFixed(2)}
            </span>
          </div>

          <div className="ticker-pill">
            <span className="ticker-name">OPEN POSITIONS</span>
            <span className="ticker-ltp">
              {pnlStats?.open_positions ?? 0} / {riskLimits?.max_open_positions ?? 10}
            </span>
          </div>
        </div>

        <button
          type="button"
          className="btn-logout"
          onClick={() => loadAll(true)}
          disabled={busyAction !== ''}
        >
          Refresh
        </button>
      </div>

      {feedback && (
        <div className={`reconcile-banner ${feedback.type === 'ok' ? 'banner-ok' : 'banner-warn'}`}>
          <span>{feedback.text}</span>
          <button type="button" className="banner-close" onClick={() => setFeedback(null)}>
            ✕
          </button>
        </div>
      )}

      {killActive && (
        <div className="kill-active-banner">
          <div>
            <strong>EMERGENCY KILL SWITCH ACTIVE</strong>
            <div className="kpi-sub" style={{ color: '#fecaca' }}>
              Reason: {riskLimits?.kill_switch_reason || 'Manual halt'} — All automated strategies
              are paused and new orders are blocked.
            </div>
          </div>
          <button
            type="button"
            className="btn-generate"
            onClick={handleResetKillSwitch}
            disabled={busyAction === 'reset_kill'}
          >
            {busyAction === 'reset_kill' ? 'Resetting...' : 'Reset Kill Switch'}
          </button>
        </div>
      )}

      <section className="panel kill-panel">
        <div className="panel-header">
          <div>
            <h3>Emergency Kill Switch &amp; Daily Loss Guardrail</h3>
            <p className="subtitle" style={{ marginBottom: 0 }}>
              Pauses all strategies, cancels open orders, and optionally flattens all {tradingMode}{' '}
              positions at market.
            </p>
          </div>
          <div className="scan-summary">
            Daily Loss Used: <strong>₹{lossUsed.toFixed(2)}</strong> / ₹{maxDailyLoss.toFixed(2)} (
            {lossPct.toFixed(1)}%)
          </div>
        </div>

        <div className="drawdown-bar-wrap">
          <div
            className={`drawdown-bar-fill ${
              lossPct >= 80 ? 'danger' : lossPct >= 50 ? 'warn' : ''
            }`}
            style={{ width: `${lossPct}%` }}
          />
        </div>
        <div className="kill-controls-row">
          <div className="control-item" style={{ flex: 2, minWidth: '220px' }}>
            <label>Halt Reason (logged to Audit Trail)</label>
            <input
              type="text"
              value={killReason}
              onChange={(e) => setKillReason(e.target.value)}
              placeholder="Reason for halting trading"
            />
          </div>

          <label className="flatten-check">
            <input
              type="checkbox"
              checked={killFlatten}
              onChange={(e) => setKillFlatten(e.target.checked)}
            />
            Flatten all open {tradingMode} positions
          </label>

          {!confirmKill ? (
            <button
              type="button"
              className="btn-kill"
              onClick={() => setConfirmKill(true)}
              disabled={busyAction !== ''}
            >
              TRIGGER KILL SWITCH
            </button>
          ) : (
            <div className="confirm-kill-group">
              <button
                type="button"
                className="btn-kill"
                onClick={handleTriggerKillSwitch}
                disabled={busyAction === 'kill_switch'}
              >
                {busyAction === 'kill_switch' ? 'HALTING...' : `CONFIRM HALT (${tradingMode})`}
              </button>
              <button
                type="button"
                className="btn-logout"
                onClick={() => setConfirmKill(false)}
                disabled={busyAction === 'kill_switch'}
              >
                Cancel
              </button>
            </div>
          )}
        </div>
      </section>

      <section className="panel">
        <div className="panel-header">
          <div>
            <h3>Pre-Trade Risk Limits</h3>
            <p className="subtitle" style={{ marginBottom: 0 }}>
              Enforced on every manual and automated order across PAPER and LIVE modes.
            </p>
          </div>
        </div>

        <form onSubmit={handleSaveLimits}>
          <div className="risk-grid">
            <div className="control-item">
              <label>Max Daily Loss (₹)</label>
              <input
                type="number"
                min="1"
                step="any"
                value={limitsForm.max_daily_loss}
                onChange={(e) => setLimitsForm({ ...limitsForm, max_daily_loss: e.target.value })}
                required
              />
            </div>

            <div className="control-item">
              <label>Max Open Positions</label>
              <input
                type="number"
                min="1"
                step="1"
                value={limitsForm.max_open_positions}
                onChange={(e) =>
                  setLimitsForm({ ...limitsForm, max_open_positions: e.target.value })
                }
                required
              />
            </div>

            <div className="control-item">
              <label>Max Order Quantity (Shares/Qty)</label>
              <input
                type="number"
                min="1"
                step="1"
                value={limitsForm.max_order_quantity}
                onChange={(e) =>
                  setLimitsForm({ ...limitsForm, max_order_quantity: e.target.value })
                }
                required
              />
            </div>

            <div className="control-item">
              <label>Max Order Notional Value (₹)</label>
              <input
                type="number"
                min="1"
                step="any"
                value={limitsForm.max_order_value}
                onChange={(e) => setLimitsForm({ ...limitsForm, max_order_value: e.target.value })}
                required
              />
            </div>

            <div className="control-item">
              <label>Allowed Exchanges (comma-separated)</label>
              <input
                type="text"
                value={limitsForm.allowed_exchanges}
                onChange={(e) =>
                  setLimitsForm({ ...limitsForm, allowed_exchanges: e.target.value })
                }
                placeholder="NSE, NFO"
              />
            </div>

            <div className="control-item">
              <label>Symbol Allowlist (blank = all allowed)</label>
              <input
                type="text"
                value={limitsForm.symbol_allowlist}
                onChange={(e) =>
                  setLimitsForm({ ...limitsForm, symbol_allowlist: e.target.value })
                }
                placeholder="e.g. NIFTY, BANKNIFTY, INFY"
              />
            </div>
          </div>

          <div
            style={{
              marginTop: '1rem',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              flexWrap: 'wrap',
              gap: '0.75rem',
            }}
          >
            <label className="flatten-check">
              <input
                type="checkbox"
                checked={Boolean(limitsForm.flatten_options_on_kill_switch)}
                onChange={(e) =>
                  setLimitsForm({
                    ...limitsForm,
                    flatten_options_on_kill_switch: e.target.checked,
                  })
                }
              />
              Flatten open NFO Options (CE/PE) when Kill Switch triggers
            </label>

            <button type="submit" className="btn-generate" disabled={busyAction === 'save_limits'}>
              {busyAction === 'save_limits' ? 'Saving Limits...' : 'Save Risk Limits'}
            </button>
          </div>
        </form>
      </section>
      <section className="panel">
        <div className="panel-header">
          <div>
            <h3>Automated Strategies ({strategies.length})</h3>
            <p className="subtitle" style={{ marginBottom: 0 }}>
              Strategies route signals through the Pre-Trade Risk Engine into {tradingMode} mode.
            </p>
          </div>
          <button
            type="button"
            className="btn-generate"
            onClick={() => {
              setEditingDeclarative(null);
              setBuilderOpen((prev) => !prev);
            }}
          >
            {builderOpen && !editingDeclarative ? 'Close Builder' : '+ New / Upload Strategy'}
          </button>
        </div>

        {builderOpen && (
          <DeclarativeStrategyBuilder
            apiBase={apiBase}
            editingRecord={editingDeclarative}
            onSaved={async (saved) => {
              setBuilderOpen(false);
              setEditingDeclarative(null);
              showFeedback(
                'ok',
                `Saved strategy "${saved.name}" (${saved.strategy_id} v${saved.version}).`
              );
              await loadAll(false);
            }}
            onCancel={() => {
              setBuilderOpen(false);
              setEditingDeclarative(null);
            }}
          />
        )}

        <div className="strategy-list">
          {strategies.map((strat) => {
            const isEditing = Boolean(editingParams[strat.strategy_id]);
            const declRecord = declarativeMap[strat.strategy_id];
            const displayName = declRecord?.name || strat.name || strat.strategy_id;
            const displayDesc = declRecord?.description || strat.description || '';
            const statusClass =
              strat.status === 'RUNNING'
                ? 'st-complete'
                : strat.status === 'PAUSED'
                ? 'st-open'
                : strat.status === 'ERROR'
                ? 'st-rejected'
                : 'st-stopped';

            return (
              <div key={strat.strategy_id} className="strategy-card">
                <div className="strategy-card-top">
                  <div>
                    <div
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        gap: '0.6rem',
                        flexWrap: 'wrap',
                      }}
                    >
                      <strong>{displayName}</strong>
                      <span className={`status-pill ${statusClass}`}>{strat.status}</span>
                      {declRecord && (
                        <span className="status-pill st-open">
                          CUSTOM v{declRecord.version}
                        </span>
                      )}
                      {strat.mode && (
                        <span
                          className={`status-pill ${
                            strat.mode === 'LIVE' ? 'st-rejected' : 'st-open'
                          }`}
                        >
                          {strat.mode}
                        </span>
                      )}
                    </div>
                    <div className="kpi-sub">
                      ID: {strat.strategy_id} · {displayDesc}
                    </div>
                  </div>
                  <div className="strategy-actions">
                    {strat.status !== 'RUNNING' && (
                      <button
                        type="button"
                        className="btn-strat-start"
                        onClick={() => handleStrategyAction(strat.strategy_id, 'start', strat.status)}
                        disabled={
                          killActive ||
                          busyAction !== '' ||
                          (strat.status === 'PAUSED' && strat.mode && strat.mode !== tradingMode)
                        }
                        title={
                          strat.status === 'PAUSED' && strat.mode && strat.mode !== tradingMode
                            ? `Paused in ${strat.mode} mode — click Stop first to start fresh in ${tradingMode}`
                            : ''
                        }
                      >
                        {strat.status === 'PAUSED' ? 'Resume' : 'Start'}
                      </button>
                    )}

                    {strat.status === 'RUNNING' && (
                      <button
                        type="button"
                        className="btn-strat-pause"
                        onClick={() => handleStrategyAction(strat.strategy_id, 'pause', strat.status)}
                        disabled={busyAction !== ''}
                      >
                        Pause
                      </button>
                    )}

                    {strat.status !== 'STOPPED' && (
                      <button
                        type="button"
                        className="btn-strat-stop"
                        onClick={() => handleStrategyAction(strat.strategy_id, 'stop', strat.status)}
                        disabled={busyAction !== ''}
                      >
                        Stop
                      </button>
                    )}

                    {declRecord ? (
                      <>
                        <button
                          type="button"
                          className="btn-logout"
                          onClick={() => {
                            setEditingDeclarative(JSON.parse(JSON.stringify(declRecord)));
                            setBuilderOpen(true);
                            window.scrollTo({ top: 350, behavior: 'smooth' });
                          }}
                          disabled={busyAction !== '' || strat.status !== 'STOPPED'}
                          title={strat.status !== 'STOPPED' ? 'Stop strategy before editing' : ''}
                        >
                          Edit Strategy
                        </button>
                        <button
                          type="button"
                          className="btn-strat-stop"
                          onClick={() => handleDeleteDeclarative(strat.strategy_id)}
                          disabled={busyAction !== '' || strat.status !== 'STOPPED'}
                          title={strat.status !== 'STOPPED' ? 'Stop strategy before deleting' : ''}
                        >
                          Delete
                        </button>
                      </>
                    ) : (
                      !isEditing && (
                        <button
                          type="button"
                          className="btn-logout"
                          onClick={() => openParamEditor(strat)}
                          disabled={busyAction !== ''}
                        >
                          Edit Params
                        </button>
                      )
                    )}
                  </div>
                </div>

                <div className="strategy-metrics">
                  <span>
                    Ticks Processed: <strong>{strat.ticks_processed ?? 0}</strong>
                  </span>
                  <span>
                    Orders Placed: <strong>{strat.orders_placed ?? 0}</strong>
                  </span>
                  <span>
                    Subscribed Tokens: <strong>{(strat.subscribed_tokens || []).length}</strong>
                  </span>
                </div>

                {strat.last_error && (
                  <div className="order-feedback fb-err" style={{ marginTop: '0.65rem' }}>
                    Last Note / Error: {strat.last_error}
                  </div>
                )}

                {!isEditing ? (
                  <div className="param-chips">
                    {Object.entries(strat.params || {}).map(([k, v]) => (
                      <span key={k} className="mismatch-chip">
                        {k}: <strong>{Array.isArray(v) ? v.join(', ') : String(v)}</strong>
                      </span>
                    ))}
                  </div>
                ) : (
                  <div className="param-editor">
                    <div className="risk-grid">
                      {Object.entries(strat.params || {}).map(([k, origVal]) => {
                        const draftVal = paramDrafts[strat.strategy_id]?.[k];
                        const displayVal = Array.isArray(draftVal)
                          ? draftVal.join(', ')
                          : draftVal ?? '';

                        return (
                          <div key={k} className="control-item">
                            <label>{k}</label>
                            {typeof origVal === 'boolean' ? (
                              <select
                                className="oms-select"
                                value={String(draftVal)}
                                onChange={(e) =>
                                  handleParamChange(
                                    strat.strategy_id,
                                    k,
                                    e.target.value,
                                    origVal
                                  )
                                }
                              >
                                <option value="true">true</option>
                                <option value="false">false</option>
                              </select>
                            ) : (
                              <input
                                type={typeof origVal === 'number' ? 'number' : 'text'}
                                step="any"
                                value={displayVal}
                                onChange={(e) =>
                                  handleParamChange(
                                    strat.strategy_id,
                                    k,
                                    e.target.value,
                                    origVal
                                  )
                                }
                              />
                            )}
                          </div>
                        );
                      })}
                    </div>

                    <div
                      style={{
                        display: 'flex',
                        justifyContent: 'flex-end',
                        gap: '0.5rem',
                        marginTop: '0.85rem',
                      }}
                    >
                      <button
                        type="button"
                        className="btn-logout"
                        onClick={() => closeParamEditor(strat.strategy_id)}
                      >
                        Cancel
                      </button>
                      <button
                        type="button"
                        className="btn-generate"
                        onClick={() => handleSaveParams(strat.strategy_id)}
                        disabled={busyAction === `${strat.strategy_id}:params`}
                      >
                        {busyAction === `${strat.strategy_id}:params`
                          ? 'Saving...'
                          : 'Save Params'}
                      </button>
                    </div>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      </section>
    </div>
  );
}
