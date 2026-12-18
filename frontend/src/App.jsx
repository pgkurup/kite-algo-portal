import { useState, useEffect } from 'react';
import SignalsTab from './SignalsTab.jsx';
import DashboardTab from './DashboardTab.jsx';
import StrategiesTab from './StrategiesTab.jsx';
import AutoHedgerTab from './AutoHedgerTab.jsx';
import BacktestRecoveryTab from './BacktestRecoveryTab.jsx';
import OpsControlTab from './OpsControlTab.jsx';
import TickCollectorTab from './TickCollectorTab.jsx';
import LogsTab from './LogsTab.jsx';

const API_BASE = import.meta.env.VITE_API_BASE || '/api';


export default function App() {
  const [isAuthenticated, setIsAuthenticated] = useState(false);
  const [checkingSession, setCheckingSession] = useState(true);
  const [hasApiCreds, setHasApiCreds] = useState(false);
  const [hasAutoCreds, setHasAutoCreds] = useState(false);
  const [hasLoginCreds, setHasLoginCreds] = useState(false);
  const [twofaMode, setTwofaMode] = useState('otp'); // 'otp' | 'secret'
  const [otpCode, setOtpCode] = useState('');

  const [apiKey, setApiKey] = useState('');
  const [apiSecret, setApiSecret] = useState('');
  const [userId, setUserId] = useState('');
  const [password, setPassword] = useState('');
  const [totpSecret, setTotpSecret] = useState('');

  const [loadingMode, setLoadingMode] = useState(''); // 'auto' | 'browser' | ''
  const [error, setError] = useState('');

  const [activeTab, setActiveTab] = useState('dashboard');
  const [profile, setProfile] = useState(null);

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const callbackError = params.get('error');
    if (callbackError) {
      setError(`Browser redirect login failed (${callbackError.replace('_', ' ')}).`);
      window.history.replaceState({}, document.title, window.location.pathname);
    }

    fetch(`${API_BASE}/session`)
      .then((res) => res.json())
      .then((data) => {
        setHasApiCreds(data.has_api_creds);
        setHasAutoCreds(data.has_auto_creds);
        setHasLoginCreds(data.has_login_creds);
        if (data.has_auto_creds) setTwofaMode('secret');
        if (data.api_key) setApiKey(data.api_key);
        if (data.user_id) setUserId(data.user_id);
        if (data.authenticated) setIsAuthenticated(true);
      })
      .catch(() => {})
      .finally(() => setCheckingSession(false));
  }, []);

  useEffect(() => {
    if (!isAuthenticated) return;
    fetch(`${API_BASE}/profile`)
      .then(async (res) => {
        if (!res.ok) throw new Error('Session expired. Please log in again.');
        return res.json();
      })
      .then((data) => setProfile(data))
      .catch((err) => {
        setError(err.message);
        setIsAuthenticated(false);
      });
  }, [isAuthenticated]);

  const handleAutoLogin = async (e) => {
    e.preventDefault();
    setError('');
    setLoadingMode('auto');

    try {
      const res = await fetch(`${API_BASE}/auto-login`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          api_key: apiKey || undefined,
          api_secret: apiSecret || undefined,
          user_id: userId || undefined,
          password: password || undefined,
          totp_secret: twofaMode === 'secret' ? totpSecret || undefined : undefined,
          otp_code: twofaMode === 'otp' ? otpCode || undefined : undefined,
        }),
      });

      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Headless login failed');

      setApiSecret('');
      setPassword('');
      setTotpSecret('');
      setOtpCode('');
      setIsAuthenticated(true);
    } catch (err) {
      setError(err.message);
    } finally {
      setLoadingMode('');
    }
  };

  const handleBrowserFallback = async () => {
    setError('');
    setLoadingMode('browser');

    try {
      const res = await fetch(`${API_BASE}/login-url`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          api_key: apiKey || undefined,
          api_secret: apiSecret || undefined,
        }),
      });

      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Could not start browser login');

      window.location.href = data.login_url;
    } catch (err) {
      setError(err.message);
      setLoadingMode('');
    }
  };

  const handleLogout = async () => {
    await fetch(`${API_BASE}/logout`, { method: 'POST' });
    setIsAuthenticated(false);
    setProfile(null);
  };

  if (checkingSession) {
    return <div className="login-wrapper">Checking active session...</div>;
  }

  if (!isAuthenticated) {
    return (
      <div className="login-wrapper">
        <form className="card" onSubmit={handleAutoLogin}>
          <h1>Kite Connect Login</h1>
          <p className="subtitle">
            {hasAutoCreds
              ? 'All credentials saved on backend. Use 1-click Auto-Login or browser fallback.'
              : 'Enter credentials once for zero-browser login, or use API Key/Secret for browser login.'}
          </p>

          {error && <div className="error-banner">{error}</div>}

          <div className="form-group">
            <label>API Key</label>
            <input
              type="text"
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
              placeholder="e.g. 4vpc1wkk1yur5oj2"
              required={!hasApiCreds}
            />
          </div>

          <div className="form-group">
            <label>API Secret {hasApiCreds && '(Saved)'}</label>
            <input
              type="password"
              value={apiSecret}
              onChange={(e) => setApiSecret(e.target.value)}
              placeholder={hasApiCreds ? '••••••••••••' : 'Enter API Secret'}
              required={!hasApiCreds}
            />
          </div>

          <div className="form-group">
            <label>Zerodha User ID (For Auto-Login)</label>
            <input
              type="text"
              value={userId}
              onChange={(e) => setUserId(e.target.value)}
              placeholder="e.g. AB1234"
              required={!hasLoginCreds}
            />
          </div>

          <div className="form-group">
            <label>Zerodha Password {hasLoginCreds && '(Saved)'}</label>
            <input
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder={hasAutoCreds ? '••••••••••••' : 'Enter Zerodha Password'}
              required={!hasLoginCreds}
            />
          </div>

          <div className="form-group">
            <label>2FA Verification Method</label>
            <div style={{ display: 'flex', alignItems: 'stretch', gap: '0.5rem', marginBottom: '0.5rem' }}>
              <button
                type="button"
                className={twofaMode === 'otp' ? 'btn-primary' : 'btn-logout'}
                style={{ flex: 1, marginTop: 0, padding: '0.55rem', fontSize: '0.85rem' }}
                onClick={() => setTwofaMode('otp')}
              >
                6-Digit OTP (Manual)
              </button>
              <button
                type="button"
                className={twofaMode === 'secret' ? 'btn-primary' : 'btn-logout'}
                style={{ flex: 1, marginTop: 0, padding: '0.55rem', fontSize: '0.85rem' }}
                onClick={() => setTwofaMode('secret')}
              >
                TOTP Secret Key (Auto)
              </button>
            </div>

            {twofaMode === 'otp' ? (
              <input
                type="text"
                inputMode="numeric"
                maxLength={6}
                value={otpCode}
                onChange={(e) => setOtpCode(e.target.value.replace(/\D/g, ''))}
                placeholder="Enter 6-digit code from authenticator app"
                required
              />
            ) : (
              <input
                type="password"
                value={totpSecret}
                onChange={(e) => setTotpSecret(e.target.value)}
                placeholder={hasAutoCreds ? '•••••••••••• (Saved)' : '32-char Base32 TOTP key'}
                required={!hasAutoCreds}
              />
            )}
          </div>

          {/* Primary Headless Login */}
          <button
            type="submit"
            className="btn-primary"
            disabled={loadingMode !== ''}
          >
            {loadingMode === 'auto'
              ? 'Authenticating...'
              : twofaMode === 'otp'
              ? 'Login with 6-Digit OTP'
              : 'Auto-Login Now (TOTP Secret)'}
          </button>


          {/* Official OAuth Browser Redirect Fallback */}
          <button
            type="button"
            className="btn-logout"
            onClick={handleBrowserFallback}
            disabled={loadingMode !== ''}
            style={{ width: '100%', marginTop: '0.75rem', padding: '0.7rem' }}
          >
            {loadingMode === 'browser'
              ? 'Redirecting to Zerodha...'
              : 'Fallback: Login via Zerodha Browser'}
          </button>
        </form>
      </div>
    );
  }

  return (
    <div className="dashboard">
      <header className="topbar">
        <h2>Algo Trading Portal</h2>
        <button className="btn-logout" onClick={handleLogout}>
          Reset Session
        </button>
      </header>

      <nav className="tabs">
        <button
          className={`tab-btn ${activeTab === 'user' ? 'active' : ''}`}
          onClick={() => setActiveTab('user')}
        >
          User
        </button>
        <button
          className={`tab-btn ${activeTab === 'strategies' ? 'active' : ''}`}
          onClick={() => setActiveTab('strategies')}
        >
          Strategies
        </button>
        <button
          className={`tab-btn ${activeTab === 'hedger' ? 'active' : ''}`}
          onClick={() => setActiveTab('hedger')}
        >
          AutoHedger
        </button>
        <button
          className={`tab-btn ${activeTab === 'backtest' ? 'active' : ''}`}
          onClick={() => setActiveTab('backtest')}
        >
          Backtest &amp; Recovery
        </button>
        <button
           className={`tab-btn ${activeTab === 'dashboard' ? 'active' : ''}`}
           onClick={() => setActiveTab('dashboard')}
        >
           Dashboard
        </button>
        <button
           className={`tab-btn ${activeTab === 'signals' ? 'active' : ''}`}
           onClick={() => setActiveTab('signals')}
        >
           Signals
        </button>
        <button
          className={`tab-btn ${activeTab === 'ops' ? 'active' : ''}`}
          onClick={() => setActiveTab('ops')}
        >
           Ops &amp; Alerts
        </button>
       <button
          className={`tab-btn ${activeTab === 'ticks' ? 'active' : ''}`}
          onClick={() => setActiveTab('ticks')}
        >
           Tick Recorder
      </button>
      <button
          className={`tab-btn ${activeTab === 'logs' ? 'active' : ''}`}
          onClick={() => setActiveTab('logs')}
        >
          Logs
      </button>
      </nav>
      {activeTab === 'user' && (
        <section className="panel">
          <h3>Account Profile</h3>
          {!profile ? (
            <p className="subtitle" style={{ marginTop: '1rem' }}>
              Loading profile from Zerodha...
            </p>
          ) : (
            <div className="profile-grid">
              <div className="info-box">
                <div className="info-label">User Name</div>
                <div className="info-value">{profile.user_name}</div>
              </div>

              <div className="info-box">
                <div className="info-label">User ID</div>
                <div className="info-value">{profile.user_id}</div>
              </div>

              <div className="info-box">
                <div className="info-label">Products</div>
                <div className="badge-list">
                  {profile.products.map((prod) => (
                    <span key={prod} className="badge">
                      {prod}
                    </span>
                  ))}
                </div>
              </div>

              <div className="info-box">
                <div className="info-label">Exchanges</div>
                <div className="badge-list">
                  {profile.exchanges.map((exch) => (
                    <span key={exch} className="badge">
                      {exch}
                    </span>
                  ))}
                </div>
              </div>
            </div>
          )}
        </section>
      )}

      {activeTab === 'strategies' && <StrategiesTab apiBase={API_BASE} />}
      {activeTab === 'hedger' && <AutoHedgerTab apiBase={API_BASE} />}
      {activeTab === 'backtest' && <BacktestRecoveryTab apiBase={API_BASE} />}
      {activeTab === 'dashboard' && <DashboardTab apiBase={API_BASE} />}
      {activeTab === 'signals' && <SignalsTab apiBase={API_BASE} />}
      {activeTab === 'ops' && <OpsControlTab apiBase={API_BASE} />}
      {activeTab === 'ticks' && <TickCollectorTab apiBase={API_BASE} />}
      {activeTab === 'logs' && <LogsTab apiBase={API_BASE} />}

    </div>
  );
}
