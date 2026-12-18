import { useState, useEffect, useCallback } from 'react';

export default function LogsTab({ apiBase = 'http://localhost:8000/api' }) {
  const [auditEvents, setAuditEvents] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  const fetchLogs = useCallback(async () => {
    try {
      const res = await fetch(`${apiBase}/dashboard`);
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

  if (loading && auditEvents.length === 0) {
    return <div className="panel">Loading System Audit Log...</div>;
  }

  return (
    <section className="panel">
      <div className="panel-header" style={{ marginBottom: '0.9rem' }}>
        <h3 style={{ margin: 0 }}>System Audit Log ({auditEvents.length})</h3>
        <button type="button" className="btn-logout" onClick={fetchLogs}>
          Refresh
        </button>
      </div>

      {error && <div className="error-banner">{error}</div>}

      {auditEvents.length === 0 ? (
        <p className="subtitle">No audit events recorded yet.</p>
      ) : (
        <div className="audit-list" style={{ maxHeight: '72vh', overflowY: 'auto' }}>
          {auditEvents.map((ev) => (
            <div
              key={ev.id}
              className={`audit-item sev-${(ev.severity || 'info').toLowerCase()}`}
            >
              <div className="audit-meta">
                <span>{ev.event_type}</span>
                <span>
                  {ev.created_at
                    ? new Date(ev.created_at).toLocaleString('en-IN', {
                        timeZone: 'Asia/Kolkata',
                        day: '2-digit',
                        month: 'short',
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
