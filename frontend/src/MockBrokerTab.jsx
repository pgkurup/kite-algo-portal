import { useState, useEffect, useMemo } from 'react';

export default function MockBrokerTab({
  apiBase,
  mockStatus,
  tradingMode,
  onSwitchToMock,
  onRefreshStatus,
}) {
  const isAvailable = Boolean(mockStatus?.available);
  const isEnabled = isAvailable && Boolean(mockStatus?.enabled);

  // Playback & Chaos Controls
  const [speed, setSpeed] = useState(1);
  const [skipGaps, setSkipGaps] = useState(true);
  const [fillDelayMs, setFillDelayMs] = useState(120);
  const [partialFillPct, setPartialFillPct] = useState(100);
  const [rejectNextOrder, setRejectNextOrder] = useState(false);

  // Dataset Cloner
  const [cloneStart, setCloneStart] = useState('');
  const [cloneEnd, setCloneEnd] = useState('');
  const [cloning, setCloning] = useState(false);

  // Instruments & Spike Injector
  const [instruments, setInstruments] = useState({ all: [], spot: [], ce: [], pe: [] });
  const [contractFilter, setContractFilter] = useState('ALL'); // ALL | SPOT | CE | PE
  const [symbolSearch, setSymbolSearch] = useState('');
  const [selectedToken, setSelectedToken] = useState('');

  const [spikeStart, setSpikeStart] = useState('');
  const [durationSec, setDurationSec] = useState(30);
  const [shape, setShape] = useState('flash_wick');
  const [magnitudeMode, setMagnitudeMode] = useState('pct');
  const [magnitudeValue, setMagnitudeValue] = useState(25);
  const [spreadMode, setSpreadMode] = useState('proportional');
  const [wideSpreadPct, setWideSpreadPct] = useState(3.0);
  const [volumeMult, setVolumeMult] = useState(1.0);
  const [oiMult, setOiMult] = useState(1.0);

  const [previewPoints, setPreviewPoints] = useState([]);
  const [spikes, setSpikes] = useState([]);
  const [feedback, setFeedback] = useState({ type: '', text: '' });

  const fetchMockData = async () => {
    if (!isAvailable) return;
    try {
      const [instRes, spikesRes] = await Promise.all([
        fetch(`${apiBase}/mock/instruments`),
        fetch(`${apiBase}/mock/spikes`),
      ]);
      if (instRes.ok) {
        const instData = await instRes.json();
        setInstruments(instData);
        if (!selectedToken && instData.all?.length > 0) {
          setSelectedToken(String(instData.all[0].instrument_token));
        }
      }
      if (spikesRes.ok) {
        const spData = await spikesRes.json();
        setSpikes(spData.spikes || []);
      }
    } catch {
      // Handled by offline status card
    }
  };

  useEffect(() => {
    fetchMockData();
  }, [isAvailable]);

  const filteredInstruments = useMemo(() => {
    const pool =
      contractFilter === 'SPOT'
        ? instruments.spot
        : contractFilter === 'CE'
        ? instruments.ce
        : contractFilter === 'PE'
        ? instruments.pe
        : instruments.all;

    if (!symbolSearch.trim()) return pool || [];
    const q = symbolSearch.trim().toUpperCase();
    return (pool || []).filter((i) => i.trading_symbol.toUpperCase().includes(q));
  }, [instruments, contractFilter, symbolSearch]);

  const selectedInstObj = useMemo(
    () => (instruments.all || []).find((i) => String(i.instrument_token) === String(selectedToken)),
    [instruments, selectedToken]
  );

  // Offline State Banner
  if (!isAvailable) {
    return (
      <section className="panel">
        <div className="panel-header">
          <div>
            <h3>Mock Kite API &amp; Tick Replay Lab</h3>
            <p className="subtitle" style={{ marginBottom: 0 }}>
              Isolated simulated broker &amp; historical tick injector
            </p>
          </div>
          <span className="ws-badge ws-off">Container Offline / Disabled</span>
        </div>

        <div className="error-banner" style={{ marginTop: '0.5rem' }}>
          <strong>Mock Broker container is currently stopped.</strong> Your live and paper Zerodha flows are unaffected.
          <div style={{ marginTop: '0.5rem', fontSize: '0.82rem', color: 'var(--text-primary)' }}>
            To enable Mock Lab, start the optional container profile:
            <pre
              style={{
                background: 'var(--bg-main)',
                padding: '0.55rem 0.75rem',
                borderRadius: '6px',
                marginTop: '0.4rem',
                border: '1px solid var(--border-color)',
              }}
            >
              podman-compose --profile mock up -d
            </pre>
          </div>
        </div>
      </section>
    );
  }

  const handleToggleEnabled = async () => {
    setFeedback({ type: '', text: '' });
    try {
      const res = await fetch(`${apiBase}/mock/toggle?enabled=${!isEnabled}`, { method: 'POST' });
      if (!res.ok) throw new Error('Failed to toggle Mock Broker service');
      onRefreshStatus();
    } catch (err) {
      setFeedback({ type: 'err', text: err.message });
    }
  };

  const handlePlayback = async (action) => {
    setFeedback({ type: '', text: '' });
    try {
      const res = await fetch(`${apiBase}/mock/playback`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          action,
          speed: Number(speed),
          skip_gaps: skipGaps,
          fill_delay_ms: Number(fillDelayMs),
          partial_fill_pct: Number(partialFillPct),
          reject_next_order: rejectNextOrder,
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Playback command failed');
      if (rejectNextOrder) setRejectNextOrder(false);
      onRefreshStatus();
    } catch (err) {
      setFeedback({ type: 'err', text: err.message });
    }
  };

  const handleClone = async (e) => {
    e.preventDefault();
    if (!cloneStart || !cloneEnd) return;
    setCloning(true);
    setFeedback({ type: '', text: '' });
    try {
      const res = await fetch(`${apiBase}/mock/clone`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          start_time: new Date(cloneStart).toISOString(),
          end_time: new Date(cloneEnd).toISOString(),
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Clone failed');
      setFeedback({ type: 'ok', text: `Cloned ${data.rows_copied.toLocaleString()} ticks into mock_market_ticks.` });
      setPreviewPoints([]);
      await fetchMockData();
    } catch (err) {
      setFeedback({ type: 'err', text: err.message });
    } finally {
      setCloning(false);
    }
  };

  const buildSpikePayload = () => ({
    instrument_token: Number(selectedToken),
    trading_symbol: selectedInstObj?.trading_symbol || '',
    start_time: new Date(spikeStart).toISOString(),
    duration_sec: Number(durationSec),
    shape,
    magnitude_mode: magnitudeMode,
    magnitude_value: Number(magnitudeValue),
    spread_mode: spreadMode,
    wide_spread_pct: Number(wideSpreadPct),
    volume_multiplier: Number(volumeMult),
    oi_multiplier: Number(oiMult),
  });

  const handlePreviewSpike = async () => {
    if (!selectedToken || !spikeStart) {
      setFeedback({ type: 'err', text: 'Select a contract and spike start timestamp first.' });
      return;
    }
    setFeedback({ type: '', text: '' });
    try {
      const res = await fetch(`${apiBase}/mock/spike/preview`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(buildSpikePayload()),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Preview failed');
      setPreviewPoints(data.points || []);
    } catch (err) {
      setFeedback({ type: 'err', text: err.message });
    }
  };

  const handleApplySpike = async () => {
    if (!selectedToken || !spikeStart) return;
    setFeedback({ type: '', text: '' });
    try {
      const res = await fetch(`${apiBase}/mock/spike/apply`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(buildSpikePayload()),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Apply spike failed');
      setFeedback({
        type: 'ok',
        text: `Spike #${data.spike_id} applied across ${data.ticks_modified} ticks.`,
      });
      await fetchMockData();
    } catch (err) {
      setFeedback({ type: 'err', text: err.message });
    }
  };

  const handleUndoSpike = async (spikeId) => {
    try {
      const res = await fetch(`${apiBase}/mock/spikes/${spikeId}`, { method: 'DELETE' });
      if (!res.ok) throw new Error('Failed to revert spike');
      setFeedback({ type: 'ok', text: `Reverted Spike #${spikeId} back to original ticks.` });
      await fetchMockData();
    } catch (err) {
      setFeedback({ type: 'err', text: err.message });
    }
  };

  // Render SVG Before/After Preview
  const renderPreviewSvg = () => {
    if (previewPoints.length < 2) return null;
    const allVals = previewPoints.flatMap((p) => [p.before, p.after]);
    const minV = Math.min(...allVals);
    const maxV = Math.max(...allVals);
    const span = maxV - minV || 1;
    const w = 600;
    const h = 140;

    const toCoords = (key) =>
      previewPoints
        .map((p, idx) => {
          const x = (idx / (previewPoints.length - 1)) * w;
          const y = h - 12 - ((p[key] - minV) / span) * (h - 24);
          return `${x.toFixed(1)},${y.toFixed(1)}`;
        })
        .join(' ');

    return (
      <div className="equity-chart-wrap" style={{ marginTop: '1rem' }}>
        <div className="equity-chart-legend">
          <span>
            Before (Dashed): <strong>{previewPoints[0].before}</strong>
          </span>
          <span>
            Peak/Trough After: <strong>{Math.max(...previewPoints.map((p) => p.after))} / {Math.min(...previewPoints.map((p) => p.after))}</strong>
          </span>
          <span>
            Window: <strong>{previewPoints[0].time} → {previewPoints[previewPoints.length - 1].time}</strong>
          </span>
        </div>
        <svg viewBox={`0 0 ${w} ${h}`} className="equity-svg" style={{ height: '140px' }}>
          <polyline
            fill="none"
            stroke="#8b949e"
            strokeWidth="2"
            strokeDasharray="4 4"
            points={toCoords('before')}
          />
          <polyline fill="none" stroke="#6366f1" strokeWidth="2.5" points={toCoords('after')} />
        </svg>
      </div>
    );
  };

  return (
    <div className="oms-dashboard">
      {feedback.text && (
        <div className={`order-feedback ${feedback.type === 'ok' ? 'fb-ok' : 'fb-err'}`}>
          {feedback.text}
        </div>
      )}

      {/* 1. Service & Replay Playback Bar */}
      <section className="panel">
        <div className="panel-header">
          <div>
            <h3>Mock Kite API &amp; Replay Controller</h3>
            <p className="subtitle" style={{ marginBottom: 0 }}>
              Saved Clock:{' '}
              <strong>
                {mockStatus?.current_replay_time
                  ? new Date(mockStatus.current_replay_time).toLocaleString('en-IN')
                  : 'Idle / Ready'}
              </strong>
            </p>
          </div>

          <div style={{ display: 'flex', gap: '0.5rem', flexWrap: 'wrap', alignItems: 'center' }}>
            <span className={`ws-badge ${isEnabled ? 'ws-on' : 'ws-off'}`}>
              {isEnabled ? `Service ON (${mockStatus.replay_state})` : 'Service Disabled'}
            </span>
            <button
              type="button"
              className={isEnabled ? 'btn-strat-stop' : 'btn-strat-start'}
              onClick={handleToggleEnabled}
            >
              {isEnabled ? 'Disable Mock API' : 'Enable Mock API'}
            </button>
            {isEnabled && tradingMode !== 'MOCK' && (
              <button type="button" className="btn-generate" onClick={onSwitchToMock}>
                Switch Active Mode → MOCK
              </button>
            )}
          </div>
        </div>

        <div className="scanner-controls" style={{ marginBottom: 0 }}>
          <div className="control-item">
            <label>Replay Speed</label>
            <select
              className="oms-select"
              style={{ padding: '0.5rem' }}
              value={speed}
              disabled={!isEnabled}
              onChange={(e) => setSpeed(Number(e.target.value))}
            >
              <option value={1}>1x (Real-Time)</option>
              <option value={2}>2x Speed</option>
              <option value={5}>5x Speed</option>
            </select>
          </div>

          <div className="control-item">
            <label>Fill Latency (ms)</label>
            <input
              type="number"
              min="0"
              max="5000"
              value={fillDelayMs}
              disabled={!isEnabled}
              onChange={(e) => setFillDelayMs(e.target.value)}
            />
          </div>

          <div className="control-item">
            <label>Partial Fill (%)</label>
            <input
              type="number"
              min="10"
              max="100"
              step="10"
              value={partialFillPct}
              disabled={!isEnabled}
              onChange={(e) => setPartialFillPct(e.target.value)}
            />
          </div>

          <div className="control-item">
            <label className="flatten-check" style={{ paddingBottom: 0 }}>
              <input
                type="checkbox"
                checked={skipGaps}
                disabled={!isEnabled}
                onChange={(e) => setSkipGaps(e.target.checked)}
              />
              Skip &gt;5s Idle Gaps
            </label>
            <label className="flatten-check" style={{ paddingBottom: 0, marginTop: '0.35rem' }}>
              <input
                type="checkbox"
                checked={rejectNextOrder}
                disabled={!isEnabled}
                onChange={(e) => setRejectNextOrder(e.target.checked)}
              />
              Reject Next Order
            </label>
          </div>

          <div style={{ display: 'flex', gap: '0.4rem', flexWrap: 'wrap' }}>
            <button
              type="button"
              className="btn-strat-start"
              disabled={!isEnabled || mockStatus.replay_state === 'RUNNING'}
              onClick={() => handlePlayback('RUNNING')}
            >
              ▶ Start
            </button>
            <button
              type="button"
              className="btn-strat-pause"
              disabled={!isEnabled || mockStatus.replay_state !== 'RUNNING'}
              onClick={() => handlePlayback('PAUSED')}
            >
              ⏸ Pause
            </button>
            <button
              type="button"
              className="btn-strat-stop"
              disabled={!isEnabled || mockStatus.replay_state === 'STOPPED'}
              onClick={() => handlePlayback('STOPPED')}
            >
              ⏹ Stop
            </button>
          </div>
        </div>
      </section>

      {/* 2. Dataset Cloner */}
      <section className="panel">
        <div className="panel-header">
          <div>
            <h3>1. Clone Recorded Session to Mock Sandbox</h3>
            <p className="subtitle" style={{ marginBottom: 0 }}>
              Copies ticks from <code>market_ticks</code> into isolated <code>mock_market_ticks</code>
            </p>
          </div>
          <span className="scan-summary">
            Loaded Contracts: <strong>{instruments.all?.length || 0}</strong> (CE: {instruments.ce?.length || 0} | PE: {instruments.pe?.length || 0})
          </span>
        </div>

        <form className="scanner-controls" style={{ marginBottom: 0 }} onSubmit={handleClone}>
          <div className="control-item">
            <label>Session Start (IST)</label>
            <input
              type="datetime-local"
              step="1"
              value={cloneStart}
              disabled={!isEnabled}
              onChange={(e) => setCloneStart(e.target.value)}
              required
            />
          </div>
          <div className="control-item">
            <label>Session End (IST)</label>
            <input
              type="datetime-local"
              step="1"
              value={cloneEnd}
              disabled={!isEnabled}
              onChange={(e) => setCloneEnd(e.target.value)}
              required
            />
          </div>
          <button type="submit" className="btn-generate" disabled={!isEnabled || cloning}>
            {cloning ? 'Cloning Ticks...' : 'Clone & Reset Sandbox'}
          </button>
        </form>
      </section>

      {/* 3. Spike & Market Condition Injector */}
      <section className="panel">
        <div className="panel-header">
          <div>
            <h3>2. Inject Price Spike &amp; Condition</h3>
            <p className="subtitle" style={{ marginBottom: 0 }}>
              Filter by SPOT, Available CE, or Available PE contracts in the cloned session
            </p>
          </div>

          <div className="mode-switch">
            {['ALL', 'SPOT', 'CE', 'PE'].map((tab) => (
              <button
                key={tab}
                type="button"
                className={contractFilter === tab ? 'active-paper' : ''}
                onClick={() => setContractFilter(tab)}
              >
                {tab}
              </button>
            ))}
          </div>
        </div>

        <div className="scanner-controls">
          <div className="control-item">
            <label>Filter Symbol</label>
            <input
              type="text"
              placeholder="e.g. 24500CE"
              value={symbolSearch}
              disabled={!isEnabled}
              onChange={(e) => setSymbolSearch(e.target.value)}
            />
          </div>

          <div className="control-item" style={{ gridColumn: 'span 2' }}>
            <label>Target Contract ({filteredInstruments.length} available)</label>
            <select
              className="oms-select"
              style={{ padding: '0.5rem' }}
              value={selectedToken}
              disabled={!isEnabled}
              onChange={(e) => setSelectedToken(e.target.value)}
            >
              {filteredInstruments.length === 0 && <option value="">No cloned contracts found</option>}
              {filteredInstruments.map((inst) => (
                <option key={inst.instrument_token} value={inst.instrument_token}>
                  [{inst.option_type}] {inst.trading_symbol} ({inst.instrument_token})
                </option>
              ))}
            </select>
          </div>

          <div className="control-item">
            <label>Spike Start Time (IST)</label>
            <input
              type="datetime-local"
              step="1"
              value={spikeStart}
              disabled={!isEnabled}
              onChange={(e) => setSpikeStart(e.target.value)}
            />
          </div>

          <div className="control-item">
            <label>Duration (Sec)</label>
            <input
              type="number"
              min="1"
              max="3600"
              value={durationSec}
              disabled={!isEnabled}
              onChange={(e) => setDurationSec(e.target.value)}
            />
          </div>

          <div className="control-item">
            <label>Trajectory Shape</label>
            <select
              className="oms-select"
              style={{ padding: '0.5rem' }}
              value={shape}
              disabled={!isEnabled}
              onChange={(e) => setShape(e.target.value)}
            >
              <option value="flash_wick">Flash Wick (SL Hunt)</option>
              <option value="step_hold">Step / Breakout Hold</option>
              <option value="v_whipsaw">V-Shape / Whipsaw</option>
              <option value="gradual_drift">Gradual Drift</option>
            </select>
          </div>

          <div className="control-item">
            <label>Magnitude Unit</label>
            <select
              className="oms-select"
              style={{ padding: '0.5rem' }}
              value={magnitudeMode}
              disabled={!isEnabled}
              onChange={(e) => setMagnitudeMode(e.target.value)}
            >
              <option value="pct">% Change</option>
              <option value="pts">Points (+/-)</option>
            </select>
          </div>

          <div className="control-item">
            <label>Magnitude Value</label>
            <input
              type="number"
              step="0.5"
              value={magnitudeValue}
              disabled={!isEnabled}
              onChange={(e) => setMagnitudeValue(e.target.value)}
            />
          </div>

          <div className="control-item">
            <label>Bid/Ask Spread</label>
            <select
              className="oms-select"
              style={{ padding: '0.5rem' }}
              value={spreadMode}
              disabled={!isEnabled}
              onChange={(e) => setSpreadMode(e.target.value)}
            >
              <option value="proportional">Proportional</option>
              <option value="wide_illiquid">Wide / Illiquid ({wideSpreadPct}%)</option>
            </select>
          </div>

          <div className="control-item">
            <label>Volume Multiplier</label>
            <input
              type="number"
              step="0.5"
              min="0.1"
              value={volumeMult}
              disabled={!isEnabled}
              onChange={(e) => setVolumeMult(e.target.value)}
            />
          </div>

          <div className="control-item">
            <label>OI Multiplier</label>
            <input
              type="number"
              step="0.1"
              min="0.1"
              value={oiMult}
              disabled={!isEnabled}
              onChange={(e) => setOiMult(e.target.value)}
            />
          </div>
        </div>

        <div style={{ display: 'flex', gap: '0.75rem', flexWrap: 'wrap' }}>
          <button type="button" className="btn-logout" disabled={!isEnabled} onClick={handlePreviewSpike}>
            Preview Curve
          </button>
          <button type="button" className="btn-generate" disabled={!isEnabled} onClick={handleApplySpike}>
            Apply Spike to Mock Ticks
          </button>
        </div>

        {renderPreviewSvg()}

        {/* Applied Spikes Undo Ledger */}
        {spikes.length > 0 && (
          <div className="table-wrapper" style={{ marginTop: '1.25rem' }}>
            <table className="signals-table">
              <thead>
                <tr>
                  <th>ID</th>
                  <th>Contract</th>
                  <th>Window</th>
                  <th>Shape</th>
                  <th>Magnitude</th>
                  <th className="num">Action</th>
                </tr>
              </thead>
              <tbody>
                {spikes.map((sp) => (
                  <tr key={sp.spike_id}>
                    <td className="rank-cell">#{sp.spike_id}</td>
                    <td className="ticker-cell">{sp.trading_symbol}</td>
                    <td>
                      {new Date(sp.start_time).toLocaleTimeString('en-IN')} →{' '}
                      {new Date(sp.end_time).toLocaleTimeString('en-IN')}
                    </td>
                    <td>{sp.shape}</td>
                    <td>{sp.magnitude_label}</td>
                    <td className="num">
                      <button
                        type="button"
                        className="btn-strat-stop"
                        onClick={() => handleUndoSpike(sp.spike_id)}
                      >
                        Undo
                      </button>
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
