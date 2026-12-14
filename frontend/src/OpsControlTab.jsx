import { useState, useEffect, useCallback } from 'react';

function formatIst(isoStr) {
  if (!isoStr) return '—';
  try {
    return new Date(isoStr).toLocaleString('en-IN', {
      timeZone: 'Asia/Kolkata',
      day: '2-digit',
      month: 'short',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hour12: false,
    });
  } catch {
    return isoStr;
  }
}

export default function OpsControlTab({ apiBase }) {
  const [scheduler, setScheduler] = useState(null);
  const [schedForm, setSchedForm] = useState({
    enabled: true,
    premarket_enabled: true,
    premarket_time: '08:45',
    eod_squareoff_enabled: true,
    eod_squareoff_time: '15:15',
    squareoff_products: 'MIS',
    weekdays_only: true,
  });

  const [alertCfg, setAlertCfg] = useState(null);
  const [alertForm, setAlertForm] = useState({
    enabled: true,
    telegram_enabled: false,
    telegram_bot_token: '',
    telegram_chat_id: '',
    discord_enabled: false,
    discord_webhook_url: '',
    notify_kill_switch: true,
    notify_recovery_drift: true,
    notify_auto_hedger: true,
    notify_eod_squareoff: true,
    notify_premarket_failures: true,
  });

  const [testForm, setTestForm] = useState({
    title: 'Algo Trading Watchdog Test',
    message: 'Telegram & Discord alert pipeline verified from Ops Control UI.',
    severity: 'INFO',
  });

  const [opsEvents, setOpsEvents] = useState([]);
  const [alertLogs, setAlertLogs] = useState([]);

  const [busyAction, setBusyAction] = useState('');
  const [feedback, setFeedback] = useState(null); // { ok: boolean, text: string }
  const [confirmLiveSquareoff, setConfirmLiveSquareoff] = useState(false);

  const loadAll = useCallback(async () => {
    try {
      const [schedRes, eventsRes, alertCfgRes, alertLogsRes] = await Promise.all([
        fetch(`${apiBase}/ops/scheduler`),
        fetch(`${apiBase}/ops/events?limit=20`),
        fetch(`${apiBase}/ops/alerts/config`),
        fetch(`${apiBase}/ops/alerts/logs?limit=25`),
      ]);

      if (schedRes.ok) {
        const sData = await schedRes.json();
        setScheduler(sData);
        if (sData.config) {
          setSchedForm({
            enabled: Boolean(sData.config.enabled),
            premarket_enabled: Boolean(sData.config.premarket_enabled),
            premarket_time: sData.config.premarket_time || '08:45',
            eod_squareoff_enabled: Boolean(sData.config.eod_squareoff_enabled),
            eod_squareoff_time: sData.config.eod_squareoff_time || '15:15',
            squareoff_products: Array.isArray(sData.config.squareoff_products)
              ? sData.config.squareoff_products.join(', ')
              : 'MIS',
            weekdays_only: Boolean(sData.config.weekdays_only),
          });
        }
      }

      if (eventsRes.ok) {
        const eData = await eventsRes.json();
        setOpsEvents(eData.events || []);
      }

      if (alertCfgRes.ok) {
        const aData = await alertCfgRes.json();
        const cfg = aData.config || {};
        setAlertCfg(cfg);
        setAlertForm({
          enabled: Boolean(cfg.enabled),
          telegram_enabled: Boolean(cfg.telegram_enabled),
          telegram_bot_token: '',
          telegram_chat_id: cfg.telegram_chat_id || '',
          discord_enabled: Boolean(cfg.discord_enabled),
          discord_webhook_url: '',
          notify_kill_switch: Boolean(cfg.notify_kill_switch),
          notify_recovery_drift: Boolean(cfg.notify_recovery_drift),
          notify_auto_hedger: Boolean(cfg.notify_auto_hedger),
          notify_eod_squareoff: Boolean(cfg.notify_eod_squareoff),
          notify_premarket_failures: Boolean(cfg.notify_premarket_failures),
        });
      }

      if (alertLogsRes.ok) {
        const lData = await alertLogsRes.json();
        setAlertLogs(lData.logs || []);
      }
    } catch (err) {
      setFeedback({ ok: false, text: `Failed to load Ops data: ${err.message}` });
    }
  }, [apiBase]);

  useEffect(() => {
    loadAll();
    const timer = setInterval(async () => {
      try {
        const res = await fetch(`${apiBase}/ops/scheduler`);
        if (res.ok) setScheduler(await res.json());
      } catch {
        // ignore transient poll errors
      }
    }, 10000);
    return () => clearInterval(timer);
  }, [apiBase, loadAll]);

  const handleSaveScheduler = async (e) => {
    e.preventDefault();
    setBusyAction('save_sched');
    setFeedback(null);
    try {
      const productsList = schedForm.squareoff_products
        .split(',')
        .map((p) => p.trim().toUpperCase())
        .filter(Boolean);

      const res = await fetch(`${apiBase}/ops/scheduler/config`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          enabled: schedForm.enabled,
          premarket_enabled: schedForm.premarket_enabled,
          premarket_time: schedForm.premarket_time,
          eod_squareoff_enabled: schedForm.eod_squareoff_enabled,
          eod_squareoff_time: schedForm.eod_squareoff_time,
          squareoff_products: productsList.length ? productsList : ['MIS'],
          weekdays_only: schedForm.weekdays_only,
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Failed to update scheduler config');
      setFeedback({ ok: true, text: 'IST Scheduler configuration saved.' });
      await loadAll();
    } catch (err) {
      setFeedback({ ok: false, text: err.message });
    } finally {
      setBusyAction('');
    }
  };

  const handlePremarketSync = async () => {
    setBusyAction('premarket');
    setFeedback(null);
    try {
      const res = await fetch(`${apiBase}/ops/premarket-sync`, { method: 'POST' });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Pre-market routine failed');
      setFeedback({
        ok: true,
        text: `Pre-market sync completed (${data.status || 'SUCCESS'}).`,
      });
      await loadAll();
      setTimeout(() => {
        loadAll();
      }, 900);
    } catch (err) {
      setFeedback({ ok: false, text: err.message });
    } finally {
      setBusyAction('');
    }
  };

  const handleEodSquareoff = async (dryRun) => {
    setBusyAction(dryRun ? 'eod_dry' : 'eod_live');
    setFeedback(null);
    setConfirmLiveSquareoff(false);
    try {
      const res = await fetch(`${apiBase}/ops/eod-squareoff`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ dry_run: dryRun }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'EOD square-off failed');
      const count = data.closed_count ?? data.details?.candidates?.length ?? 0;
      setFeedback({
        ok: true,
        text: dryRun
          ? `EOD Dry Run complete — ${count} candidate intraday position(s) evaluated.`
          : `Live EOD Square-Off executed — ${count} position(s) flattened.`,
      });
      await loadAll();
      setTimeout(() => {
        loadAll();
      }, 900);
    } catch (err) {
      setFeedback({ ok: false, text: err.message });
    } finally {
      setBusyAction('');
    }
  };

  const handleSaveAlerts = async (e) => {
    e.preventDefault();
    setBusyAction('save_alerts');
    setFeedback(null);
    try {
      const payload = {
        enabled: alertForm.enabled,
        telegram_enabled: alertForm.telegram_enabled,
        telegram_chat_id: alertForm.telegram_chat_id.trim() || null,
        discord_enabled: alertForm.discord_enabled,
        notify_kill_switch: alertForm.notify_kill_switch,
        notify_recovery_drift: alertForm.notify_recovery_drift,
        notify_auto_hedger: alertForm.notify_auto_hedger,
        notify_eod_squareoff: alertForm.notify_eod_squareoff,
        notify_premarket_failures: alertForm.notify_premarket_failures,
      };
      if (alertForm.telegram_bot_token.trim()) {
        payload.telegram_bot_token = alertForm.telegram_bot_token.trim();
      }
      if (alertForm.discord_webhook_url.trim()) {
        payload.discord_webhook_url = alertForm.discord_webhook_url.trim();
      }

      const res = await fetch(`${apiBase}/ops/alerts/config`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Failed to save alert settings');
      setFeedback({ ok: true, text: 'Alert channels & event triggers saved.' });
      await loadAll();
    } catch (err) {
      setFeedback({ ok: false, text: err.message });
    } finally {
      setBusyAction('');
    }
  };

  const handleTestAlert = async (e) => {
    e.preventDefault();
    setBusyAction('test_alert');
    setFeedback(null);
    try {
      const res = await fetch(`${apiBase}/ops/alerts/test`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(testForm),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Test alert dispatch failed');
      const result = data.result || {};
      const sentChannels = Object.entries(result.channels || {})
        .filter(([, st]) => st === 'SENT' || st?.status === 'SENT')
        .map(([ch]) => ch);

      setFeedback({
        ok: true,
        text: sentChannels.length
          ? `Test alert delivered via: ${sentChannels.join(', ')}.`
          : `Test alert processed (${result.status || 'CHECK LOGS BELOW'}).`,
      });
      await loadAll();
      setTimeout(() => {
        loadAll();
      }, 900);
    } catch (err) {
      setFeedback({ ok: false, text: err.message });
    } finally {
      setBusyAction('');
    }
  };

  const phaseBadgeClass = (phase) => {
    if (phase === 'OPEN') return 'st-complete';
    if (phase === 'PRE_MARKET' || phase === 'EOD_SQUAREOFF') return 'st-open';
    return 'st-stopped';
  };

  return (
    <div className="oms-dashboard">
      {feedback && (
        <div className={`reconcile-banner ${feedback.ok ? 'banner-ok' : 'banner-warn'}`}>
          <span>{feedback.text}</span>
          <button className="banner-close" onClick={() => setFeedback(null)}>
            ✕
          </button>
        </div>
      )}

      {/* 1. Live IST Market Clock & Scheduler Status */}
      <section className="panel">
        <div className="panel-header">
          <div>
            <h3>IST Market Scheduler &amp; Session Watchdog</h3>
            <p className="subtitle" style={{ marginBottom: 0 }}>
              Automated daily pre-market preparation and 15:15 IST intraday square-off protection.
            </p>
          </div>
          <div style={{ display: 'flex', alignItems: 'center', gap: '0.6rem' }}>
            <span className={`ws-badge ${scheduler?.running ? 'ws-on' : 'ws-off'}`}>
              {scheduler?.running ? '● SCHEDULER ACTIVE' : '○ SCHEDULER STOPPED'}
            </span>
            <button
              type="button"
              className="btn-logout"
              onClick={loadAll}
              style={{ padding: '0.35rem 0.75rem', fontSize: '0.82rem' }}
            >
              Refresh
            </button>
          </div>
        </div>

        <div className="profile-grid" style={{ marginTop: 0, marginBottom: '1.25rem' }}>
          <div className="info-box">
            <div className="info-label">Current IST Time</div>
            <div className="info-value">{scheduler?.ist_time || '—'} IST</div>
            <div className="kpi-sub">{scheduler?.ist_date || '—'}</div>
          </div>

          <div className="info-box">
            <div className="info-label">Market Session Phase</div>
            <div className="info-value">
              <span className={`status-pill ${phaseBadgeClass(scheduler?.market_phase)}`}>
                {scheduler?.market_phase || 'UNKNOWN'}
              </span>
            </div>
            <div className="kpi-sub">Last tick: {formatIst(scheduler?.last_tick_at)}</div>
          </div>

          <div className="info-box">
            <div className="info-label">Last Pre-Market Sync</div>
            <div className="info-value">
              {scheduler?.last_premarket_date ||
                (!schedForm.enabled || !schedForm.premarket_enabled ? 'Disabled' : 'Pending')}
            </div>
            <div className="kpi-sub">
              {!schedForm.enabled || !schedForm.premarket_enabled
                ? 'Auto-sync turned off'
                : `Scheduled: ${schedForm.premarket_time} IST`}
            </div>
          </div>

          <div className="info-box">
            <div className="info-label">Last EOD Square-Off</div>
            <div className="info-value">
              {scheduler?.last_eod_date ||
                (!schedForm.enabled || !schedForm.eod_squareoff_enabled ? 'Disabled' : 'Pending')}
            </div>
            <div className="kpi-sub">
              {!schedForm.enabled || !schedForm.eod_squareoff_enabled
                ? 'Auto square-off turned off'
                : `Scheduled: ${schedForm.eod_squareoff_time} IST`}
            </div>
          </div>
        </div>
        {/* Scheduler Configuration Form */}
        <form onSubmit={handleSaveScheduler}>
          <div className="scanner-controls" style={{ marginBottom: '0.9rem' }}>
            <div className="control-item">
              <label>Pre-Market Time (IST)</label>
              <input
                type="time"
                value={schedForm.premarket_time}
                onChange={(e) =>
                  setSchedForm({ ...schedForm, premarket_time: e.target.value })
                }
                required
              />
            </div>

            <div className="control-item">
              <label>EOD Square-Off Time (IST)</label>
              <input
                type="time"
                value={schedForm.eod_squareoff_time}
                onChange={(e) =>
                  setSchedForm({ ...schedForm, eod_squareoff_time: e.target.value })
                }
                required
              />
            </div>

            <div className="control-item">
              <label>Square-Off Products</label>
              <input
                type="text"
                value={schedForm.squareoff_products}
                onChange={(e) =>
                  setSchedForm({ ...schedForm, squareoff_products: e.target.value })
                }
                placeholder="MIS"
              />
            </div>

            <div className="control-item">
              <button
                type="submit"
                className="btn-generate"
                style={{ width: '100%' }}
                disabled={busyAction !== ''}
              >
                {busyAction === 'save_sched' ? 'Saving...' : 'Save Schedule'}
              </button>
            </div>
          </div>

          <div
            className="hedger-toggles-row"
            style={{ marginTop: 0, paddingTop: '0.5rem', borderTop: 'none' }}
          >
            <label className="flatten-check">
              <input
                type="checkbox"
                checked={schedForm.enabled}
                onChange={(e) =>
                  setSchedForm({ ...schedForm, enabled: e.target.checked })
                }
              />
              Master Scheduler Enabled
            </label>

            <label className="flatten-check">
              <input
                type="checkbox"
                checked={schedForm.premarket_enabled}
                onChange={(e) =>
                  setSchedForm({ ...schedForm, premarket_enabled: e.target.checked })
                }
              />
              Auto Pre-Market Sync
            </label>

            <label className="flatten-check">
              <input
                type="checkbox"
                checked={schedForm.eod_squareoff_enabled}
                onChange={(e) =>
                  setSchedForm({ ...schedForm, eod_squareoff_enabled: e.target.checked })
                }
              />
              Auto 15:15 EOD Square-Off
            </label>

            <label className="flatten-check">
              <input
                type="checkbox"
                checked={schedForm.weekdays_only}
                onChange={(e) =>
                  setSchedForm({ ...schedForm, weekdays_only: e.target.checked })
                }
              />
              Mon–Fri Weekdays Only
            </label>
          </div>
        </form>

        {/* Manual Trigger Controls */}
        <div className="ops-action-bar">
          <button
            type="button"
            className="btn-logout"
            onClick={handlePremarketSync}
            disabled={busyAction !== ''}
          >
            {busyAction === 'premarket' ? 'Running Sync...' : 'Run Pre-Market Sync Now'}
          </button>

          <button
            type="button"
            className="btn-logout"
            onClick={() => handleEodSquareoff(true)}
            disabled={busyAction !== ''}
          >
            {busyAction === 'eod_dry' ? 'Simulating...' : 'Dry-Run EOD Square-Off'}
          </button>

          {!confirmLiveSquareoff ? (
            <button
              type="button"
              className="btn-kill"
              onClick={() => setConfirmLiveSquareoff(true)}
              disabled={busyAction !== ''}
            >
              Execute Live EOD Square-Off
            </button>
          ) : (
            <div className="confirm-kill-group">
              <button
                type="button"
                className="btn-kill"
                onClick={() => handleEodSquareoff(false)}
                disabled={busyAction !== ''}
              >
                {busyAction === 'eod_live' ? 'Flattening...' : 'Confirm Flatten MIS'}
              </button>
              <button
                type="button"
                className="btn-logout"
                onClick={() => setConfirmLiveSquareoff(false)}
              >
                Cancel
              </button>
            </div>
          )}
        </div>
      </section>

      {/* 2. Real-Time Alerting Channels & Triggers */}
      <section className="panel">
        <div className="panel-header">
          <div>
            <h3>Real-Time Alerting (Telegram &amp; Discord)</h3>
            <p className="subtitle" style={{ marginBottom: 0 }}>
              Instant push notifications for Kill Switch trips, Drift detection, AutoHedger, and EOD summaries.
            </p>
          </div>
          <span className={`ws-badge ${alertForm.enabled ? 'ws-on' : 'ws-off'}`}>
            {alertForm.enabled ? '● ALERTS ARMED' : '○ ALERTS MUTED'}
          </span>
        </div>

        <form onSubmit={handleSaveAlerts}>
          <div className="ops-channels-grid">
            {/* Telegram Card */}
            <div className="info-box">
              <div className="ops-channel-head">
                <span className="info-label" style={{ marginBottom: 0 }}>
                  Telegram Bot Channel
                </span>
                <label className="flatten-check" style={{ paddingBottom: 0 }}>
                  <input
                    type="checkbox"
                    checked={alertForm.telegram_enabled}
                    onChange={(e) =>
                      setAlertForm({ ...alertForm, telegram_enabled: e.target.checked })
                    }
                  />
                  Enabled
                </label>
              </div>

              <div className="form-group" style={{ marginTop: '0.75rem', marginBottom: '0.75rem' }}>
                <label>
                  Bot Token{' '}
                  {alertCfg?.telegram_bot_token && (
                    <span className="sub-tag">Saved: {alertCfg.telegram_bot_token}</span>
                  )}
                </label>
                <input
                  type="password"
                  value={alertForm.telegram_bot_token}
                  onChange={(e) =>
                    setAlertForm({ ...alertForm, telegram_bot_token: e.target.value })
                  }
                  placeholder={
                    alertCfg?.telegram_bot_token
                      ? 'Leave blank to keep existing token'
                      : '123456789:AAH...'
                  }
                />
              </div>

              <div className="form-group" style={{ marginBottom: 0 }}>
                <label>Chat ID</label>
                <input
                  type="text"
                  value={alertForm.telegram_chat_id}
                  onChange={(e) =>
                    setAlertForm({ ...alertForm, telegram_chat_id: e.target.value })
                  }
                  placeholder="e.g. 987654321"
                />
              </div>
            </div>

            {/* Discord Card */}
            <div className="info-box">
              <div className="ops-channel-head">
                <span className="info-label" style={{ marginBottom: 0 }}>
                  Discord Webhook Channel
                </span>
                <label className="flatten-check" style={{ paddingBottom: 0 }}>
                  <input
                    type="checkbox"
                    checked={alertForm.discord_enabled}
                    onChange={(e) =>
                      setAlertForm({ ...alertForm, discord_enabled: e.target.checked })
                    }
                  />
                  Enabled
                </label>
              </div>

              <div className="form-group" style={{ marginTop: '0.75rem', marginBottom: 0 }}>
                <label>
                  Webhook URL{' '}
                  {alertCfg?.discord_webhook_url && (
                    <span className="sub-tag">Saved: {alertCfg.discord_webhook_url}</span>
                  )}
                </label>
                <input
                  type="password"
                  value={alertForm.discord_webhook_url}
                  onChange={(e) =>
                    setAlertForm({ ...alertForm, discord_webhook_url: e.target.value })
                  }
                  placeholder={
                    alertCfg?.discord_webhook_url
                      ? 'Leave blank to keep existing webhook'
                      : 'https://discord.com...'
                  }
                />
              </div>

              <div className="kpi-sub" style={{ marginTop: '0.75rem' }}>
                Supports color-coded Discord embeds (CRITICAL red, WARNING amber, INFO green).
              </div>
            </div>
          </div>

          {/* Event Trigger Toggles */}
          <div className="hedger-toggles-row">
            <label className="flatten-check">
              <input
                type="checkbox"
                checked={alertForm.enabled}
                onChange={(e) =>
                  setAlertForm({ ...alertForm, enabled: e.target.checked })
                }
              />
              Master Alerts Enabled
            </label>

            <label className="flatten-check">
              <input
                type="checkbox"
                checked={alertForm.notify_kill_switch}
                onChange={(e) =>
                  setAlertForm({ ...alertForm, notify_kill_switch: e.target.checked })
                }
              />
              Kill Switch Trips
            </label>

            <label className="flatten-check">
              <input
                type="checkbox"
                checked={alertForm.notify_recovery_drift}
                onChange={(e) =>
                  setAlertForm({ ...alertForm, notify_recovery_drift: e.target.checked })
                }
              />
              Crash Recovery &amp; Drift
            </label>

            <label className="flatten-check">
              <input
                type="checkbox"
                checked={alertForm.notify_auto_hedger}
                onChange={(e) =>
                  setAlertForm({ ...alertForm, notify_auto_hedger: e.target.checked })
                }
              />
              AutoHedger Actions
            </label>

            <label className="flatten-check">
              <input
                type="checkbox"
                checked={alertForm.notify_eod_squareoff}
                onChange={(e) =>
                  setAlertForm({ ...alertForm, notify_eod_squareoff: e.target.checked })
                }
              />
              15:15 EOD Square-Off
            </label>

            <label className="flatten-check">
              <input
                type="checkbox"
                checked={alertForm.notify_premarket_failures}
                onChange={(e) =>
                  setAlertForm({
                    ...alertForm,
                    notify_premarket_failures: e.target.checked,
                  })
                }
              />
              Pre-Market Failures
            </label>
          </div>

          <div style={{ marginTop: '1rem', display: 'flex', justifyContent: 'flex-end' }}>
            <button
              type="submit"
              className="btn-generate"
              disabled={busyAction !== ''}
            >
              {busyAction === 'save_alerts' ? 'Saving...' : 'Save Alert Configuration'}
            </button>
          </div>
        </form>

        {/* Test Alert Dispatcher */}
        <form
          onSubmit={handleTestAlert}
          className="scanner-controls"
          style={{ marginTop: '1.25rem', marginBottom: 0 }}
        >
          <div className="control-item">
            <label>Test Alert Title</label>
            <input
              type="text"
              value={testForm.title}
              onChange={(e) => setTestForm({ ...testForm, title: e.target.value })}
              required
            />
          </div>

          <div className="control-item">
            <label>Test Message</label>
            <input
              type="text"
              value={testForm.message}
              onChange={(e) => setTestForm({ ...testForm, message: e.target.value })}
              required
            />
          </div>

          <div className="control-item">
            <label>Severity</label>
            <select
              className="oms-select"
              style={{ padding: '0.52rem 0.7rem' }}
              value={testForm.severity}
              onChange={(e) => setTestForm({ ...testForm, severity: e.target.value })}
            >
              <option value="INFO">INFO</option>
              <option value="WARNING">WARNING</option>
              <option value="CRITICAL">CRITICAL</option>
            </select>
          </div>

          <div className="control-item">
            <button
              type="submit"
              className="btn-generate"
              style={{ width: '100%' }}
              disabled={busyAction !== ''}
            >
              {busyAction === 'test_alert' ? 'Sending...' : 'Send Test Alert'}
            </button>
          </div>
        </form>
      </section>

      {/* 3. Side-by-Side Audit History: Scheduled Jobs & Alert Delivery Logs */}
      <div className="oms-workspace">
        <section className="panel">
          <h3 style={{ marginBottom: '0.9rem' }}>Scheduled &amp; Ops Events</h3>
          {opsEvents.length === 0 ? (
            <p className="subtitle" style={{ marginBottom: 0 }}>
              No scheduled or manual ops events recorded yet.
            </p>
          ) : (
            <div className="table-wrapper orders-scroll">
              <table className="signals-table">
                <thead>
                  <tr>
                    <th>Time (IST)</th>
                    <th>Job</th>
                    <th>Trigger</th>
                    <th>Status</th>
                  </tr>
                </thead>
                <tbody>
                  {opsEvents.map((ev, idx) => (
                    <tr key={ev.id ?? idx}>
                      <td>{formatIst(ev.created_at || ev.executed_at)}</td>
                      <td className="ticker-cell">{ev.job_name}</td>
                      <td>{ev.trigger_type}</td>
                      <td>
                        <span
                          className={`status-pill ${
                            ev.status === 'FAILED' || ev.status === 'ERROR'
                              ? 'st-rejected'
                              : ev.status === 'DRY_RUN'
                              ? 'st-open'
                              : 'st-complete'
                          }`}
                        >
                          {ev.status}
                        </span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>

        <section className="panel">
          <h3 style={{ marginBottom: '0.9rem' }}>Alert Delivery Logs</h3>
          {alertLogs.length === 0 ? (
            <p className="subtitle" style={{ marginBottom: 0 }}>
              No alerts dispatched yet. Click “Send Test Alert” above to verify.
            </p>
          ) : (
            <div className="audit-list">
              {alertLogs.map((log, idx) => {
                const sev = (log.severity || 'INFO').toUpperCase();
                const sevClass =
                  sev === 'CRITICAL'
                    ? 'sev-error'
                    : sev === 'WARNING'
                    ? 'sev-warn'
                    : '';
                return (
                  <div key={log.id ?? idx} className={`audit-item ${sevClass}`}>
                    <div className="audit-meta">
                      <span>
                        <strong>{log.event_type}</strong> · {log.channel || 'ALL'}
                      </span>
                      <span>
                        {log.status} · {formatIst(log.created_at)}
                      </span>
                    </div>
                    <div>
                      <strong>{log.title}:</strong> {log.message}
                    </div>
                    {log.error_detail && (
                      <div className="neg-text" style={{ marginTop: '0.25rem' }}>
                        {log.error_detail}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
