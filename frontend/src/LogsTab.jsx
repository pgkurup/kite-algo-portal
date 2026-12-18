import { useState, useEffect, useCallback, useMemo } from 'react';

const THIRTY_DAYS_MS = 30 * 24 * 60 * 60 * 1000;

export default function LogsTab({ apiBase = 'http://localhost:8000/api' }) {
  const [auditEvents, setAuditEvents] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [severityFilter, setSeverityFilter] = useState('ALL'); // 'ALL' | 'INFO' | 'WARNING' | 'ERROR'
  const [searchQuery, setSearchQuery] = useState('');

  const fetchLogs = useCallback(async () => {
    try {
      let res = await fetch(`${apiBase}/audit-logs?days=30`);
      if (res.status === 404) {
        res = await fetch(`${apiBase}/dashboard`);
      }
      if (!res.ok) throw new Error(`Failed to load logs (${res.status})`);
      const data = await res.json();
      setAuditEvents(data.audit_events || []);
      setError('');
    } catch (err) {
      setError(err.message || 'Failed to load system audit logs');
    } finally {
      setLoading(false);
    }
  }, [apiBase]);

  useEffect(() => {
    fetchLogs();
    const timer = setInterval(fetchLogs, 15000);
    return () => clearInterval(timer);
  }, [fetchLogs]);

  const filteredEvents = useMemo(() => {
    const cutoff = Date.now() - THIRTY_DAYS_MS;
    const q = searchQuery.trim().toLowerCase();

    return auditEvents.filter((ev) => {
      if (ev.created_at) {
        const ts = new Date(ev.created_at).getTime();
        if (!Number.isNaN(ts) && ts < cutoff) return false;
      }

      const sev = (ev.severity || 'INFO').toUpperCase();
      if (severityFilter !== 'ALL') {
        if (severityFilter === 'WARNING') {
          if (sev !== 'WARNING' && sev !== 'WARN') return false;
        } else if (sev !== severityFilter) {
          return false;
        }
      }

      if (q) {
        const typeMatch = (ev.event_type || '').toLowerCase().includes(q);
        const msgMatch = (ev.message || '').toLowerCase().includes(q);
        if (!typeMatch && !msgMatch) return false;
      }

      return true;
    });
  }, [auditEvents, severityFilter, searchQuery]);

  if (loading && auditEvents.length === 0) {
    return <div className="panel">Loading System Audit Log...</div>;
  }

  return (
    <section className="panel">
      <div
        className="panel-header"
        style={{
          marginBottom: '0.9rem',
          flexWrap: 'wrap',
          gap: '0.75rem',
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: '0.65rem' }}>
          <h3 style={{ margin: 0 }}>
            System Audit Log — Last 30 Days ({filteredEvents.length}
            {filteredEvents.length !== auditEvents.length
              ? ` of ${auditEvents.length}`
              : ''}
            )
          </h3>
        </div>

        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: '0.65rem',
            flexWrap: 'wrap',
          }}
        >
          {/* Severity Filter Pills */}
          <div className="mode-switch">
            {['ALL', 'INFO', 'WARNING', 'ERROR'].map((sev) => (
              <button
                key={sev}
                type="button"
                className={
                  severityFilter === sev
                    ? sev === 'ERROR'
                      ? 'active-live'
                      : 'active-paper'
                    : ''
                }
                onClick={() => setSeverityFilter(sev)}
              >
                {sev}
              </button>
            ))}
          </div>

          {/* Search Input */}
          <input
            type="text"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            placeholder="Search event type or message..."
            style={{
              padding: '0.4rem 0.65rem',
              fontSize: '0.85rem',
              minWidth: '220px',
            }}
          />

          {(severityFilter !== 'ALL' || searchQuery) && (
            <button
              type="button"
              className="btn-logout"
              onClick={() => {
                setSeverityFilter('ALL');
                setSearchQuery('');
              }}
            >
              Clear
            </button>
          )}

          <button type="button" className="btn-logout" onClick={fetchLogs}>
            Refresh
          </button>
        </div>
      </div>

      {error && <div className="error-banner">{error}</div>}

      {filteredEvents.length === 0 ? (
        <p className="subtitle">
          {auditEvents.length === 0
            ? 'No audit events recorded in the last 30 days.'
            : 'No audit events match the active filters.'}
        </p>
      ) : (
        <div className="audit-list" style={{ maxHeight: '72vh', overflowY: 'auto' }}>
          {filteredEvents.map((ev) => (
            <div
              key={ev.id}
              className={`audit-item sev-${(ev.severity || 'info').toLowerCase()}`}
            >
              <div className="audit-meta">
                <span>
                  <strong>[{ev.severity || 'INFO'}]</strong> {ev.event_type}
                </span>
                <span>
                  {ev.created_at
                    ? new Date(ev.created_at).toLocaleString('en-IN', {
                        timeZone: 'Asia/Kolkata',
                        day: '2-digit',
                        month: 'short',
                        year: 'numeric',
                        hour: '2-digit',
                        minute: '2-digit',
                        second: '2-digit',
                      })
                    : '—'}
                </span>
              </div>
              <div>{ev.message}</div>
            </div>
          ))}
        </div>
      )}
    </section>
  );
}
