import React, { useEffect, useRef, useState } from "react";

const OFFSET_STEPS = Array.from({ length: 11 }, (_, i) => i * 50);


export default function TickCollectorTab({ apiBase = "/api" }) {
  const [status, setStatus] = useState({
    is_recording: false,
    is_streaming: false,
    within_window: false,
    start_time: "09:00",
    stop_time: "15:30",
    subscriptions: {},
    ticks_received: 0,
    ticks_persisted: 0,
    queue_depth: 0,
    last_error: null,
  });

  const [startTime, setStartTime] = useState("09:00");
  const [stopTime, setStopTime] = useState("15:30");
  const scheduleInitRef = useRef(false);


  const [expiryList, setExpiryList] = useState([]);
  const [selectedExpiry, setSelectedExpiry] = useState("");
  const [optionChain, setOptionChain] = useState([]);

  const [spotPrice, setSpotPrice] = useState(null);
  const [atmStrike, setAtmStrike] = useState("");
  const [lowerOffset, setLowerOffset] = useState(250);
  const [upperOffset, setUpperOffset] = useState(250);
  const [sideScope, setSideScope] = useState("BOTH");

  const todayStr = new Date().toLocaleDateString("en-CA", {
    timeZone: "Asia/Kolkata",
  });
  const [dateFrom, setDateFrom] = useState(todayStr);
  const [dateTo, setDateTo] = useState(todayStr);
  const [selection, setSelection] = useState("COMBINED");
  const [symbolFilter, setSymbolFilter] = useState("");

  const [busy, setBusy] = useState(false);
  const [toast, setToast] = useState("");

  const fetchStatus = async () => {
    try {
      const res = await fetch(`${apiBase}/ticks/status`);
      if (res.ok) {
        const data = await res.json();
        setStatus(data);
        if (!scheduleInitRef.current && data.start_time && data.stop_time) {
          setStartTime(data.start_time);
          setStopTime(data.stop_time);
          scheduleInitRef.current = true;
        }
      }
    } catch (err) {
      console.error("Failed to fetch tick status:", err);
    }
  };

  const fetchNiftyContracts = async () => {
    try {
      const res = await fetch(`${apiBase}/instruments/option-chain?underlying=NIFTY`);
      if (!res.ok) return;
      const data = await res.json();
      const expiries = data.expiries || [];
      const items = data.chain || [];

      setExpiryList(expiries);
      const activeExpiry = expiries[0] || "";
      setSelectedExpiry(activeExpiry);
      setOptionChain(items);

      if (data.spot) setSpotPrice(Number(data.spot));
      if (data.atm_strike) {
        setAtmStrike(String(data.atm_strike));
      } else if (items.length > 0) {
        const strikes = [...new Set(items.map((c) => Number(c.strike)))].sort((a, b) => a - b);
        const midStrike = strikes[Math.floor(strikes.length / 2)];
        if (midStrike) setAtmStrike(String(midStrike));
      }
    } catch (err) {
      console.error("Failed to load NIFTY contracts:", err);
    }
  };

  useEffect(() => {
    fetchStatus();
    fetchNiftyContracts();
    const timer = setInterval(fetchStatus, 2000);
    return () => clearInterval(timer);
  }, [apiBase]);

  const numericAtm = Number(atmStrike) || 0;
  const minStrike = numericAtm > 0 ? numericAtm - Number(lowerOffset) : 0;
  const maxStrike = numericAtm > 0 ? numericAtm + Number(upperOffset) : 0;

  const matchedContracts = optionChain
    .filter((c) => {
      if (selectedExpiry && c.expiry !== selectedExpiry) return false;
      const s = Number(c.strike);
      if (numericAtm <= 0 || s < minStrike || s > maxStrike) return false;
      if (sideScope === "CE" && c.instrument_type !== "CE") return false;
      if (sideScope === "PE" && c.instrument_type !== "PE") return false;
      return c.instrument_type === "CE" || c.instrument_type === "PE";
    })
    .sort((a, b) => Number(a.strike) - Number(b.strike) || a.instrument_type.localeCompare(b.instrument_type));

  const handleApplySchedule = async () => {
    if (!startTime || !stopTime) {
      setToast("Please select both start and stop times.");
      return;
    }
    setBusy(true);
    setToast("");
    try {
      const res = await fetch(`${apiBase}/ticks/schedule`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ start_time: startTime, stop_time: stopTime }),
      });
      if (!res.ok) throw new Error(await res.text());
      const updated = await res.json();
      setStatus(updated);
      setStartTime(updated.start_time);
      setStopTime(updated.stop_time);
      setToast(`Collection window set to ${updated.start_time} – ${updated.stop_time} IST.`);
    } catch (err) {
      setToast(`Schedule error: ${err.message}`);
    } finally {
      setBusy(false);
    }
  };

  const handleApplyContracts = async () => {
    if (matchedContracts.length === 0) {
      setToast("No option contracts matched the selected ATM range.");
      return;
    }
    setBusy(true);
    setToast("");
    try {
      const payloadContracts = matchedContracts.map((c) => ({
        instrument_token: Number(c.instrument_token),
        trading_symbol: c.tradingsymbol,
        instrument_role: c.instrument_type,
      }));

      const res = await fetch(`${apiBase}/ticks/contracts`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ contracts: payloadContracts }),
      });
      if (!res.ok) throw new Error(await res.text());
      await fetchStatus();
      setToast(
        `Subscribed NIFTY Spot + ${payloadContracts.length} contracts (${minStrike} to ${maxStrike}) in MODE_FULL.`
      );
    } catch (err) {
      setToast(`Contract update error: ${err.message}`);
    } finally {
      setBusy(false);
    }
  };

  const handleToggleRecording = async () => {
    setBusy(true);
    setToast("");
    try {
      const isStopping = status.is_recording;
      const endpoint = isStopping
        ? `${apiBase}/ticks/stop`
        : `${apiBase}/ticks/start`;
      const res = await fetch(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: isStopping
          ? undefined
          : JSON.stringify({ start_time: startTime, stop_time: stopTime }),
      });
      if (!res.ok) throw new Error(await res.text());
      const updated = await res.json();
      setStatus(updated);
      if (updated.is_recording) {
        setToast(
          updated.is_streaming
            ? `Live tick recording started (${updated.start_time}–${updated.stop_time} IST).`
            : `Recorder armed. Waiting for ${updated.start_time}–${updated.stop_time} IST window.`
        );
      } else {
        setToast("Live tick recording stopped.");
      }
    } catch (err) {
      setToast(`Recorder error: ${err.message}`);
    } finally {
      setBusy(false);
    }
  };


  const handleDownloadCsv = () => {
    const params = new URLSearchParams({
      date_from: dateFrom,
      date_to: dateTo,
      selection,
    });
    if (symbolFilter.trim()) {
      params.set("trading_symbol", symbolFilter.trim().toUpperCase());
    }
    window.open(`${apiBase}/ticks/export?${params.toString()}`, "_blank");
  };

  const selectStyle = {
    width: "100%",
    padding: "8px",
    background: "#1f2937",
    color: "#fff",
    border: "1px solid #374151",
    borderRadius: "6px",
  };

  return (
    <div style={{ padding: "16px", maxWidth: "1100px", margin: "0 auto", color: "#e5e7eb" }}>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "16px" }}>
        <div>
          <h2 style={{ margin: 0, fontSize: "20px" }}>Market Tick Data Recorder (MODE_FULL)</h2>
          <p style={{ margin: "4px 0 0", fontSize: "13px", color: "#9ca3af" }}>
            Independent TimescaleDB recorder for NIFTY 50 Spot + Asymmetric ATM Range CE &amp; PE 5-Level Order Book Depth
          </p>
        </div>

        <button
          onClick={handleToggleRecording}
          disabled={busy}
          style={{
            padding: "10px 18px",
            borderRadius: "6px",
            border: "none",
            fontWeight: 600,
            cursor: "pointer",
            backgroundColor: status.is_recording ? "#dc2626" : "#16a34a",
            color: "#fff",
          }}
        >
          {status.is_recording ? "Stop Recording" : "Start Recording"}
        </button>
      </div>

      {toast && (
        <div style={{ padding: "10px 12px", background: "#1f2937", border: "1px solid #374151", borderRadius: "6px", marginBottom: "14px", fontSize: "13px" }}>
          {toast}
        </div>
      )}

      {status.last_error && (
        <div style={{ padding: "10px 12px", background: "#450a0a", border: "1px solid #991b1b", borderRadius: "6px", marginBottom: "14px", fontSize: "13px", color: "#fecaca" }}>
          {status.last_error}
        </div>
      )}

      <div style={{ display: "grid", gridTemplateColumns: "repeat(4, 1fr)", gap: "12px", marginBottom: "20px" }}>
        <div style={{ background: "#111827", padding: "12px", borderRadius: "8px", border: "1px solid #1f2937" }}>
          <div style={{ fontSize: "12px", color: "#9ca3af" }}>Recorder State</div>
          <div
            style={{
              fontSize: "16px",
              fontWeight: 700,
              color: !status.is_recording ? "#f87171" : status.is_streaming ? "#4ade80" : "#fbbf24",
              marginTop: "4px",
            }}
          >
            {!status.is_recording
              ? "STOPPED"
              : status.is_streaming
              ? "RECORDING (LIVE)"
              : status.within_window
              ? "CONNECTING..."
              : "WAITING FOR WINDOW"}
          </div>
          <div style={{ fontSize: "11px", color: "#9ca3af", marginTop: "2px" }}>
            Window: {status.start_time} – {status.stop_time} IST
          </div>
        </div>
        <div style={{ background: "#111827", padding: "12px", borderRadius: "8px", border: "1px solid #1f2937" }}>
          <div style={{ fontSize: "12px", color: "#9ca3af" }}>Ticks Received</div>
          <div style={{ fontSize: "18px", fontWeight: 700, marginTop: "4px" }}>{status.ticks_received.toLocaleString()}</div>
        </div>
        <div style={{ background: "#111827", padding: "12px", borderRadius: "8px", border: "1px solid #1f2937" }}>
          <div style={{ fontSize: "12px", color: "#9ca3af" }}>Ticks Persisted (DB)</div>
          <div style={{ fontSize: "18px", fontWeight: 700, marginTop: "4px" }}>{status.ticks_persisted.toLocaleString()}</div>
        </div>
        <div style={{ background: "#111827", padding: "12px", borderRadius: "8px", border: "1px solid #1f2937" }}>
          <div style={{ fontSize: "12px", color: "#9ca3af" }}>Write Queue Depth</div>
          <div style={{ fontSize: "18px", fontWeight: 700, marginTop: "4px" }}>{status.queue_depth}</div>
        </div>
      </div>
      <div style={{ background: "#111827", padding: "16px", borderRadius: "8px", border: "1px solid #1f2937", marginBottom: "20px" }}>
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "12px" }}>
          <h3 style={{ margin: 0, fontSize: "15px" }}>Collection Time Window (IST)</h3>
          <span style={{ fontSize: "12px", color: status.within_window ? "#4ade80" : "#fbbf24" }}>
            {status.within_window ? "Inside Active Window" : "Outside Active Window"}
          </span>
        </div>

        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr 2fr auto", gap: "12px", alignItems: "end" }}>
          <div>
            <label style={{ display: "block", fontSize: "12px", color: "#9ca3af", marginBottom: "4px" }}>Start Time (IST)</label>
            <input
              type="time"
              value={startTime}
              onChange={(e) => setStartTime(e.target.value)}
              style={selectStyle}
            />
          </div>

          <div>
            <label style={{ display: "block", fontSize: "12px", color: "#9ca3af", marginBottom: "4px" }}>Stop Time (IST)</label>
            <input
              type="time"
              value={stopTime}
              onChange={(e) => setStopTime(e.target.value)}
              style={selectStyle}
            />
          </div>

          <div style={{ fontSize: "12px", color: "#9ca3af", paddingBottom: "8px" }}>
            When armed, auto-connects at <strong>{startTime}</strong> IST and disconnects at <strong>{stopTime}</strong> IST.
          </div>

          <button
            onClick={handleApplySchedule}
            disabled={busy}
            style={{ padding: "8px 16px", background: "#2563eb", color: "#fff", border: "none", borderRadius: "6px", fontWeight: 600, cursor: "pointer" }}
          >
            Apply Window
          </button>
        </div>
      </div>
      <div style={{ background: "#111827", padding: "16px", borderRadius: "8px", border: "1px solid #1f2937", marginBottom: "20px" }}>
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "12px" }}>
          <h3 style={{ margin: 0, fontSize: "15px" }}>1. Contract Selection (NIFTY Spot Always Subscribed)</h3>
          <span style={{ fontSize: "12px", color: "#93c5fd" }}>
            {spotPrice ? `NIFTY Spot: ${spotPrice.toFixed(2)} | ` : ""}
            Target Range: <strong>{numericAtm > 0 ? `${minStrike} – ${maxStrike}` : "—"}</strong> ({matchedContracts.length} option contracts)
          </span>
        </div>

        <div style={{ display: "grid", gridTemplateColumns: "1.1fr 1fr 1fr 1fr 1fr auto", gap: "12px", alignItems: "end" }}>
          <div>
            <label style={{ display: "block", fontSize: "12px", color: "#9ca3af", marginBottom: "4px" }}>Expiry</label>
            <select value={selectedExpiry} onChange={(e) => setSelectedExpiry(e.target.value)} style={selectStyle}>
              {expiryList.map((exp) => (
                <option key={exp} value={exp}>{exp}</option>
              ))}
            </select>
          </div>

          <div>
            <label style={{ display: "block", fontSize: "12px", color: "#9ca3af", marginBottom: "4px" }}>Day&apos;s ATM Strike</label>
            <input type="number" step="50" value={atmStrike} onChange={(e) => setAtmStrike(e.target.value)} style={selectStyle} />
          </div>

          <div>
            <label style={{ display: "block", fontSize: "12px", color: "#9ca3af", marginBottom: "4px" }}>Lower Range (ATM - X)</label>
            <select value={lowerOffset} onChange={(e) => setLowerOffset(Number(e.target.value))} style={selectStyle}>
              {OFFSET_STEPS.map((step) => (
                <option key={step} value={step}>{step === 0 ? "ATM - 0" : `ATM - ${step}`}</option>
              ))}
            </select>
          </div>

          <div>
            <label style={{ display: "block", fontSize: "12px", color: "#9ca3af", marginBottom: "4px" }}>Upper Range (ATM + Y)</label>
            <select value={upperOffset} onChange={(e) => setUpperOffset(Number(e.target.value))} style={selectStyle}>
              {OFFSET_STEPS.map((step) => (
                <option key={step} value={step}>{step === 0 ? "ATM + 0" : `ATM + ${step}`}</option>
              ))}
            </select>
          </div>

          <div>
            <label style={{ display: "block", fontSize: "12px", color: "#9ca3af", marginBottom: "4px" }}>Option Side</label>
            <select value={sideScope} onChange={(e) => setSideScope(e.target.value)} style={selectStyle}>
              <option value="BOTH">Both (CE + PE)</option>
              <option value="CE">Calls Only (CE)</option>
              <option value="PE">Puts Only (PE)</option>
            </select>
          </div>

          <button
            onClick={handleApplyContracts}
            disabled={busy}
            style={{ padding: "8px 16px", background: "#2563eb", color: "#fff", border: "none", borderRadius: "6px", fontWeight: 600, cursor: "pointer" }}
          >
            Apply Contracts
          </button>
        </div>

        <div style={{ marginTop: "12px", fontSize: "12px", color: "#9ca3af" }}>
          <strong>Active Subscriptions ({Object.keys(status.subscriptions || {}).length}):</strong>{" "}
          {Object.entries(status.subscriptions || {}).map(([tok, meta]) => (
            <span key={tok} style={{ display: "inline-block", background: "#1f2937", padding: "3px 8px", borderRadius: "4px", marginRight: "6px", marginTop: "4px", color: "#e5e7eb" }}>
              {meta.role}: {meta.symbol} ({tok})
            </span>
          ))}
        </div>
      </div>

      <div style={{ background: "#111827", padding: "16px", borderRadius: "8px", border: "1px solid #1f2937" }}>
        <h3 style={{ margin: "0 0 12px", fontSize: "15px" }}>2. Export Recorded Ticks (CSV)</h3>
        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr 1fr 1.2fr auto", gap: "12px", alignItems: "end" }}>
          <div>
            <label style={{ display: "block", fontSize: "12px", color: "#9ca3af", marginBottom: "4px" }}>From Date</label>
            <input type="date" value={dateFrom} onChange={(e) => setDateFrom(e.target.value)} style={selectStyle} />
          </div>

          <div>
            <label style={{ display: "block", fontSize: "12px", color: "#9ca3af", marginBottom: "4px" }}>To Date</label>
            <input type="date" value={dateTo} onChange={(e) => setDateTo(e.target.value)} style={selectStyle} />
          </div>

          <div>
            <label style={{ display: "block", fontSize: "12px", color: "#9ca3af", marginBottom: "4px" }}>Instrument Scope</label>
            <select value={selection} onChange={(e) => setSelection(e.target.value)} style={selectStyle}>
              <option value="COMBINED">COMBINED (Spot + CE + PE)</option>
              <option value="SPOT">SPOT Only (NIFTY 50)</option>
              <option value="CE">CE Only</option>
              <option value="PE">PE Only</option>
            </select>
          </div>

          <div>
            <label style={{ display: "block", fontSize: "12px", color: "#9ca3af", marginBottom: "4px" }}>Trading Symbol (Optional)</label>
            <input
              type="text"
              placeholder="e.g. NIFTY26D1525850CE"
              value={symbolFilter}
              onChange={(e) => setSymbolFilter(e.target.value)}
              style={selectStyle}
            />
          </div>

          <button
            onClick={handleDownloadCsv}
            style={{ padding: "8px 16px", background: "#059669", color: "#fff", border: "none", borderRadius: "6px", fontWeight: 600, cursor: "pointer" }}
          >
            Download CSV
          </button>
        </div>
      </div>
    </div>
  );
}
