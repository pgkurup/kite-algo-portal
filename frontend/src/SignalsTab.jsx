import { useState } from 'react';

export default function SignalsTab({ apiBase }) {
  const [shortSma, setShortSma] = useState(6);
  const [longSma, setLongSma] = useState(30);
  const [lookbackDays, setLookbackDays] = useState(15);
  const [maxStocks, setMaxStocks] = useState(100);

  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [result, setResult] = useState(null);

  const handleGenerateSignals = async (e) => {
    e.preventDefault();
    setError('');
    setLoading(true);

    try {
      const params = new URLSearchParams({
        short_sma: String(shortSma),
        long_sma: String(longSma),
        lookback_days: String(lookbackDays),
        max_stocks: String(maxStocks),
      });

      const res = await fetch(`${apiBase}/signals?${params.toString()}`);
      const data = await res.json();

      if (!res.ok) {
        throw new Error(data.detail || 'Failed to generate signals');
      }
      if (data.errors && data.errors.length > 0 && data.scanned === 0) {
        setError(data.errors[0]);
      }

      setResult(data);
    } catch (err) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  };

  return (
    <section className="panel">
      <div className="panel-header">
        <div>
          <h3>Nifty 100 SMA Crossover Scanner</h3>
          <p className="subtitle" style={{ marginBottom: 0, marginTop: '0.25rem' }}>
            Scans official Nifty 100 equities on daily candles and ranks by most recent crossover.
          </p>
        </div>
        {result && (
          <span className="scan-summary">
            Found <strong>{result.total_signals}</strong> signals across{' '}
            <strong>{result.scanned}</strong> stocks
          </span>
        )}
      </div>

      {/* Scanner Controls */}
      <form className="scanner-controls" onSubmit={handleGenerateSignals}>
        <div className="control-item">
          <label>Short SMA</label>
          <input
            type="number"
            min="2"
            max="100"
            value={shortSma}
            onChange={(e) => setShortSma(Number(e.target.value))}
            required
          />
        </div>

        <div className="control-item">
          <label>Long SMA</label>
          <input
            type="number"
            min="5"
            max="250"
            value={longSma}
            onChange={(e) => setLongSma(Number(e.target.value))}
            required
          />
        </div>

        <div className="control-item">
          <label>Lookback Days</label>
          <input
            type="number"
            min="1"
            max="90"
            value={lookbackDays}
            onChange={(e) => setLookbackDays(Number(e.target.value))}
            required
          />
        </div>

        <div className="control-item">
          <label>Max Stocks</label>
          <input
            type="number"
            min="1"
            max="100"
            value={maxStocks}
            onChange={(e) => setMaxStocks(Number(e.target.value))}
            required
          />
        </div>

        <button type="submit" className="btn-primary" disabled={loading} style={{ alignSelf: 'flex-end', display: 'inline-flex', alignItems: 'center', justifyContent: 'center', width: 'auto', height: '42px', padding: '0 1.25rem', marginBottom: '0', whiteSpace: 'nowrap' }}>
          {loading ? 'Scanning Nifty 100...' : 'Generate Signals'}
        </button>
      </form>

      {error && <div className="error-banner">{error}</div>}

      {loading && (
        <p className="subtitle" style={{ marginTop: '1rem' }}>
          Fetching historical candles from Kite Connect (takes ~20–35s for all 100 stocks)...
        </p>
      )}

      {/* Results Table */}
      {result && !loading && (
        <>
          {result.signals.length === 0 ? (
            <p className="subtitle" style={{ marginTop: '1rem' }}>
              No SMA crossovers detected in the last {lookbackDays} trading days.
            </p>
          ) : (
            <div className="table-wrapper">
              <table className="signals-table">
                <thead>
                  <tr>
                    <th>Rank</th>
                    <th>Ticker</th>
                    <th>Company</th>
                    <th>Crossover Type</th>
                    <th>Crossover Date</th>
                    <th className="num">Close</th>
                    <th className="num">SMA {result.short_period}</th>
                    <th className="num">SMA {result.long_period}</th>
                  </tr>
                </thead>
                <tbody>
                  {result.signals.map((row) => (
                    <tr key={row.ticker}>
                      <td className="rank-cell">#{row.rank}</td>
                      <td className="ticker-cell">{row.ticker}</td>
                      <td>{row.company}</td>
                      <td>
                        <span
                          className={`signal-badge ${
                            row.crossover_type === 'Bullish' ? 'bullish' : 'bearish'
                          }`}
                        >
                          {row.crossover_type}
                        </span>
                      </td>
                      <td>{row.crossover_date}</td>
                      <td className="num">₹{row.close.toLocaleString('en-IN', { minimumFractionDigits: 2 })}</td>
                      <td className="num">₹{row.short_sma.toLocaleString('en-IN', { minimumFractionDigits: 2 })}</td>
                      <td className="num">₹{row.long_sma.toLocaleString('en-IN', { minimumFractionDigits: 2 })}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}
    </section>
  );
}
