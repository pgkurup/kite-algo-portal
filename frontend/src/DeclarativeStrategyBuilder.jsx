import { useState, useEffect } from 'react';

const BLANK_OPERAND = { field: 'CLOSE', tf: '', period: 14, multiplier: 2.0, offset: 0, value: 0 };
const BLANK_RULE = {
  type: 'COMPARE',
  left: { ...BLANK_OPERAND, field: 'EMA', period: 9 },
  op: 'CROSSES_ABOVE',
  right: { ...BLANK_OPERAND, field: 'EMA', period: 21 },
  count: 3,
};
const BLANK_LEG = {
  leg_id: 'LEG_1',
  action: 'BUY',
  option_type: 'CE',
  expiry: 'WEEKLY',
  strike: { mode: 'ATM', steps: 1, offset: 0, fixed_strike: 24000, target_premium: 100, target_delta: 0.5 },
  lots: 1,
  product: 'MIS',
  order_type: 'MARKET',
  entry_signal: null,
};


const DEFAULT_DEFINITION = {
  strategy_id: 'NIFTY_EMA_CUSTOM',
  name: 'NIFTY EMA Crossover Option',
  description: 'Custom declarative strategy',
  version: 1,
  underlying: 'NIFTY',
  schedule: {
    entry_start: '09:20:00',
    entry_end: '14:45:00',
    force_exit: '15:15:00',
    max_entries_per_day: 2,
    cooldown_seconds: 60,
  },
  signals: {
    ENTRY: {
      timeframe: '5m',
      logic: 'ALL',
      rules: [{ ...BLANK_RULE }],
    },
  },
  entry_signal: 'ENTRY',
  exit_signal: '',
  legs: [{ ...BLANK_LEG }],
  risk: {
    pnl_basis: 'ENTRY_PREMIUM',
    allocated_capital: 100000,
    combined_target: 30,
    combined_sl: 15,
    leg_target: 0,
    leg_sl: 0,
    max_hold_candles: 0,
    trailing_sl: { enabled: false, activation: 15, trail: 5 },
  },
};

const SAMPLE_XML = `<Strategy id="NIFTY_STRADDLE_920" version="1.0">
  <Details>
    <Name>NIFTY 9:20 Short Straddle</Name>
    <Description>Sells ATM CE &amp; PE when 1m close &gt; 0</Description>
    <Underlying>NIFTY</Underlying>
  </Details>
  <TechnicalSignals>
    <Signal id="ENTRY" timeframe="1m" logic="AND">
      <Condition field="CLOSE" operator="GREATER_THAN" value="0" />
    </Signal>
  </TechnicalSignals>
  <Entry>
    <StartTime>09:20:00</StartTime>
    <EndTime>09:25:00</EndTime>
    <Trigger signal="ENTRY" />
    <Legs>
      <Leg id="CE_LEG">
        <Action>SELL</Action>
        <OptionType>CE</OptionType>
        <Expiry type="WEEKLY" />
        <Strike type="ATM" />
        <Lots>1</Lots>
        <Product>MIS</Product>
        <OrderType>MARKET</OrderType>
      </Leg>
      <Leg id="PE_LEG">
        <Action>SELL</Action>
        <OptionType>PE</OptionType>
        <Expiry type="WEEKLY" />
        <Strike type="ATM" />
        <Lots>1</Lots>
        <Product>MIS</Product>
        <OrderType>MARKET</OrderType>
      </Leg>
    </Legs>
  </Entry>
  <Exit>
    <ExitTime>15:15:00</ExitTime>
    <Rules>
      <Rule type="COMBINED_TARGET" unit="PERCENT" value="25" />
      <Rule type="COMBINED_STOPLOSS" unit="PERCENT" value="20" />
    </Rules>
  </Exit>
</Strategy>`;
const FIELDS = ['OPEN', 'HIGH', 'LOW', 'CLOSE', 'SMA', 'EMA', 'RSI', 'ATR', 'SUPERTREND', 'BB_UPPER', 'BB_LOWER', 'CONST'];
const OPS = ['GT', 'GTE', 'LT', 'LTE', 'EQ', 'NEQ', 'CROSSES_ABOVE', 'CROSSES_BELOW'];
const TIMEFRAMES = ['1m', '3m', '5m', '10m', '15m', '30m', '60m'];
const STRIKE_MODES = ['ATM', 'ITM', 'OTM', 'OFFSET', 'FIXED', 'PREMIUM', 'DELTA'];

export default function DeclarativeStrategyBuilder({
  apiBase,
  editingRecord,
  onSaved,
  onCancel,
}) {
  const isEditing = Boolean(editingRecord);
  const [subTab, setSubTab] = useState('visual');
  const [def, setDef] = useState(() => structuredClone(DEFAULT_DEFINITION));
  const [xmlText, setXmlText] = useState(SAMPLE_XML);
  const [sourceXml, setSourceXml] = useState(null);
  const [jsonText, setJsonText] = useState('');
  const [busy, setBusy] = useState('');
  const [localError, setLocalError] = useState('');
  const [localOk, setLocalOk] = useState('');

  useEffect(() => {
    if (editingRecord?.definition) {
      const cloned = JSON.parse(JSON.stringify(editingRecord.definition));
      if (!cloned.risk?.trailing_sl) {
        cloned.risk = { ...cloned.risk, trailing_sl: { enabled: false, activation: 0, trail: 0 } };
      }
      setDef(cloned);
      setJsonText(JSON.stringify(cloned, null, 2));
      setSourceXml(editingRecord.source_xml || null);
      if (editingRecord.source_xml) {
        setXmlText(editingRecord.source_xml);
      }
      setSubTab('visual');
    } else {
      const fresh = JSON.parse(JSON.stringify(DEFAULT_DEFINITION));
      setDef(fresh);
      setJsonText(JSON.stringify(fresh, null, 2));
      setSourceXml(null);
    }
    setLocalError('');
    setLocalOk('');
  }, [editingRecord]);

  const syncDefAndJson = (updater) => {
    setDef((prev) => {
      const next = typeof updater === 'function' ? updater(prev) : updater;
      setJsonText(JSON.stringify(next, null, 2));
      return next;
    });
  };

  const handleXmlFileUpload = (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = (ev) => {
      setXmlText(String(ev.target?.result || ''));
      setLocalOk(`Loaded XML file: ${file.name}`);
      setLocalError('');
    };
    reader.readAsText(file);
  };

  const handleConvertXml = async () => {
    setBusy('xml');
    setLocalError('');
    setLocalOk('');
    try {
      const res = await fetch(`${apiBase}/declarative-strategies/convert-xml`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ xml: xmlText }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'XML conversion failed');

      syncDefAndJson(data.definition);
      setSourceXml(xmlText);
      setSubTab('visual');
      setLocalOk(`Converted XML into "${data.definition.strategy_id}". Review settings and click Save Strategy.`);
    } catch (err) {
      setLocalError(err.message);
    } finally {
      setBusy('');
    }
  };
  const handleApplyJson = () => {
    setLocalError('');
    try {
      const parsed = JSON.parse(jsonText);
      setDef(parsed);
      setLocalOk('Applied JSON edits to Visual Builder.');
    } catch (err) {
      setLocalError(`Invalid JSON syntax: ${err.message}`);
    }
  };

  const handleValidate = async () => {
    setBusy('validate');
    setLocalError('');
    setLocalOk('');
    try {
      const payloadDef = subTab === 'json' ? JSON.parse(jsonText) : def;
      const res = await fetch(`${apiBase}/declarative-strategies/validate`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ definition: payloadDef }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Validation failed');
      syncDefAndJson(data.definition);
      setLocalOk(`Valid strategy definition (${data.underlying}, ${data.legs} leg(s), signals: ${data.signals.join(', ')}).`);
    } catch (err) {
      setLocalError(err.message);
    } finally {
      setBusy('');
    }
  };

  const handleSave = async () => {
    setBusy('save');
    setLocalError('');
    setLocalOk('');
    try {
      const payloadDef = subTab === 'json' ? JSON.parse(jsonText) : def;
      if (isEditing && payloadDef.version === editingRecord.definition?.version) {
        payloadDef.version = (Number(payloadDef.version) || 1) + 1;
      }
      const res = await fetch(`${apiBase}/declarative-strategies`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ definition: payloadDef, source_xml: sourceXml }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Failed to save strategy');
      onSaved(data);
    } catch (err) {
      setLocalError(err.message);
    } finally {
      setBusy('');
    }
  };

  const addSignalBlock = (sigKey) => {
    const key = sigKey.trim().toUpperCase();
    if (!key || def.signals[key]) return;
    syncDefAndJson((prev) => ({
      ...prev,
      signals: {
        ...prev.signals,
        [key]: { timeframe: '5m', logic: 'ALL', rules: [{ ...BLANK_RULE }] },
      },
      ...(key === 'ENTRY' && !prev.entry_signal ? { entry_signal: 'ENTRY' } : {}),
      ...(key === 'EXIT' && !prev.exit_signal ? { exit_signal: 'EXIT' } : {}),
    }));
  };

  const removeSignalBlock = (sigKey) => {
    syncDefAndJson((prev) => {
      const nextSignals = { ...prev.signals };
      delete nextSignals[sigKey];
      return {
        ...prev,
        signals: nextSignals,
        entry_signal: prev.entry_signal === sigKey ? '' : prev.entry_signal,
        exit_signal: prev.exit_signal === sigKey ? '' : prev.exit_signal,
      };
    });
  };
  const updateRule = (sigKey, ruleIdx, patch) => {
    syncDefAndJson((prev) => {
      const sig = prev.signals[sigKey];
      const nextRules = sig.rules.map((r, idx) => (idx === ruleIdx ? { ...r, ...patch } : r));
      return {
        ...prev,
        signals: { ...prev.signals, [sigKey]: { ...sig, rules: nextRules } },
      };
    });
  };

  const updateOperand = (sigKey, ruleIdx, side, patch) => {
    const cur = def.signals[sigKey].rules[ruleIdx][side];
    updateRule(sigKey, ruleIdx, { [side]: { ...cur, ...patch } });
  };

  const updateLeg = (idx, patch) => {
    syncDefAndJson((prev) => ({
      ...prev,
      legs: prev.legs.map((l, i) => (i === idx ? { ...l, ...patch } : l)),
    }));
  };

  const addLeg = () => {
    syncDefAndJson((prev) => ({
      ...prev,
      legs: [
        ...prev.legs,
        {
          ...BLANK_LEG,
          leg_id: `LEG_${prev.legs.length + 1}`,
          option_type: prev.legs.length % 2 === 1 ? 'PE' : 'CE',
        },
      ],
    }));
  };

  const removeLeg = (idx) => {
    if (def.legs.length <= 1) return;
    syncDefAndJson((prev) => ({
      ...prev,
      legs: prev.legs.filter((_, i) => i !== idx),
    }));
  };

  const renderOperandInputs = (sigKey, rIdx, side, operand) => {
    const needsPeriod = ['SMA', 'EMA', 'RSI', 'ATR', 'SUPERTREND', 'BB_UPPER', 'BB_LOWER'].includes(operand.field);
    const needsMult = ['SUPERTREND', 'BB_UPPER', 'BB_LOWER'].includes(operand.field);
    const isConst = operand.field === 'CONST';

    return (
      <div style={{ display: 'flex', gap: '0.4rem', flexWrap: 'wrap', alignItems: 'center' }}>
        <select
          className="oms-select"
          value={operand.field}
          onChange={(e) => updateOperand(sigKey, rIdx, side, { field: e.target.value })}
        >
          {FIELDS.map((f) => (
            <option key={f} value={f}>{f}</option>
          ))}
        </select>

        {isConst ? (
          <input
            type="number"
            step="any"
            style={{ width: '90px' }}
            placeholder="Value"
            value={operand.value ?? 0}
            onChange={(e) => updateOperand(sigKey, rIdx, side, { value: Number(e.target.value) })}
          />
        ) : (
          <>
            <select
              className="oms-select"
              value={operand.tf || ''}
              title="Override timeframe (blank = signal timeframe)"
              onChange={(e) => updateOperand(sigKey, rIdx, side, { tf: e.target.value || null })}
            >
              <option value="">Signal TF</option>
              {TIMEFRAMES.map((tf) => (
                <option key={tf} value={tf}>{tf}</option>
              ))}
            </select>
            {needsPeriod && (
              <input
                type="number"
                min="1"
                style={{ width: '68px' }}
                title="Period"
                placeholder="Period"
                value={operand.period ?? 14}
                onChange={(e) => updateOperand(sigKey, rIdx, side, { period: Number(e.target.value) })}
              />
            )}
            {needsMult && (
              <input
                type="number"
                step="0.1"
                style={{ width: '68px' }}
                title="Multiplier"
                placeholder="Mult"
                value={operand.multiplier ?? 2}
                onChange={(e) => updateOperand(sigKey, rIdx, side, { multiplier: Number(e.target.value) })}
              />
            )}
            <input
              type="number"
              step="any"
              style={{ width: '74px' }}
              title="Point Offset (+/-)"
              placeholder="+/- Pts"
              value={operand.offset ?? 0}
              onChange={(e) => updateOperand(sigKey, rIdx, side, { offset: Number(e.target.value) })}
            />
          </>
        )}
      </div>
    );
  };
  return (
    <div className="param-editor" style={{ marginTop: '1rem', border: '1px solid #334155' }}>
      <div className="panel-header" style={{ marginBottom: '0.75rem' }}>
        <div>
          <h4 style={{ margin: 0 }}>
            {isEditing ? `Edit Strategy: ${def.strategy_id}` : 'Create / Upload Declarative Strategy'}
          </h4>
          <p className="subtitle" style={{ marginBottom: 0 }}>
            Build visually, import a Strategy XML file, or edit raw JSON directly.
          </p>
        </div>
        <div style={{ display: 'flex', gap: '0.4rem' }}>
          <button
            type="button"
            className={subTab === 'visual' ? 'btn-generate' : 'btn-logout'}
            onClick={() => setSubTab('visual')}
          >
            Visual Builder
          </button>
          <button
            type="button"
            className={subTab === 'xml' ? 'btn-generate' : 'btn-logout'}
            onClick={() => setSubTab('xml')}
          >
            Import XML
          </button>
          <button
            type="button"
            className={subTab === 'json' ? 'btn-generate' : 'btn-logout'}
            onClick={() => {
              setJsonText(JSON.stringify(def, null, 2));
              setSubTab('json');
            }}
          >
            Raw JSON
          </button>
        </div>
      </div>

      {localError && (
        <div className="order-feedback fb-err" style={{ marginBottom: '0.75rem' }}>
          {localError}
        </div>
      )}
      {localOk && (
        <div className="reconcile-banner banner-ok" style={{ marginBottom: '0.75rem' }}>
          {localOk}
        </div>
      )}

      {subTab === 'xml' && (
        <div>
          <div style={{ display: 'flex', gap: '0.75rem', alignItems: 'center', marginBottom: '0.6rem', flexWrap: 'wrap' }}>
            <label className="btn-logout" style={{ cursor: 'pointer', display: 'inline-block' }}>
              Upload .xml File
              <input type="file" accept=".xml,text/xml" style={{ display: 'none' }} onChange={handleXmlFileUpload} />
            </label>
            <button type="button" className="btn-logout" onClick={() => setXmlText(SAMPLE_XML)}>
              Load Sample 9:20 Straddle XML
            </button>
          </div>
          <textarea
            rows={14}
            style={{ width: '100%', fontFamily: 'monospace', fontSize: '0.82rem', background: '#0f172a', color: '#e2e8f0', padding: '0.65rem', borderRadius: '6px', border: '1px solid #334155' }}
            value={xmlText}
            onChange={(e) => setXmlText(e.target.value)}
            placeholder="Paste your Strategy XML here..."
          />
          <div style={{ marginTop: '0.65rem', display: 'flex', justifyContent: 'flex-end' }}>
            <button type="button" className="btn-generate" onClick={handleConvertXml} disabled={busy === 'xml'}>
              {busy === 'xml' ? 'Converting XML...' : 'Convert XML to Strategy Form'}
            </button>
          </div>
        </div>
      )}

      {subTab === 'json' && (
        <div>
          <textarea
            rows={16}
            style={{ width: '100%', fontFamily: 'monospace', fontSize: '0.82rem', background: '#0f172a', color: '#e2e8f0', padding: '0.65rem', borderRadius: '6px', border: '1px solid #334155' }}
            value={jsonText}
            onChange={(e) => setJsonText(e.target.value)}
          />
          <div style={{ marginTop: '0.65rem', display: 'flex', justifyContent: 'flex-end', gap: '0.5rem' }}>
            <button type="button" className="btn-logout" onClick={handleApplyJson}>
              Sync JSON to Visual Form
            </button>
          </div>
        </div>
      )}
      {subTab === 'visual' && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '1rem' }}>
          <div className="risk-grid">
            <div className="control-item">
              <label>Strategy ID (Unique, A-Z / 0-9 / _)</label>
              <input
                type="text"
                value={def.strategy_id}
                disabled={isEditing}
                onChange={(e) => syncDefAndJson({ ...def, strategy_id: e.target.value.toUpperCase() })}
              />
            </div>
            <div className="control-item">
              <label>Display Name</label>
              <input
                type="text"
                value={def.name}
                onChange={(e) => syncDefAndJson({ ...def, name: e.target.value })}
              />
            </div>
            <div className="control-item">
              <label>Underlying Index</label>
              <select
                className="oms-select"
                value={def.underlying}
                onChange={(e) => syncDefAndJson({ ...def, underlying: e.target.value })}
              >
                {['NIFTY', 'BANKNIFTY', 'FINNIFTY', 'MIDCPNIFTY', 'SENSEX', 'BANKEX'].map((u) => (
                  <option key={u} value={u}>{u}</option>
                ))}
              </select>
            </div>
            <div className="control-item">
              <label>Description</label>
              <input
                type="text"
                value={def.description || ''}
                onChange={(e) => syncDefAndJson({ ...def, description: e.target.value })}
              />
            </div>
          </div>

          <div className="risk-grid">
            <div className="control-item">
              <label>Entry Start (IST)</label>
              <input
                type="text"
                value={def.schedule.entry_start}
                onChange={(e) => syncDefAndJson({ ...def, schedule: { ...def.schedule, entry_start: e.target.value } })}
              />
            </div>
            <div className="control-item">
              <label>Entry End (IST)</label>
              <input
                type="text"
                value={def.schedule.entry_end}
                onChange={(e) => syncDefAndJson({ ...def, schedule: { ...def.schedule, entry_end: e.target.value } })}
              />
            </div>
            <div className="control-item">
              <label>Force Square-Off (IST)</label>
              <input
                type="text"
                value={def.schedule.force_exit}
                onChange={(e) => syncDefAndJson({ ...def, schedule: { ...def.schedule, force_exit: e.target.value } })}
              />
            </div>
            <div className="control-item">
              <label>Max Entries / Day</label>
              <input
                type="number"
                min="1"
                max="20"
                value={def.schedule.max_entries_per_day}
                onChange={(e) =>
                  syncDefAndJson({ ...def, schedule: { ...def.schedule, max_entries_per_day: Number(e.target.value) } })
                }
              />
            </div>
            <div className="control-item">
              <label>Re-Entry Cooldown (sec)</label>
              <input
                type="number"
                min="0"
                value={def.schedule.cooldown_seconds}
                onChange={(e) =>
                  syncDefAndJson({ ...def, schedule: { ...def.schedule, cooldown_seconds: Number(e.target.value) } })
                }
              />
            </div>
          </div>
          <div style={{ borderTop: '1px solid #334155', paddingTop: '0.75rem' }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '0.5rem', flexWrap: 'wrap', gap: '0.5rem' }}>
              <strong>Technical Signals &amp; Triggers</strong>
              <div style={{ display: 'flex', gap: '0.4rem', alignItems: 'center', flexWrap: 'wrap' }}>
                <span className="kpi-sub">Entry Trigger:</span>
                <select
                  className="oms-select"
                  value={def.entry_signal || ''}
                  onChange={(e) => syncDefAndJson({ ...def, entry_signal: e.target.value || null })}
                >
                  <option value="">(None)</option>
                  {Object.keys(def.signals).map((k) => (
                    <option key={k} value={k}>{k}</option>
                  ))}
                </select>
                <span className="kpi-sub">Exit Trigger:</span>
                <select
                  className="oms-select"
                  value={def.exit_signal || ''}
                  onChange={(e) => syncDefAndJson({ ...def, exit_signal: e.target.value || null })}
                >
                  <option value="">(None)</option>
                  {Object.keys(def.signals).map((k) => (
                    <option key={k} value={k}>{k}</option>
                  ))}
                </select>
                {!def.signals.ENTRY && (
                  <button type="button" className="btn-logout" onClick={() => addSignalBlock('ENTRY')}>
                    + ENTRY Signal
                  </button>
                )}
                {!def.signals.EXIT && (
                  <button type="button" className="btn-logout" onClick={() => addSignalBlock('EXIT')}>
                    + EXIT Signal
                  </button>
                )}
              </div>
            </div>

            {Object.entries(def.signals).map(([sigKey, sigSpec]) => (
              <div key={sigKey} style={{ background: '#0f172a', padding: '0.65rem', borderRadius: '6px', marginBottom: '0.6rem', border: '1px solid #1e293b' }}>
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '0.5rem', flexWrap: 'wrap', gap: '0.5rem' }}>
                  <div style={{ display: 'flex', gap: '0.5rem', alignItems: 'center' }}>
                    <span className="status-pill st-open">{sigKey}</span>
                    <select
                      className="oms-select"
                      value={sigSpec.timeframe}
                      onChange={(e) =>
                        syncDefAndJson({
                          ...def,
                          signals: { ...def.signals, [sigKey]: { ...sigSpec, timeframe: e.target.value } },
                        })
                      }
                    >
                      {TIMEFRAMES.map((tf) => (
                        <option key={tf} value={tf}>{tf} candles</option>
                      ))}
                    </select>
                    <select
                      className="oms-select"
                      value={sigSpec.logic}
                      onChange={(e) =>
                        syncDefAndJson({
                          ...def,
                          signals: { ...def.signals, [sigKey]: { ...sigSpec, logic: e.target.value } },
                        })
                      }
                    >
                      <option value="ALL">Match ALL rules (AND)</option>
                      <option value="ANY">Match ANY rule (OR)</option>
                    </select>
                  </div>
                  <div style={{ display: 'flex', gap: '0.4rem' }}>
                    <button
                      type="button"
                      className="btn-logout"
                      onClick={() =>
                        syncDefAndJson({
                          ...def,
                          signals: {
                            ...def.signals,
                            [sigKey]: { ...sigSpec, rules: [...sigSpec.rules, { ...BLANK_RULE }] },
                          },
                        })
                      }
                    >
                      + Add Condition
                    </button>
                    <button type="button" className="btn-strat-stop" onClick={() => removeSignalBlock(sigKey)}>
                      Remove Signal
                    </button>
                  </div>
                </div>

                {sigSpec.rules.map((rule, rIdx) => (
                  <div key={rIdx} style={{ display: 'flex', gap: '0.45rem', alignItems: 'center', flexWrap: 'wrap', marginBottom: '0.4rem' }}>
                    <select
                      className="oms-select"
                      value={rule.type}
                      onChange={(e) => updateRule(sigKey, rIdx, { type: e.target.value })}
                    >
                      <option value="COMPARE">COMPARE</option>
                      <option value="CONSECUTIVE">CONSECUTIVE</option>
                    </select>

                    {rule.type === 'CONSECUTIVE' && (
                      <input
                        type="number"
                        min="2"
                        max="20"
                        style={{ width: '60px' }}
                        value={rule.count ?? 3}
                        onChange={(e) => updateRule(sigKey, rIdx, { count: Number(e.target.value) })}
                      />
                    )}

                    {renderOperandInputs(sigKey, rIdx, 'left', rule.left)}

                    <select
                      className="oms-select"
                      value={rule.op}
                      onChange={(e) => updateRule(sigKey, rIdx, { op: e.target.value })}
                    >
                      {OPS.map((o) => (
                        <option key={o} value={o}>{o}</option>
                      ))}
                    </select>

                    {renderOperandInputs(sigKey, rIdx, 'right', rule.right)}

                    {sigSpec.rules.length > 1 && (
                      <button
                        type="button"
                        className="banner-close"
                        onClick={() =>
                          syncDefAndJson({
                            ...def,
                            signals: {
                              ...def.signals,
                              [sigKey]: { ...sigSpec, rules: sigSpec.rules.filter((_, i) => i !== rIdx) },
                            },
                          })
                        }
                      >
                        ✕
                      </button>
                    )}
                  </div>
                ))}
              </div>
            ))}
          </div>

          <div style={{ borderTop: '1px solid #334155', paddingTop: '0.75rem' }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '0.5rem' }}>
              <strong>Option Execution Legs ({def.legs.length})</strong>
              <button type="button" className="btn-logout" onClick={addLeg}>
                + Add Leg
              </button>
            </div>

            {def.legs.map((leg, idx) => (
              <div key={idx} style={{ display: 'flex', gap: '0.45rem', alignItems: 'center', flexWrap: 'wrap', background: '#0f172a', padding: '0.55rem', borderRadius: '6px', marginBottom: '0.45rem', border: '1px solid #1e293b' }}>
                <input
                  type="text"
                  style={{ width: '95px' }}
                  value={leg.leg_id}
                  onChange={(e) => updateLeg(idx, { leg_id: e.target.value.toUpperCase() })}
                />
                <select className="oms-select" value={leg.action} onChange={(e) => updateLeg(idx, { action: e.target.value })}>
                  <option value="BUY">BUY</option>
                  <option value="SELL">SELL</option>
                </select>
                <select className="oms-select" value={leg.option_type} onChange={(e) => updateLeg(idx, { option_type: e.target.value })}>
                  <option value="CE">CE</option>
                  <option value="PE">PE</option>
                </select>
                <select className="oms-select" value={leg.expiry} onChange={(e) => updateLeg(idx, { expiry: e.target.value })}>
                  <option value="WEEKLY">WEEKLY</option>
                  <option value="NEXT_WEEKLY">NEXT_WEEKLY</option>
                  <option value="MONTHLY">MONTHLY</option>
                </select>
                <select
                  className="oms-select"
                  value={leg.strike.mode}
                  onChange={(e) => updateLeg(idx, { strike: { ...leg.strike, mode: e.target.value } })}
                >
                  {STRIKE_MODES.map((m) => (
                    <option key={m} value={m}>{m}</option>
                  ))}
                </select>

                {(leg.strike.mode === 'ITM' || leg.strike.mode === 'OTM') && (
                  <input
                    type="number"
                    min="1"
                    max="20"
                    style={{ width: '70px' }}
                    placeholder="Steps"
                    value={leg.strike.steps ?? 1}
                    onChange={(e) => updateLeg(idx, { strike: { ...leg.strike, steps: Number(e.target.value) } })}
                  />
                )}
                {leg.strike.mode === 'OFFSET' && (
                  <input
                    type="number"
                    step="50"
                    style={{ width: '90px' }}
                    placeholder="Pts Offset"
                    value={leg.strike.offset ?? 0}
                    onChange={(e) => updateLeg(idx, { strike: { ...leg.strike, offset: Number(e.target.value) } })}
                  />
                )}
                {leg.strike.mode === 'FIXED' && (
                  <input
                    type="number"
                    step="50"
                    style={{ width: '95px' }}
                    placeholder="Strike"
                    value={leg.strike.fixed_strike ?? 24000}
                    onChange={(e) => updateLeg(idx, { strike: { ...leg.strike, fixed_strike: Number(e.target.value) } })}
                  />
                )}
                {leg.strike.mode === 'PREMIUM' && (
                  <input
                    type="number"
                    step="1"
                    style={{ width: '90px' }}
                    placeholder="Target ₹"
                    value={leg.strike.target_premium ?? 100}
                    onChange={(e) => updateLeg(idx, { strike: { ...leg.strike, target_premium: Number(e.target.value) } })}
                  />
                )}
                {leg.strike.mode === 'DELTA' && (
                  <input
                    type="number"
                    step="0.05"
                    min="0.05"
                    max="0.95"
                    style={{ width: '80px' }}
                    placeholder="Delta"
                    value={leg.strike.target_delta ?? 0.5}
                    onChange={(e) => updateLeg(idx, { strike: { ...leg.strike, target_delta: Number(e.target.value) } })}
                  />
                )}

                <input
                  type="number"
                  min="1"
                  max="100"
                  style={{ width: '68px' }}
                  title="Lots"
                  value={leg.lots}
                  onChange={(e) => updateLeg(idx, { lots: Number(e.target.value) })}
                />
                <span className="kpi-sub">lots</span>

                <select className="oms-select" value={leg.product} onChange={(e) => updateLeg(idx, { product: e.target.value })}>
                  <option value="MIS">MIS</option>
                  <option value="NRML">NRML</option>
                </select>

                <select
                  className="oms-select"
                  title="Per-leg entry signal override"
                  value={leg.entry_signal || ''}
                  onChange={(e) => updateLeg(idx, { entry_signal: e.target.value || null })}
                >
                  <option value="">Default Entry Trigger</option>
                  {Object.keys(def.signals).map((k) => (
                    <option key={k} value={k}>Trigger: {k}</option>
                  ))}
                </select>

                {def.legs.length > 1 && (
                  <button type="button" className="banner-close" onClick={() => removeLeg(idx)}>
                    ✕
                  </button>
                )}
              </div>
            ))}
          </div>

          <div style={{ borderTop: '1px solid #334155', paddingTop: '0.75rem' }}>
            <strong style={{ display: 'block', marginBottom: '0.5rem' }}>Target, Stop-Loss &amp; Trailing SL</strong>
            <div className="risk-grid">
              <div className="control-item">
                <label>P&amp;L Calculation Basis</label>
                <select
                  className="oms-select"
                  value={def.risk.pnl_basis}
                  onChange={(e) => syncDefAndJson({ ...def, risk: { ...def.risk, pnl_basis: e.target.value } })}
                >
                  <option value="ENTRY_PREMIUM">% of Entry Leg Premium</option>
                  <option value="CAPITAL">% of Allocated Capital</option>
                  <option value="RUPEE">Fixed Rupee Amount (₹)</option>
                </select>
              </div>
              <div className="control-item">
                <label>Allocated Capital (₹)</label>
                <input
                  type="number"
                  min="1000"
                  step="any"
                  value={def.risk.allocated_capital}
                  onChange={(e) =>
                    syncDefAndJson({ ...def, risk: { ...def.risk, allocated_capital: Number(e.target.value) } })
                  }
                />
              </div>
              <div className="control-item">
                <label>Combined Target ({def.risk.pnl_basis === 'RUPEE' ? '₹' : '%'})</label>
                <input
                  type="number"
                  min="0"
                  step="any"
                  value={def.risk.combined_target}
                  onChange={(e) =>
                    syncDefAndJson({ ...def, risk: { ...def.risk, combined_target: Number(e.target.value) } })
                  }
                />
              </div>
              <div className="control-item">
                <label>Combined Stop Loss ({def.risk.pnl_basis === 'RUPEE' ? '₹' : '%'})</label>
                <input
                  type="number"
                  min="0"
                  step="any"
                  value={def.risk.combined_sl}
                  onChange={(e) =>
                    syncDefAndJson({ ...def, risk: { ...def.risk, combined_sl: Number(e.target.value) } })
                  }
                />
              </div>
              <div className="control-item">
                <label>Per-Leg Target (0 = off)</label>
                <input
                  type="number"
                  min="0"
                  step="any"
                  value={def.risk.leg_target}
                  onChange={(e) =>
                    syncDefAndJson({ ...def, risk: { ...def.risk, leg_target: Number(e.target.value) } })
                  }
                />
              </div>
              <div className="control-item">
                <label>Per-Leg SL (0 = off)</label>
                <input
                  type="number"
                  min="0"
                  step="any"
                  value={def.risk.leg_sl}
                  onChange={(e) =>
                    syncDefAndJson({ ...def, risk: { ...def.risk, leg_sl: Number(e.target.value) } })
                  }
                />
              </div>
              <div className="control-item">
                <label>Max Hold Candles (0 = off)</label>
                <input
                  type="number"
                  min="0"
                  step="1"
                  value={def.risk.max_hold_candles ?? 0}
                  onChange={(e) =>
                    syncDefAndJson({
                      ...def,
                      risk: { ...def.risk, max_hold_candles: Number(e.target.value) },
                    })
                  }
                />
              </div>
            </div>
            <div style={{ display: 'flex', gap: '1rem', alignItems: 'center', marginTop: '0.6rem', flexWrap: 'wrap' }}>
              <label className="flatten-check">
                <input
                  type="checkbox"
                  checked={Boolean(def.risk.trailing_sl?.enabled)}
                  onChange={(e) =>
                    syncDefAndJson({
                      ...def,
                      risk: {
                        ...def.risk,
                        trailing_sl: { ...def.risk.trailing_sl, enabled: e.target.checked },
                      },
                    })
                  }
                />
                Enable Trailing Stop-Loss
              </label>

              {def.risk.trailing_sl?.enabled && (
                <>
                  <div style={{ display: 'flex', gap: '0.4rem', alignItems: 'center' }}>
                    <span className="kpi-sub">Activate at:</span>
                    <input
                      type="number"
                      step="any"
                      style={{ width: '80px' }}
                      value={def.risk.trailing_sl.activation}
                      onChange={(e) =>
                        syncDefAndJson({
                          ...def,
                          risk: {
                            ...def.risk,
                            trailing_sl: { ...def.risk.trailing_sl, activation: Number(e.target.value) },
                          },
                        })
                      }
                    />
                  </div>
                  <div style={{ display: 'flex', gap: '0.4rem', alignItems: 'center' }}>
                    <span className="kpi-sub">Trail by:</span>
                    <input
                      type="number"
                      step="any"
                      style={{ width: '80px' }}
                      value={def.risk.trailing_sl.trail}
                      onChange={(e) =>
                        syncDefAndJson({
                          ...def,
                          risk: {
                            ...def.risk,
                            trailing_sl: { ...def.risk.trailing_sl, trail: Number(e.target.value) },
                          },
                        })
                      }
                    />
                  </div>
                </>
              )}
            </div>
          </div>
        </div>
      )}

      <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '0.5rem', marginTop: '1rem', borderTop: '1px solid #334155', paddingTop: '0.75rem' }}>
        <button type="button" className="btn-logout" onClick={onCancel}>
          Cancel
        </button>
        <button type="button" className="btn-logout" onClick={handleValidate} disabled={busy === 'validate'}>
          {busy === 'validate' ? 'Validating...' : 'Validate'}
        </button>
        <button type="button" className="btn-generate" onClick={handleSave} disabled={busy === 'save'}>
          {busy === 'save' ? 'Saving...' : isEditing ? 'Update Strategy' : 'Save Strategy'}
        </button>
      </div>
    </div>
  );
}
